# TSS MDM — product requirements & status

**Last updated:** 3 December 2026 · reflects `main` @ `cdc34cb`

In-house device management for The Souled Store. Built because the commercial options
(Hexnode, Intune, Jamf) price per device per month across a fleet that is mostly
warehouse and store machines, and because we want the inventory data in our own
database next to everything else.

---

## 1. Status at a glance

| Area | State |
|---|---|
| Enrollment | **Shipped** — one key, one `.exe` |
| Hardware & software inventory | **Shipped** |
| Remote actions | **Shipped** — 6 of 7 commands; wipe is server-side only |
| Power events (shutdown reporting) | **Shipped**, unverified on real hardware |
| Groups, RBAC, audit log | **Shipped** |
| Dashboard & CSV export | **Shipped** |
| Agent self-update | **Half done** — module written and tested, not wired in |
| Remote wipe | **Half done** — server complete, agent erase not implemented |
| Policies & compliance | **Not started** — the largest remaining gap |
| Apple / Android | **Not started** — needs external accounts |

Windows is the only platform with a complete agent. The macOS/Linux build compiles and
reports partial inventory, but is not a supported target.

---

## 2. What it does today

### Enrollment

One short key, one executable, nothing else. No QR code, no link, no command to copy.

1. Console → Enrollment → **+ New enrollment key** → `TSSM-4K7P-9XQ2`
2. On the PC, run `TSS-MDM-Agent.exe`, approve the Windows admin prompt
3. Type the key, click **Enroll**

The server address is baked into the `.exe` at build time (`MDM_SERVER_URL`), which is
what lets the key stand alone. Keys use the Crockford base32 alphabet, so the
characters people actually mistype — `1`/`I`/`L` and `0`/`O` — are corrected on input
rather than rejected. Case, spaces and dashes are all ignored.

Keys are expiring, revocable and optionally use-limited. Because they are short enough
to type, failed enrollments are rate-limited per IP (10 per 10 minutes); without that,
a 12-character key would be guessable at machine speed.

Headless enrollment for GPO/Intune rollout: `TSS-MDM-Agent.exe --key TSSM-4K7P-9XQ2`.

### Inventory

Every check-in carries hostname, hardware id and agent version. A full inventory goes
up every 5 minutes:

- OS version, CPU, RAM, disk total/free
- Manufacturer, model, serial number
- Signed-in user, last boot time
- BitLocker encryption state
- MAC address, Wi-Fi SSID, IP (local and public)

Installed software is read from the uninstall registry keys — **not** `Win32_Product`,
which is slow and can trigger MSI self-repair on every query — capped at 400 entries
and sent every 6 hours, or immediately on **Refresh inventory**.

`hardware_id` is the SMBIOS UUID, falling back to the Windows MachineGuid. It is what
makes re-running the installer re-enroll the existing device instead of creating a
duplicate record.

### Remote actions

Queued by an admin, collected by the device on its next check-in, result reported back.

| Command | Minimum role | Agent |
|---|---|---|
| `refresh_inventory` | technician | ✅ |
| `send_message` | technician | ✅ |
| `lock` | technician | ✅ |
| `reboot` | admin | ✅ |
| `shutdown` | admin | ✅ |
| `run_script` | admin | ✅ PowerShell or cmd |
| `wipe` | **super admin** | ❌ not implemented |

### Power events

The agent reports `startup`, `shutdown` and `logoff` rather than leaving the console to
infer state from silence. On Windows it holds a hidden top-level window and answers
`WM_ENDSESSION`, posting a beacon before the process is killed.

The pairing is what makes it trustworthy: **a `startup` with no `shutdown` before it
means the machine lost power or crashed**, and the Events tab flags it as such. The
device page shows *Powered on* / *Shut down* from these events, separately from
*Online* / *Offline*, which only reflects check-in freshness.

### Access control

Four roles, each a superset of the last:

| Role | Can |
|---|---|
| Viewer | dashboard, devices, groups (read-only) |
| Technician | + create keys, edit devices, send safe commands |
| Admin | + groups, retire/delete devices, revoke keys, audit log, reboot/shutdown/scripts |
| Super Admin | + manage admin users and roles, wipe |

bcrypt passwords (12+ chars, mixed classes), forced change at first login, sessions
revoked on password or role change, per-device secrets stored as SHA-256 hashes, strict
CSP and security headers, and a full audit log of every admin action.

### Console

Single-page vanilla JS, no build step. Dashboard with fleet counts, platform/ownership
breakdown, 14-day enrollment sparkline and three alerts (low battery, low storage,
unencrypted). Device list with search and filters, CSV export, and a device detail page
with Overview / Apps / Commands / Events / Activity tabs.

---

## 3. Architecture

```
Admin browser ──HTTPS──► FastAPI + static console
                              │
                              ├── Admin API   (auth, users, devices, groups, enrollment, dashboard, audit)
                              ├── Agent API   (enroll, checkin, event)
                              └── PostgreSQL (SQLite for dev)
                              ▲
Windows agent ──HTTPS long-poll──┘
```

**One binary, two jobs.** `agents/rust/` builds a single `.exe`. No arguments opens the
enrollment window; `--service` is the background process the scheduled task runs.

**Long-poll, not push.** The agent calls `POST /api/agent/checkin?wait=25`; the server
holds the request open until a command appears or 25 seconds pass. Commands land in
about a second and an idle agent costs roughly no CPU. **The roadmap's "push wake-ups"
line (APNs/FCM/WNS) is obsolete — long-poll already delivers what push was meant to
buy.**

**Install shape.** `C:\ProgramData\TSSMDM\tss-agent.exe`, scheduled task `TSS MDM Agent`
running as `SYSTEM`, registered from XML so three things can be set that `schtasks`
can't: no execution time limit (the default 72h was killing the agent every three
days), `IgnoreNew` so the repeating trigger can't double it up, and a 5-minute
repeating trigger that restarts the agent if it ever dies.

**TLS.** The agent uses the OS TLS stack (schannel on Windows), so it inherits the
machine's certificate store and proxy settings — the usual reason an agent works at a
desk and fails on a corporate network.

### Data model

| Table | Holds |
|---|---|
| `admin_users` | console logins, roles, lockout state |
| `enrollment_tokens` | keys, their limits and who made them |
| `devices` | one row per machine, all inventory |
| `device_groups` | grouping for assignment |
| `device_commands` | the queue and its results |
| `device_events` | what the device did (enrolled/startup/shutdown/logoff) |
| `audit_logs` | what admins did |

There is no Alembic. `ensure_columns()` in `server/app/main.py` adds missing columns on
boot and refuses any that would be `NOT NULL` without a server default, since those
can't be added to a populated table.

### Deployment

Railway (`railway.json`, Dockerfile), currently
`https://tss-mdm-production.up.railway.app`. Also runs under `docker compose` with
Caddy terminating TLS for a real domain. CI builds the Windows `.exe`, fails the build
if it doesn't point at the expected server, and commits the binary so the console can
serve it.

---

## 4. In flight

### Agent self-update — module written, not wired in

Without this, **every device runs the agent version it was enrolled with, forever**, and
every later agent-side feature reaches only machines enrolled after it ships. It is a
prerequisite for the roadmap, not an item on it.

Server side is complete: check-in returns `latest_agent_version`, `agent_sha256` and
`agent_url`. `agents/rust/src/update.rs` implements download → verify hash → confirm
the binary reports the expected version → rename the running exe aside → move the new
one in. Unit tests pass.

What remains is roughly 15 lines wiring it into `run_loop`. Exact code and anchors are
in **[PRD-selfupdate-and-remote-wipe.md](PRD-selfupdate-and-remote-wipe.md)**.

> **Operational note:** `MDM_AGENT_VERSION` in `server/app/config.py` is what gets
> advertised. Bump it when shipping a new agent or nothing will ever update.

### Remote wipe — server done, agent erase not implemented

Today "Retire" only sets a database flag; the machine keeps working and keeps its data.
A lost laptop is in practice unprotected.

Server side is complete and gated: super admin only, the request must carry
`confirm_device_name` matching exactly, the target `device_id` is stamped into the
payload so the agent can refuse anything not addressed to it, and the audit entry is
written before the commit because the device probably won't report back.

The agent-side erase is specified but not built. Design, safeguards and acceptance
criteria are in the implementation PRD.

**Limitation to state plainly in the UI:** wipe is best-effort. A thief who never
connects the machine to a network never receives the command. True of every agent-based
MDM. It is why wipe pairs with *enforced* encryption rather than replacing it.

---

## 5. Roadmap

### Next — days each, fits the current architecture

1. **Finish self-update.** Unblocks everything below for existing devices.
2. **Alerts that notify.** The dashboard counts unencrypted and low-storage devices;
   nobody is ever told. Email or Slack on threshold breach, new enrollment, or a device
   going quiet. Pure delivery — the analysis already exists.
3. **Defender & firewall status.** One `Get-MpComputerStatus` call. The cheapest
   credibility jump available: "is anything on this fleet unprotected" is the first
   question anyone asks of an MDM.
4. **Group actions.** Commands are per-device only, so patching 60 laptops is 60 clicks.
5. **Windows Update status.** Pending count, last install, reboot-pending. Reporting
   first; enforcement is much bigger and most of the value is in simply knowing.
6. **Search the software inventory.** "Which machines still have the old POS client?" is
   currently unanswerable without opening every device page. Server-side only, so it
   reaches existing devices immediately.
7. **Saved script library.** `run_script` takes free text typed fresh each time. Named,
   reviewed, reusable scripts narrow the blast radius of the most dangerous command.
8. **Bulk enrollment / email invites.** A CSV or a mail-out makes a 200-device rollout
   practical.

### Then — weeks each

9. **Policies & compliance.** Profiles assigned to groups (password rules, lock
   timeout, firewall on, encryption required) with each device marked compliant or not.
   **The largest structural gap** — everything else is a feature; this is what turns an
   inventory tool into device management.
10. **Software deployment.** `winget`/MSI push. Pairs with inventory search: find the
    machines missing something, fix them in the same screen.
11. **Finish remote wipe.**
12. **Removable-storage control.** Registry policy. Useful where machines are
    physically accessible to many people.
13. **Device location.** `latitude`/`longitude` columns exist and the device page
    already renders a map link — nothing fills them. Same half-built pattern the
    encryption alert had.
14. **Google Workspace SSO** so offboarding actually removes console access.
15. **Prune `device_events`.** ~2 rows/device/day, unbounded. 500 devices ≈ 365k
    rows/year. An hour now, a migration later.

### Later — months, new protocols and external accounts

16. **Native Windows MDM (OMA-DM)** for real CSP policy, BitLocker key escrow,
    enforced wipe.
17. **Apple (APNs + Apple Business Manager)** and **Android Enterprise**. Gated on
    account applications as much as code — start the paperwork early.
18. **Kiosk mode** for store tablets and POS. Clearest retail win, depends on 16/17.
19. **Remote view & file transfer.** What the helpdesk asks for first.

---

## 6. Known limitations

- **No device gets agent updates** until self-update is wired in.
- **The shutdown hook is unverified on real hardware.** It runs as `SYSTEM` in session
  0 and nobody has confirmed the broadcast arrives there. If it doesn't, you'll see
  `startup` events with no `shutdown` before them — which the Events tab already flags,
  so the failure is visible rather than silent.
- **Nobody has run the installer on a real Windows machine.** CI proves it compiles,
  links and points at the right server. That is not the same thing.
- **Check-in validation is strict.** One malformed field can reject a whole payload,
  costing that device its inventory *and* its last-seen time, so it looks permanently
  offline. Fixed for `last_boot_at`; `battery_level`, `name` and lat/long bounds carry
  the same shape of risk. The durable fix is validating inventory field-by-field.
- **Apple and Android devices cannot really enroll.** The data model supports them; the
  agent does not.
- **The repository is public** on a personal GitHub account. No secrets are committed
  — config comes from environment variables — but the enrollment protocol and agent
  internals are readable by anyone.

---

## 7. Engineering notes

Things that have already cost time, kept here so they don't cost it twice.

- `Base.metadata.create_all()` adds missing **tables**, never missing **columns**. Give
  new columns a `server_default` or `ensure_columns()` can't add them to a populated
  table.
- `run()` in the agent returns stdout **and** stderr concatenated — right for reporting
  a command's result, wrong for parsing. Use `run_out()` when parsing. A stray warning
  line silently corrupted the installed-apps JSON.
- A message-only (`HWND_MESSAGE`) window does **not** receive the shutdown broadcast.
  `shutdown.rs` uses a real top-level window that is simply never shown.
- Windows won't let you overwrite a running `.exe` but will let you rename one. That's
  why self-update renames rather than writing over.
- Scheduled tasks created with plain `schtasks /Create` get a 72-hour execution limit.
  Register from XML.
- Enrollment keys are short, so the rate limiter is load-bearing, not a nicety.

### Build & test

```bash
# server — 20 tests
cd server && python -m pytest -q

# agent — both targets must stay clean
cd agents/rust
cargo test
cargo check --target x86_64-pc-windows-gnu   # type-checks Windows code from macOS
cargo build --release

# agent against a local server
MDM_SERVER_URL=http://127.0.0.1:8000 cargo build --release
./target/release/tss-agent --key TSSM-XXXX-XXXX
```

The Windows target check needs no linker and no Windows machine, so there's no excuse
for pushing agent code that doesn't compile for the platform it ships to.
