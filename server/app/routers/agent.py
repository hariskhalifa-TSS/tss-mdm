"""Endpoints called by device agents (not by admins)."""
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..enroll_key import normalize_key
from ..models import (DEVICE_EVENTS, PLATFORMS, Device, DeviceCommand, DeviceEvent,
                      EnrollmentToken, utcnow)
from ..security import (audit, clear_enroll_failures, client_ip, enroll_attempts_exceeded,
                        get_current_device, hash_secret, new_device_secret, record_enroll_failure)

router = APIRouter(prefix="/api/agent", tags=["agent"])

# Inventory fields an agent may report. Anything else goes into `extra`.
INVENTORY_FIELDS = {
    "name", "os_version", "manufacturer", "model", "serial_number", "hardware_id", "imei", "agent_version",
    "battery_level", "is_charging", "storage_total_gb", "storage_free_gb", "ram_total_gb", "cpu", "ip_address",
    "mac_address", "wifi_ssid", "latitude", "longitude", "is_encrypted", "passcode_set", "is_rooted",
    "logged_in_user", "antivirus_enabled", "antivirus_name",
    "antivirus_signature_age_days", "firewall_enabled",
}


class Inventory(BaseModel):
    model_config = {"extra": "allow"}
    name: str | None = Field(default=None, max_length=255)
    os_version: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    serial_number: str | None = None
    hardware_id: str | None = None
    imei: str | None = None
    agent_version: str | None = None
    battery_level: float | None = Field(default=None, ge=0, le=100)
    is_charging: bool | None = None
    storage_total_gb: float | None = Field(default=None, ge=0)
    storage_free_gb: float | None = Field(default=None, ge=0)
    ram_total_gb: float | None = Field(default=None, ge=0)
    cpu: str | None = None
    ip_address: str | None = None
    mac_address: str | None = None
    wifi_ssid: str | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    is_encrypted: bool | None = None
    passcode_set: bool | None = None
    is_rooted: bool | None = None
    antivirus_enabled: bool | None = None
    antivirus_name: str | None = None
    antivirus_signature_age_days: float | None = Field(default=None, ge=0)
    firewall_enabled: bool | None = None
    logged_in_user: str | None = None
    last_boot_at: str | None = None  # parsed leniently below, never strictly
    installed_apps: list[dict] | None = None


class EnrollIn(BaseModel):
    token: str
    platform: str
    inventory: Inventory


class CheckinIn(BaseModel):
    inventory: Inventory | None = None
    command_results: list[dict] = []  # [{id, status: succeeded|failed, result}]


def _parse_dt(value) -> datetime | None:
    """Read a timestamp an agent sent as text, or give up quietly.

    A device reporting one unreadable field must not cost us the whole check-in:
    rejecting the payload would drop its inventory *and* its last-seen time, so the
    machine would sit there looking permanently offline.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _apply_inventory(device: Device, inv: Inventory, request: Request):
    data = inv.model_dump(exclude_none=True)
    apps = data.pop("installed_apps", None)
    boot = _parse_dt(data.pop("last_boot_at", None))
    if boot:
        device.last_boot_at = boot
    extra = {k: v for k, v in data.items() if k not in INVENTORY_FIELDS}
    for k in INVENTORY_FIELDS & data.keys():
        val = data[k]
        setattr(device, k, val[:255] if isinstance(val, str) else val)
    if apps is not None:
        device.installed_apps = apps[:2000]
    if extra:
        device.extra = {**(device.extra or {}), **extra}
    if not device.ip_address:
        device.ip_address = client_ip(request)
    device.extra = {**(device.extra or {}), "public_ip": client_ip(request)}


@router.post("/enroll", status_code=201)
def enroll(body: EnrollIn, request: Request, db: Session = Depends(get_db)):
    platform = body.platform.lower()
    if platform not in PLATFORMS:
        raise HTTPException(400, f"Unsupported platform. Use one of {PLATFORMS}")

    ip = client_ip(request)
    if enroll_attempts_exceeded(ip):
        raise HTTPException(429, "Too many failed enrollment attempts. Wait a few minutes and try again.")

    # The user typed this key by hand, so accept any casing/spacing and the
    # 0/O and 1/I/L confusions; reject anything that isn't key-shaped before
    # touching the database.
    key = normalize_key(body.token)
    t = db.scalar(select(EnrollmentToken).where(EnrollmentToken.token == key).with_for_update()) if key else None
    if not t or not t.is_usable():
        record_enroll_failure(ip)
        raise HTTPException(403, "That enrollment key is invalid, expired, revoked or already used up.")
    if t.platform and t.platform != platform:
        record_enroll_failure(ip)
        raise HTTPException(403, f"This key only enrolls {t.platform} devices")
    clear_enroll_failures(ip)

    inv = body.inventory
    # Re-enrollment: same hardware id on same platform replaces the old record's credentials.
    device = None
    if inv.hardware_id:
        device = db.scalar(select(Device).where(Device.hardware_id == inv.hardware_id, Device.platform == platform))
    secret = new_device_secret()
    if device:
        device.status = "active"
        action = "device.re_enrolled"
    else:
        device = Device(platform=platform, name=inv.name or f"{platform}-device", secret_hash="")
        db.add(device)
        action = "device.enrolled"
    device.secret_hash = hash_secret(secret)
    device.ownership = t.ownership
    device.assigned_user = t.assigned_user
    device.group_id = t.group_id
    device.enrollment_token_id = t.id
    device.enrolled_at = utcnow()
    device.last_seen_at = utcnow()
    _apply_inventory(device, inv, request)
    t.uses += 1
    db.flush()
    db.add(DeviceEvent(device_id=device.id, event="enrolled", detail=f"via key {t.name}"))
    audit(db, request, f"device:{device.id}", action, "device", device.id, token=t.name, platform=platform)
    db.commit()
    return {"device_id": device.id, "device_secret": secret,
            "checkin_interval_seconds": settings.CHECKIN_INTERVAL_SECONDS}


@router.post("/checkin")
def checkin(body: CheckinIn, request: Request, db: Session = Depends(get_db),
            device: Device = Depends(get_current_device),
            wait: int = Query(0, ge=0, le=60)):
    if body.inventory:
        _apply_inventory(device, body.inventory, request)
    device.last_seen_at = utcnow()
    for r in body.command_results:
        cmd = db.get(DeviceCommand, r.get("id"))
        if cmd and cmd.device_id == device.id and r.get("status") in ("succeeded", "failed"):
            cmd.status = r["status"]
            cmd.result = str(r.get("result", ""))[:4000]
    db.commit()

    device_id = device.id

    def fetch_pending():
        return list(db.scalars(select(DeviceCommand).where(
            DeviceCommand.device_id == device_id, DeviceCommand.status == "pending")))

    # Long-poll: hold the request open until a command appears or `wait` seconds pass.
    # This lets agents idle with a single open connection (near-zero CPU) and still get
    # commands within ~1s, instead of busy-polling.
    pending = fetch_pending()
    if not pending and wait > 0:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            db.rollback()  # end the transaction so the next read sees newly-committed commands
            time.sleep(1)
            pending = fetch_pending()
            if pending:
                break

    for c in pending:
        c.status = "sent"
    db.commit()
    from ..main import agent_build  # imported here to avoid a circular import at module load
    build = agent_build()
    return {"commands": [{"id": c.id, "command": c.command, "payload": c.payload} for c in pending],
            "checkin_interval_seconds": settings.CHECKIN_INTERVAL_SECONDS,
            "latest_agent_version": build["version"],
            "agent_sha256": build["sha256"],
            "agent_url": f"{settings.PUBLIC_URL}/downloads/TSS-MDM-Agent.exe"}


class EventIn(BaseModel):
    event: str
    detail: str = ""


@router.post("/event", status_code=201)
def device_event(body: EventIn, request: Request, db: Session = Depends(get_db),
                 device: Device = Depends(get_current_device)):
    """A device telling us something happened to it — notably that it is shutting down.

    Deliberately minimal: the agent calls this from Windows' shutdown handler, where it
    has roughly three seconds before the process is killed, so there is no inventory
    round-trip and nothing to wait on.
    """
    if body.event not in DEVICE_EVENTS:
        raise HTTPException(400, f"event must be one of {DEVICE_EVENTS}")
    db.add(DeviceEvent(device_id=device.id, event=body.event, detail=body.detail[:255]))
    device.last_seen_at = utcnow()
    db.commit()
    return {"recorded": body.event}
