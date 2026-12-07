## What this changes

<!-- One or two sentences. What is different after this merges? -->

## Why

<!-- The problem, not the solution. Link an issue if there is one. -->

## How it was verified

<!-- Delete what doesn't apply. "Didn't test it" is a valid answer — say so. -->

- [ ] `cd server && python -m pytest -q`
- [ ] `cd agents/rust && cargo test`
- [ ] `cargo check --target x86_64-pc-windows-gnu` (agent changes must compile for Windows)
- [ ] Ran it on a real Windows machine
- [ ] Checked the console in a browser

## Risk

<!-- Anything that touches these deserves a sentence: -->
<!-- schema migrations · the agent's check-in loop · enrollment · destructive commands -->

- [ ] This adds or changes a database column (see `ensure_columns()` — new columns need a `server_default`)
- [ ] This changes agent behaviour (remember: devices do not self-update yet)
- [ ] This is destructive or hard to reverse
