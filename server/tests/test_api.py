import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ.update(MDM_DATA_DIR=_tmp, MDM_DATABASE_URL=os.getenv("TEST_DATABASE_URL", f"sqlite:///{_tmp}/test.db"), MDM_SECRET_KEY="test-secret-key-for-pytest-only-0123456789",
                  MDM_SUPERADMIN_EMAIL="root@tss.test", MDM_SUPERADMIN_PASSWORD="Initial-Pass-123!",
                  MDM_MAX_FAILED_LOGINS="3")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.enroll_key import normalize_key
from app.main import app  # noqa: E402

NEW_PW = "Brand-New-Pass-456!"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def login(c, email, pw):
    r = c.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture(scope="module")
def su(client):
    """Super admin headers, after the forced first-login password change."""
    h = login(client, "root@tss.test", "Initial-Pass-123!")
    assert client.get("/api/devices", headers=h).status_code == 403  # blocked until password change
    r = client.post("/api/auth/change-password", headers=h,
                    json={"current_password": "Initial-Pass-123!", "new_password": NEW_PW})
    assert r.status_code == 200, r.text
    assert client.get("/api/devices", headers=h).status_code == 401  # old session revoked
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_health_and_ui(client):
    assert client.get("/api/health").json()["status"] == "ok"
    r = client.get("/")
    assert r.status_code == 200 and "TSS MDM" in r.text
    assert "Content-Security-Policy" in r.headers
    assert client.get("/downloads/../../etc/passwd").status_code == 404


def test_unauthenticated_rejected(client):
    for path in ("/api/devices", "/api/users", "/api/dashboard", "/api/audit"):
        assert client.get(path).status_code == 401


def test_weak_password_rejected(client, su):
    r = client.post("/api/auth/change-password", headers=su, json={"current_password": NEW_PW, "new_password": "short"})
    assert r.status_code == 400 and "12 characters" in r.json()["detail"]


def test_lockout_after_failed_logins(client, su):
    r = client.post("/api/users", headers=su, json={"email": "lock@tss.test", "name": "Lock", "role": "viewer"})
    assert r.status_code == 201
    temp = r.json()["temporary_password"]
    for _ in range(3):
        assert client.post("/api/auth/login", json={"email": "lock@tss.test", "password": "nope"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "lock@tss.test", "password": temp}).status_code == 423


def test_rbac(client, su):
    r = client.post("/api/users", headers=su, json={"email": "view@tss.test", "name": "V", "role": "viewer"})
    temp = r.json()["temporary_password"]
    h = login(client, "view@tss.test", temp)
    r = client.post("/api/auth/change-password", headers=h, json={"current_password": temp, "new_password": NEW_PW})
    vh = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get("/api/devices", headers=vh).status_code == 200
    assert client.get("/api/users", headers=vh).status_code == 403
    assert client.post("/api/enrollment/tokens", headers=vh, json={"name": "x"}).status_code == 403
    assert client.post("/api/groups", headers=vh, json={"name": "x"}).status_code == 403
    assert client.get("/api/audit", headers=vh).status_code == 403
    # role change revokes the old session
    uid = r.json()["user"]["id"]
    client.patch(f"/api/users/{uid}", headers=su, json={"role": "technician"})
    assert client.get("/api/devices", headers=vh).status_code == 401


def test_cannot_remove_last_super_admin(client, su):
    me = client.get("/api/auth/me", headers=su).json()
    assert client.patch(f"/api/users/{me['id']}", headers=su, json={"role": "admin"}).status_code == 400
    assert client.delete(f"/api/users/{me['id']}", headers=su).status_code == 400


def test_enrollment_inventory_and_commands(client, su):
    g = client.post("/api/groups", headers=su, json={"name": "Store Bandra"}).json()
    t = client.post("/api/enrollment/tokens", headers=su, json={
        "name": "Bandra tablets", "platform": "android", "group_id": g["id"], "max_uses": 2,
        "assigned_user": "store.bandra@tss.test"}).json()
    assert t["usable"] and "enroll_url" not in t
    assert normalize_key(t["token"]) == t["token"]  # the API hands back a canonical key
    # The QR endpoint and the public landing page are gone: a key is the whole flow.
    assert client.get(f"/api/enrollment/tokens/{t['id']}/qr", headers=su).status_code == 404
    assert client.get(f"/enroll/{t['token']}").status_code == 404

    inv = {"name": "Tab-01", "model": "Galaxy Tab A9", "manufacturer": "Samsung", "os_version": "14",
           "serial_number": "R9XYZ", "hardware_id": "hw-1", "battery_level": 15, "storage_total_gb": 64,
           "storage_free_gb": 3, "is_encrypted": False, "custom_field": "kept",
           "installed_apps": [{"name": "Chrome", "id": "com.android.chrome"}]}
    # wrong platform for this token
    assert client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows", "inventory": inv}).status_code == 403
    r = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "android", "inventory": inv})
    assert r.status_code == 201, r.text
    dev = r.json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}

    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["group_name"] == "Store Bandra" and d["assigned_user"] == "store.bandra@tss.test"
    assert d["online"] and d["extra"]["custom_field"] == "kept" and d["installed_apps"][0]["name"] == "Chrome"

    dash = client.get("/api/dashboard", headers=su).json()
    assert dash["total"] == 1 and dash["by_platform"]["android"] == 1
    assert dash["alerts"] == {"low_battery": 1, "low_storage": 1, "unencrypted": 1,
                              "no_antivirus": 0, "firewall_off": 0, "stale_signatures": 0}

    # command round-trip
    c = client.post(f"/api/devices/{dev['device_id']}/commands", headers=su, json={"command": "refresh_inventory"}).json()
    r = client.post("/api/agent/checkin", headers=auth, json={"inventory": {"battery_level": 80}}).json()
    assert r["commands"][0]["id"] == c["id"]
    client.post("/api/agent/checkin", headers=auth, json={"command_results": [{"id": c["id"], "status": "succeeded", "result": "ok"}]})
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["battery_level"] == 80 and d["commands"][0]["status"] == "succeeded"
    assert client.post(f"/api/devices/{dev['device_id']}/commands", headers=su, json={"command": "rm -rf"}).status_code == 400

    # bad credentials
    bad = {"Authorization": f"Device {dev['device_id']}:wrong"}
    assert client.post("/api/agent/checkin", headers=bad, json={}).status_code == 401

    # re-enroll same hardware => same record, new secret; max_uses then exhausted
    r2 = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "android", "inventory": inv}).json()
    assert r2["device_id"] == dev["device_id"]
    assert client.post("/api/agent/checkin", headers=auth, json={}).status_code == 401
    assert client.post("/api/agent/enroll", json={"token": t["token"], "platform": "android",
                                                  "inventory": {**inv, "hardware_id": "hw-2"}}).status_code == 403

    # search, filter, CSV
    assert client.get("/api/devices?q=r9xyz", headers=su).json()["total"] == 1
    assert client.get("/api/devices?platform=ios", headers=su).json()["total"] == 0
    assert "Tab-01" in client.get("/api/devices/export.csv", headers=su).text

    # retire => agent locked out
    auth2 = {"Authorization": f"Device {r2['device_id']}:{r2['device_secret']}"}
    client.post(f"/api/devices/{dev['device_id']}/retire", headers=su)
    assert client.post("/api/agent/checkin", headers=auth2, json={}).status_code == 410

    # revoke token
    t2 = client.post("/api/enrollment/tokens", headers=su, json={"name": "temp"}).json()
    client.post(f"/api/enrollment/tokens/{t2['id']}/revoke", headers=su)
    assert client.post("/api/agent/enroll", json={"token": t2["token"], "platform": "macos", "inventory": {}}).status_code == 403


def test_inventory_validation(client, su):
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "v"}).json()
    r = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows", "inventory": {"battery_level": 500}})
    assert r.status_code == 422
    r = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "symbian", "inventory": {}})
    assert r.status_code == 400


def test_remote_actions(client, su):
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "ra"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"name": "PC1", "hardware_id": "ra-1"}}).json()
    did = dev["device_id"]
    # technician can lock, but not reboot/shutdown (sensitive -> admin)
    tech = client.post("/api/users", headers=su, json={"email": "tech@tss.test", "name": "T", "role": "technician"}).json()
    th = login(client, "tech@tss.test", tech["temporary_password"])
    r = client.post("/api/auth/change-password", headers=th, json={"current_password": tech["temporary_password"], "new_password": NEW_PW})
    th = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.post(f"/api/devices/{did}/commands", headers=th, json={"command": "lock"}).status_code == 201
    assert client.post(f"/api/devices/{did}/commands", headers=th, json={"command": "reboot"}).status_code == 403
    assert client.post(f"/api/devices/{did}/commands", headers=su, json={"command": "reboot"}).status_code == 201
    assert client.post(f"/api/devices/{did}/commands", headers=su, json={"command": "shutdown"}).status_code == 201
    # agent receives them
    auth = {"Authorization": f"Device {did}:{dev['device_secret']}"}
    cmds = client.post("/api/agent/checkin", headers=auth, json={}).json()["commands"]
    assert {c["command"] for c in cmds} == {"lock", "reboot", "shutdown"}


def test_run_script(client, su):
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "rs"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"name": "PC2", "hardware_id": "rs-1"}}).json()
    did = dev["device_id"]
    # empty script rejected; technician can't run scripts
    assert client.post(f"/api/devices/{did}/commands", headers=su, json={"command": "run_script", "payload": {"script": "  "}}).status_code == 400
    tech = client.post("/api/users", headers=su, json={"email": "t2@tss.test", "name": "T2", "role": "technician"}).json()
    th = login(client, "t2@tss.test", tech["temporary_password"])
    r = client.post("/api/auth/change-password", headers=th, json={"current_password": tech["temporary_password"], "new_password": NEW_PW})
    th = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.post(f"/api/devices/{did}/commands", headers=th, json={"command": "run_script", "payload": {"script": "echo hi"}}).status_code == 403
    # admin queues it; agent receives it with payload; result round-trips
    c = client.post(f"/api/devices/{did}/commands", headers=su, json={"command": "run_script", "payload": {"script": "Get-Date", "shell": "powershell"}}).json()
    auth = {"Authorization": f"Device {did}:{dev['device_secret']}"}
    got = client.post("/api/agent/checkin", headers=auth, json={}).json()["commands"][0]
    assert got["command"] == "run_script" and got["payload"]["script"] == "Get-Date"
    client.post("/api/agent/checkin", headers=auth, json={"command_results": [{"id": c["id"], "status": "succeeded", "result": "2026-01-01"}]})
    d = client.get(f"/api/devices/{did}", headers=su).json()
    assert d["commands"][0]["status"] == "succeeded" and "2026" in d["commands"][0]["result"]


def test_longpoll_checkin(client, su):
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "lp"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "linux",
                                                 "inventory": {"name": "LP", "hardware_id": "lp-1"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}
    # already-pending command returns immediately even with wait set
    client.post(f"/api/devices/{dev['device_id']}/commands", headers=su, json={"command": "lock"})
    import time as _t
    start = _t.monotonic()
    r = client.post("/api/agent/checkin?wait=5", headers=auth, json={}).json()
    assert r["commands"][0]["command"] == "lock" and _t.monotonic() - start < 2
    # no commands: long-poll holds ~wait seconds then returns empty
    start = _t.monotonic()
    r = client.post("/api/agent/checkin?wait=2", headers=auth, json={}).json()
    assert r["commands"] == [] and _t.monotonic() - start >= 1.5


def test_checkin_advertises_agent_version(client, su):
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "av"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "linux",
                                                 "inventory": {"name": "L", "hardware_id": "av-1"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}
    r = client.post("/api/agent/checkin", headers=auth, json={}).json()
    assert r["latest_agent_version"] and r["checkin_interval_seconds"] == 10


def test_agent_exe_download(client, su):
    """The one download: the agent installer, which anyone can fetch (it holds no secrets)."""
    r = client.get("/downloads/TSS-MDM-Agent.exe")
    assert r.status_code in (200, 404)  # 404 only when the CI-built exe isn't checked out
    assert client.get("/downloads/anything-else.ps1").status_code == 404


def test_keys_are_typed_by_humans(client, su):
    """A key typed with the wrong case/spacing, or with 0/O and 1/I/L swapped, still works."""
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "Typing"}).json()
    key = t["token"]
    assert key.startswith("TSSM-") and len(key) == 14

    sloppy = key.lower().replace("-", " ")
    r = client.post("/api/agent/enroll", json={"token": sloppy, "platform": "windows",
                                               "inventory": {"hardware_id": "typo-pc"}})
    assert r.status_code == 201, r.text

    # Same PC, key typed yet another way -> still one device, not a duplicate.
    again = client.post("/api/agent/enroll", json={"token": key.replace("-", ""), "platform": "windows",
                                                   "inventory": {"hardware_id": "typo-pc"}})
    assert again.status_code == 201
    assert again.json()["device_id"] == r.json()["device_id"]
    assert client.get("/api/devices?q=typo-pc", headers=su).json()["total"] <= 1

    # Garbage never reaches the database.
    assert client.post("/api/agent/enroll", json={"token": "hello", "platform": "windows",
                                                  "inventory": {}}).status_code == 403


def test_enroll_brute_force_is_rate_limited(client, su):
    """Short keys are only safe because guessing them at machine speed is blocked."""
    import app.security as security
    security._enroll_fails.clear()
    try:
        codes = [client.post("/api/agent/enroll",
                             json={"token": f"TSSM-AAAA-{i:04d}", "platform": "windows",
                                   "inventory": {}}).status_code
                 for i in range(security.ENROLL_FAIL_LIMIT + 2)]
        assert codes[0] == 403 and codes[-1] == 429
        # A valid key is refused too while the IP is cooling off.
        t = client.post("/api/enrollment/tokens", headers=su, json={"name": "blocked"}).json()
        assert client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                      "inventory": {}}).status_code == 429
    finally:
        security._enroll_fails.clear()

def test_audit_log_records_actions(client, su):
    actions = {a["action"] for a in client.get("/api/audit?page_size=500", headers=su).json()["items"]}
    for a in ("auth.login", "auth.password_changed", "user.created", "device.enrolled", "device.retired",
              "enrollment.token_revoked", "auth.locked"):
        assert a in actions, a


def test_device_events_and_shutdown_notification(client, su):
    """The device tells the server it is going down, rather than just going quiet."""
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "power"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"hardware_id": "power-pc"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}

    # Enrolling is itself the first event on the device's timeline.
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert [e["event"] for e in d["events"]] == ["enrolled"]
    assert d["power_state"] == "on"

    assert client.post("/api/agent/event", headers=auth,
                       json={"event": "startup", "detail": "agent 1.0.0"}).status_code == 201
    assert client.post("/api/agent/event", headers=auth,
                       json={"event": "shutdown", "detail": "reported by agent"}).status_code == 201

    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert [e["event"] for e in d["events"]] == ["shutdown", "startup", "enrolled"]
    assert d["power_state"] == "off"          # the device said so; not inferred from silence
    assert d["events"][0]["detail"] == "reported by agent"

    # Coming back up flips it, and the shutdown stays on the record.
    client.post("/api/agent/event", headers=auth, json={"event": "startup"})
    assert client.get(f"/api/devices/{dev['device_id']}", headers=su).json()["power_state"] == "on"

    # Only known events, and only from an authenticated device.
    assert client.post("/api/agent/event", headers=auth, json={"event": "pwned"}).status_code == 400
    assert client.post("/api/agent/event", json={"event": "shutdown"}).status_code == 401


def test_two_way_communication(client, su):
    """Server -> device and device -> server, over the same check-in connection."""
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "2way"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"hardware_id": "2way-pc"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}

    # 1. Device -> server: inventory the admin can immediately read back.
    client.post("/api/agent/checkin", headers=auth, json={"inventory": {
        "logged_in_user": "TSS\\kashif", "is_encrypted": True, "mac_address": "AA:BB:CC:DD:EE:FF",
        "wifi_ssid": "TSS-Office", "installed_apps": [{"name": "Chrome", "version": "131.0"}]}})
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["logged_in_user"] == "TSS\\kashif" and d["is_encrypted"] is True
    assert d["mac_address"] == "AA:BB:CC:DD:EE:FF" and d["wifi_ssid"] == "TSS-Office"
    assert d["installed_apps"][0]["name"] == "Chrome"

    # 2. Server -> device: an admin queues work, the device receives it on check-in.
    cmd = client.post(f"/api/devices/{dev['device_id']}/commands", headers=su,
                      json={"command": "lock"}).json()
    got = client.post("/api/agent/checkin", headers=auth, json={}).json()
    assert [c["id"] for c in got["commands"]] == [cmd["id"]]

    # 3. Device -> server again: the result of that work closes the loop.
    client.post("/api/agent/checkin", headers=auth, json={
        "command_results": [{"id": cmd["id"], "status": "succeeded", "result": "locked"}]})
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["commands"][0]["status"] == "succeeded" and d["commands"][0]["result"] == "locked"

    # The same command is not handed out twice.
    assert client.post("/api/agent/checkin", headers=auth, json={}).json()["commands"] == []


def test_dashboard_encryption_alert_can_actually_fire(client, su):
    """The unencrypted alert was dead before the agent reported is_encrypted."""
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "enc"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"hardware_id": "enc-pc",
                                                               "is_encrypted": False}}).json()
    assert client.get("/api/dashboard", headers=su).json()["alerts"]["unencrypted"] >= 1
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}
    client.post("/api/agent/checkin", headers=auth, json={"inventory": {"is_encrypted": True}})
    assert client.get(f"/api/devices/{dev['device_id']}", headers=su).json()["is_encrypted"] is True


def test_one_bad_field_never_costs_a_whole_checkin(client, su):
    """A device reporting an unreadable timestamp must still check in.

    Rejecting the payload would drop its inventory *and* its last-seen time, so the
    machine would look permanently offline while retrying every few minutes.
    """
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "robust"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"hardware_id": "robust-pc"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}

    for bad in ["", "not-a-date", "12/1/2026 6:24:28 PM", "\u200e01/12/2026", "0000"]:
        r = client.post("/api/agent/checkin", headers=auth,
                        json={"inventory": {"last_boot_at": bad, "cpu": "Intel i7"}})
        assert r.status_code == 200, f"{bad!r} broke the check-in: {r.text}"

    # The good fields in that same payload still landed.
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["cpu"] == "Intel i7" and d["last_boot_at"] is None and d["online"]

    # And a timestamp we *can* read is stored, with or without a timezone.
    for good in ["2026-11-30T08:15:00+00:00", "2026-11-30T08:15:00Z", "2026-11-30T08:15:00"]:
        client.post("/api/agent/checkin", headers=auth, json={"inventory": {"last_boot_at": good}})
        assert client.get(f"/api/devices/{dev['device_id']}",
                          headers=su).json()["last_boot_at"].startswith("2026-11-30T08:15:00")


def test_security_posture_reporting(client, su):
    """Defender and firewall state reach the device record and the dashboard alerts."""
    t = client.post("/api/enrollment/tokens", headers=su, json={"name": "posture"}).json()
    dev = client.post("/api/agent/enroll", json={"token": t["token"], "platform": "windows",
                                                 "inventory": {"hardware_id": "posture-pc"}}).json()
    auth = {"Authorization": f"Device {dev['device_id']}:{dev['device_secret']}"}

    # A device that has never reported is "unknown", and must not be counted as unsafe.
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["antivirus_enabled"] is None and d["firewall_enabled"] is None
    alerts = client.get("/api/dashboard", headers=su).json()["alerts"]
    assert alerts["no_antivirus"] == 0 and alerts["firewall_off"] == 0

    client.post("/api/agent/checkin", headers=auth, json={"inventory": {
        "antivirus_enabled": False, "antivirus_name": "Microsoft Defender",
        "antivirus_signature_age_days": 12, "firewall_enabled": False}})
    d = client.get(f"/api/devices/{dev['device_id']}", headers=su).json()
    assert d["antivirus_enabled"] is False and d["antivirus_name"] == "Microsoft Defender"
    assert d["firewall_enabled"] is False

    alerts = client.get("/api/dashboard", headers=su).json()["alerts"]
    assert alerts["no_antivirus"] == 1 and alerts["firewall_off"] == 1
    assert alerts["stale_signatures"] == 1

    # Turning protection back on clears the alerts.
    client.post("/api/agent/checkin", headers=auth, json={"inventory": {
        "antivirus_enabled": True, "antivirus_signature_age_days": 0, "firewall_enabled": True}})
    alerts = client.get("/api/dashboard", headers=su).json()["alerts"]
    assert alerts["no_antivirus"] == 0 and alerts["firewall_off"] == 0
