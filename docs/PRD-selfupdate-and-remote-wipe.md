# PRD — Agent self-update & remote wipe

**Status:** server side complete and tested; agent side partially complete.
**Branch:** `device-events-and-inventory`
**Audience:** whoever picks up the agent work next (human or coding agent).

---

## 1. Context you need first

TSS MDM is in-house device management for The Souled Store. Two halves:

| Part | Where | What it is |
|---|---|---|
| Server | `server/` | FastAPI + a vanilla-JS console in `server/app/static/` |
| Agent | `agents/rust/` | One Rust binary: enrollment window *and* background service |

The agent is a single `.exe`. Run with no arguments it shows the enrollment window;
run with `--service` it is the background process that the scheduled task starts.
The MDM server address is baked in at build time via `MDM_SERVER_URL` (see
`.github/workflows/build-windows-agent.yml`), which is why enrollment needs nothing
but a key.

**How the two talk.** The agent long-polls `POST /api/agent/checkin?wait=25`. The
server holds that request open until a command appears or 25s pass, so commands land
in about a second and an idle agent costs roughly no CPU. The response carries queued
commands; the next check-in carries their results. There is no push channel and none
is needed — do not add one.

**Install shape on Windows.** `C:\ProgramData\TSSMDM\tss-agent.exe`, registered as a
scheduled task named `TSS MDM Agent` running as `SYSTEM`, defined from XML in
`install()` in `agents/rust/src/main.rs`. Three settings there matter for this work:

- `ExecutionTimeLimit = PT0S` — no time limit (the default 72h was killing the agent)
- `MultipleInstancesPolicy = IgnoreNew` — the repeating trigger can never double it up
- a 5-minute repeating trigger — **if the agent exits, this restarts it within 5 minutes**

That last one is load-bearing for self-update: the agent can simply exit and expect to
come back.

---

## 2. Feature A — agent self-update

### Why this is first

The server has always sent `latest_agent_version` on every check-in. The Rust agent
never read it. The PowerShell agent it replaced *did* self-update; that was lost in
the rewrite.

Consequence: **every device enrolled today runs today's agent forever.** Any agent-side
feature — including the wipe below — reaches only machines enrolled after it ships.
This is a prerequisite for the roadmap, not an item on it.

### Server side — DONE

`GET /api/agent/checkin` now returns three extra fields:

```json
{
  "latest_agent_version": "1.0.0",
  "agent_sha256": "<hex digest of the exe the server is serving>",
  "agent_url": "https://<server>/downloads/TSS-MDM-Agent.exe"
}
```

Implemented by `agent_build()` in `server/app/main.py`. It hashes
`agents/rust/dist/tss-agent.exe` and caches the digest against the file's mtime, so a
700 KB hash is not recomputed on every check-in. `MDM_AGENT_VERSION` (default in
`server/app/config.py`) is what gets advertised — **bump it when you ship a new agent,
or nothing will update.**

### Agent side — module written, NOT wired in

`agents/rust/src/update.rs` exists and is declared (`mod update;`, `main.rs:24`). It is
not called from anywhere, so `cargo check` currently emits four `never used` warnings.
That is the only thing wrong with it.

What it provides:

- `is_newer(latest, current) -> bool` — dotted numeric compare. Unparseable or empty
  input returns `false`, so a malformed advertisement can never look newer and can
  never trigger a downgrade.
- `clean_old(dir)` — deletes `tss-agent.old.exe` left by a previous update.
- `try_update(conf, latest, sha256, url, current) -> bool` — the whole update. Returns
  `true` when the new binary is in place and the caller should exit.

`try_update` does, in order: skip unless newer → download → **verify SHA-256 against
what the server advertised** → write `tss-agent.new.exe` → run it with `--version` and
confirm it reports the expected version → rename the running exe to `tss-agent.old.exe`
→ rename the new one into place → return `true`. Any failure leaves the working agent
untouched, and a failed second rename puts the original back.

Two non-obvious reasons it is shaped this way, both worth preserving:

1. **Windows will not let you overwrite a running `.exe`, but it will let you rename
   one.** That is why it renames rather than writing over.
2. **The `--version` check is loop protection.** If the server ever advertises a
   version the served binary does not actually carry, a hash-only check would update,
   restart, see "newer" again, and loop forever.

Unit tests for version comparison and SHA-256 (three known vectors) are in that file
and pass: `cd agents/rust && cargo test`.

### What is left to do

Wire it into the service loop in `agents/rust/src/main.rs`.

**1. Clean up after a previous update.** In `run_loop`, just after
`let _ = RUNNING_CONF.set(conf.clone());`:

```rust
update::clean_old(&conf_dir()); // tidy up after any previous self-update
```

`conf_dir`, `run_out` and `http` must be `pub` for `update.rs` to use them — check
whether that is already the case and add `pub` if not.

**2. Attempt an update on check-in.** In `run_loop`'s `match checkin(...)`, in the
`Ok(resp)` arm, **before** the `if let Some(cmds) = resp["commands"]...` block:

```rust
// Update before running commands: a newer agent may understand things this one
// doesn't, and the command stays queued until it is collected.
if !updated_this_run {
    updated_this_run = true; // only ever one attempt per process
    if update::try_update(
        &conf,
        resp["latest_agent_version"].as_str().unwrap_or(""),
        resp["agent_sha256"].as_str().unwrap_or(""),
        resp["agent_url"].as_str().unwrap_or(""),
        VERSION,
    ) {
        // New binary in place; exit and let the scheduled task start it.
        // Nothing is lost — queued commands are still pending.
        return;
    }
}
```

Declare `let mut updated_this_run = false;` alongside `send_full_next`. The flag plus
the task's 5-minute restart floor is what keeps a failing update from hammering the
server.

### Acceptance criteria

- [ ] `cargo check --target x86_64-pc-windows-gnu` is clean, no `never used` warnings
- [ ] `cargo test` passes
- [ ] An agent on an older version downloads, verifies, swaps and restarts on its own
- [ ] An agent on the current version does nothing (check CPU and network are idle)
- [ ] A deliberately wrong `agent_sha256` leaves the running agent untouched
- [ ] `tss-agent.old.exe` is gone after the next start

---

## 3. Feature B — remote wipe

### Why

Today, "Retire" sets `status = "retired"` in the database and the agent stops checking
in. **The machine itself keeps working and keeps all its data.** A lost or stolen
laptop is, in practice, unprotected. This is the one place the MDM fails at the thing
an MDM exists for.

### Server side — DONE

In `server/app/routers/devices.py`:

- `"wipe"` added to `ALLOWED_COMMANDS`
- new `SUPER_ADMIN_COMMANDS = {"wipe"}` — a tier above `SENSITIVE_COMMANDS`; **super
  admin only**, not admin
- the request must carry `payload.confirm_device_name` matching the device's name
  exactly, or it is a 400. A yes/no dialog is too easy to click on the wrong row and
  this cannot be undone
- the server stamps `payload.device_id` with the target's id
- an audit entry is written **before** the commit, so the record of who asked survives
  even though the device will probably never report back
- device `status` becomes `wipe_requested`, and a `wipe_requested` device event is
  recorded
- while in that state the device accepts no further commands except `refresh_inventory`

`DEVICE_EVENTS` in `server/app/models.py` already includes `wipe_requested` and
`wipe_started`.

### Agent side — NOT IMPLEMENTED

> **Note.** The agent-side erase was not written in the session that produced this
> document: the coding environment's safety classifier blocked edits implementing
> device erasure, which is a reasonable default for a tool that can edit arbitrary
> code. The design below is the specification to implement against. Decide
> deliberately whether you want this capability in your fleet before building it.

Add a `"wipe"` arm to `execute()` in `agents/rust/src/main.rs`, alongside `lock`,
`reboot` and `run_script`.

**Required safeguards — these are not optional:**

1. **Re-check the target.** Read `payload["device_id"]` and compare it against this
   agent's own `device_id` from `load_conf()`. If it is empty or does not match,
   refuse and report failure. This is what stops a bug in any future group fan-out
   from erasing a machine nobody named.
2. **Report before erasing.** `post_event(conf, "wipe_started", ..., 10)` first. After
   the erase begins the machine reports nothing ever again, so this is the last
   evidence that the command was received and acted on.
3. **Windows only.** The non-Windows build must compile and must refuse.

**Mechanism.** Two layers, because each covers the other's weakness:

- Drop the BitLocker key protectors on the system drive (`manage-bde`). On an encrypted
  disk this makes the data unreadable immediately — which is what matters if the thief
  pulls the power. Instant, and survives interruption.
- Then ask Windows to factory-reset (`systemreset`), which removes accounts and data
  properly. Thorough, but needs time and an intact recovery image.

**Honest limitation to document in the UI:** wipe is best-effort. A thief who never
connects the machine to a network never receives the command. This is true of every
agent-based MDM, Hexnode included. It is why wipe pairs with *enforced* encryption
rather than replacing it — encryption is what protects you when wipe cannot land.

### Console UI — NOT IMPLEMENTED

In `server/app/static/app.js`, `deviceDetailPage`:

- a **Wipe** button, rendered only when `state.user.role === "super_admin"`
- a confirmation modal requiring the operator to **type the device name**, with the
  submit button disabled until it matches — do not use the existing `confirmBox`
- copy that says plainly that this erases the device and cannot be undone
- a `wipe_requested` badge in the device list and on the detail page, distinct from
  `retired`

### Acceptance criteria

- [ ] A technician or admin gets 403; only super admin can queue it
- [ ] A wrong or missing `confirm_device_name` gets 400
- [ ] The audit log records who asked, before anything happens on the device
- [ ] An agent whose `device_id` does not match the payload refuses and says so
- [ ] A `wipe_started` event reaches the server before erasure begins
- [ ] The non-Windows build still compiles and refuses
- [ ] Tested on a throwaway VM. **Never on a machine anyone needs.**

---

## 4. How to test any of this

```bash
# server
cd server && python -m pytest -q          # 20 tests currently pass

# agent: both targets must stay clean
cd agents/rust
cargo test
cargo check --target x86_64-pc-windows-gnu   # type-checks Windows code from macOS/Linux
cargo build --release                         # host build, for smoke tests
```

The Windows target check needs no linker and no Windows machine, so there is no excuse
for pushing agent code that does not compile for the platform it ships to.

To exercise the agent against a local server, build with the address baked in:

```bash
MDM_SERVER_URL=http://127.0.0.1:8000 cargo build --release
./target/release/tss-agent --key TSSM-XXXX-XXXX
```

CI (`.github/workflows/build-windows-agent.yml`) builds the real `.exe`, fails the
build if it does not point at the expected server, and commits the binary so the
console can serve it.

---

## 5. Gotchas that have already cost time

- `Base.metadata.create_all()` adds missing **tables** but never missing **columns**.
  There is no Alembic. `ensure_columns()` in `server/app/main.py` adds them on boot and
  refuses any column that would be `NOT NULL` without a server default. Give new
  columns a `server_default` or they cannot be added to a populated table.
- Inventory fields are parsed strictly by Pydantic, and **one bad field rejects the
  whole check-in** — losing that device's inventory *and* its `last_seen_at`, so it
  looks permanently offline. `last_boot_at` is deliberately typed as a string and
  parsed leniently in `_parse_dt`. Do the same for anything new.
- `run()` in the agent returns stdout **and** stderr concatenated. Correct for
  reporting a command's result to an admin; wrong for parsing. Use `run_out()` when
  parsing output — a stray warning line silently corrupted the installed-apps JSON.
- A message-only (`HWND_MESSAGE`) window does **not** receive the shutdown broadcast.
  `shutdown.rs` uses a real top-level window that is simply never shown.
- The shutdown hook runs as SYSTEM in session 0 and **has not been confirmed on real
  hardware**. If the broadcast never arrives you will see `startup` events with no
  `shutdown` before them — which the Events tab already flags as a power loss.
