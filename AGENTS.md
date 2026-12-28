# AGENTS.md

Guidance for AI agents (and humans) working in this repository.

## What this is

`pacifica-obd` is an OBD-II and UDS (ISO 14229) diagnostics toolkit for a **2021
Chrysler Pacifica** talking to a **vLinker FS** (FTDI FT230X → STN1170-class)
USB adapter on macOS. Built on `python-OBD` for generic OBD-II and a hand-rolled
raw ELM327/STN transport for manufacturer-specific UDS work.

## Environment & commands

- Package manager: **uv**. Run anything via `uv run …`.
- Install/sync: `uv sync`
- Lint by hand (no configured linter): keep lines ≤ ~100 chars, no unused imports.
- Tests are manual/CLI; `tests/` holds standalone checks (no pytest needed):
  `uv run python tests/test_dump_resilience.py`. Add one if you change the
  protocol/CLI layer.

```sh
uv run pacifica-obd --help
uv run pacifica-obd ports
uv run pacifica-obd modules --start 7E0 --end 7E1 --timeout-ms 40 --json
```

## Layout

```
src/pacifica_obd/
  cli.py          argparse subcommands + Rich rendering
  tui.py          interactive Textual UI (run())
  web/            FastAPI app, routes, static JS front end, web/ai/ assistant
                  (web/repairs.py: before/after comparison; its route holds the only web clear;
                  web/summary.py: the one-page summary for a mechanic)
  capture.py      whole-vehicle UDS reads shared by every front end
  obd_generic.py  generic OBD-II reads over a python-OBD connection
  obd_link.py     the same reads over an adapter another front end already has open
  verdict.py      the one pre-trip verdict (pure)
  diag_session.py one diagnostic session kept alive for unlock-then-write
  guarded.py      the checks around a write or routine, shared by every front end
                  (clearing codes: obd_generic.clear_evidence / clear_reviewed)
  security.py     shared UDS 0x27 policy (one held seed per lease)
  seedkey.py      pluggable seed->key provider interface + short-secret brute force
  fca_keys.py     generated built-in FCA seed->key selector and algorithms
  uds.py          pure ISO-TP/UDS logic: frame reassembly, DTC decode, DID/write/routine
  adapter.py      device layer: find_port, bus config, module addressing, protocol snapshot/restore
  elm.py          raw ELM327/STN transport (Elm327, Elm327Error)
  raw_guard.py    read/confirm/deny classifier for raw AT/UDS commands
  obd_guard.py    which python-OBD commands a read path may send
  models.py       typed domain models (Vehicle, Module, Dtc, Reading, CaptureResult)
  profiles.py     data-driven VehicleProfile (years/powertrain/module buses/VIN year)
  pacifica_data.py  the bundled Pacifica dataset (modules, DIDs, DTC text)
  database.py     optional read-only view of an external ECU SQLite database
  store.py        SQLite + JSONL persistence (Store)
  private_files.py  owner-only files and directories
  report.py       json/xml/html dump rendering
  didsweep.py     bounded DID sweep planner + payload classifier
data/             the pacifica.json dataset
docs/
  chrysler-sgw.md          SGW, 12+8 bypass, Appcar/JScan path
  enhanced-diagnostics.md  roadmap P0–P6 toward manufacturer-aware UDS
  vehicle-support.md       cross-year/hybrid support matrix + profile design
  web-ui.md                web UI + AI layer design record
  screenshots.md           gallery of docs/images/*.webp; after a visible UI change run
                           `node tools/screenshots/take.js` (demo data only, never a real car)
```

## Architecture / separation of concerns

- **No port I/O or printing outside `adapter.py`/`elm.py`.** `uds.py`,
  `capture.py`, `obd_generic.py`, `verdict.py`, `models.py`, `profiles.py` and
  the guards are reusable by the CLI, the TUI, the web app, and any future front
  end: they take an already-open adapter or connection, never open one
  themselves, and never print. `cli.py` only wires argparse and renders; `tui.py`
  only renders and dispatches; `web/` only routes and renders.
- The device layer raises `AdapterError` (not `sys.exit`). Front ends decide how
  to report and exit.
- One owner talks to the adapter at a time (a single `ElmAdapter`/`Elm327`); do
  not let two components issue `cmd()` concurrently. The web app enforces this
  with a single worker thread; the TUI with a lock.

## Conventions

- Every read command supports `--json`; status messages go to **stderr** in JSON
  mode (`diag(args)`), data to **stdout**.
- Validate CLI inputs with `argparse` types (`_can_id`, `_did`, `_hex_request`,
  `_timeout_ms`) — reject bad input before opening the adapter.
- Adapter configuration must be checked: use `must_ok()` / `configure_bus()` and
  fail loudly on `?`.
- Reuse helpers; don't re-implement ISO-TP, DTC decoding, or DID reads.
- Prefer explicit, typed code and short docstrings.

## Hardware/protocol facts (do not regress these)

- The adapter reports `STN1170 v4.3.2`. ST presets: **33 = HS CAN 500K/11-bit
  (CAN-C, pins 6/14)**, **53 = MS CAN 125K/11-bit (CAN-IHS, pins 3/11)**.
- **Responses require spaces:** `_init()` sends `ATS1`. The parser also accepts
  compact 11-bit lines but do not disable spacing.
- ISO-TP: a **first frame is a full 8-byte classic-CAN frame**; single-frame
  length is 1–7; consecutive frames must be sequence-checked; frames are ≤ 8 bytes.
- Never persist adapter EEPROM: select protocols with `STP` (ST) / `ATTP` (AT),
  restore the snapshot from `current_protocol()`, and avoid `ATSP` writes.
- The **Security Gateway (SGW)** blocks writes on 2018+ vehicles; reads pass.
  Do not assume a write will succeed. See `docs/chrysler-sgw.md`.
- **Response addressing:** only `0x7E0`–`0x7E7` respond at `request + 8`. Most
  other 11-bit modules respond at `request − 0x280`. Always use the response ID
  captured by discovery (`modules`/`probe_ids`) rather than deriving `+8`.
- Per-module request/response IDs and DID maps for many modules are still
  unknown; see `docs/vehicle-support.md` §9.
- **Powertrain detection:** if a hybrid-only module answers (HCP `0x7E2` or
  BPCM `0x7E7`), it is a Pacifica **PHEV** — `profiles.detect_powertrain()`
  uses this because the VIN cannot tell gas from hybrid.
- **Non-standard address pairs need a receive filter, not manual flow control.**
  Before reading a module, point the adapter's receive filter at the responder
  (`ATCRA <resp>`; the TUI's `_address()` does this from the profile mapping).
  Do **not** call `configure_flow_control()` on a read path: on this adapter it
  switches the STN to an indexed frame format that breaks multi-frame parsing,
  so reads that worked then return "no response". Leave ISO-TP flow control in
  the adapter's automatic mode on reads.
- **`09 02` (mode-09 VIN) may be unserved.** Read the VIN via UDS `22 F190`
  instead; the `vin` command falls back automatically.
- **Probe more than one service in discovery** (`1003` and `22F190`): many
  modules reject session control but answer reads.

## Persistence

- `store.py` writes a **SQLite DB** (`pacifica.db`) and an append-only **JSONL**
  log (`events.jsonl`) under `$PACIFICA_OBD_HOME` or
  `$XDG_DATA_HOME/pacifica-obd` or `~/.local/share/pacifica-obd`.
- Overrides: `--db PATH`, `PACIFICA_OBD_DB`, `PACIFICA_OBD_LOG`. Disable with
  `--no-log` or `PACIFICA_OBD_NO_LOG=1`.
- `Store` must **degrade to a no-op** on any SQLite/OS error — never crash a
  command because logging failed.
- Every invocation that can touch the adapter is recorded in `sessions` +
  `events`; domain reads land in `modules`, `dtcs`, `readings`, and the VIN in
  `vehicles`. A repair (`repairs`, `repair_steps`) only links sessions. The pure history commands (`history`, `show`, `vehicles`) open the
  database read-only and record nothing — inspecting history must not write.
- The data directory is `0700` and its files (`pacifica.db`, `events.jsonl`,
  reports, the AI key/salt files) are `0600` (`private_files.py`); tighten an
  existing looser file best-effort, never fail the command for it.

## Testing without a vehicle

The adapter answers AT commands with no car, but bus requests return
`CAN ERROR` / `NO DATA`. Test protocol/parsing logic with **synthetic frames**
(e.g. build spaced ELM response lines and feed `_parse_uds_frame`), and use an
isolated `PACIFICA_OBD_HOME` (e.g. a temp dir) so you don't pollute real data.

```sh
export PACIFICA_OBD_HOME=$(mktemp -d)
uv run pacifica-obd modules --start 7E0 --end 7E1 --timeout-ms 40 --json
```

## Adversarial review workflow

Changes to protocol/parsing/storage are reviewed adversarially before commit:

```sh
codex exec -m gpt-6.1-sol -s read-only -C "$PWD" \
  "Adversarially review <files/functions>. Assume bugs exist. For each finding:
   severity, file:line, failing input, fix. End with the highest-risk defect."
```

Fix real findings, re-run, and note the outcome in the commit message.

## Parallel agents

When a subagent owns a file (e.g. `tui.py`), do not edit that file; work in your
own files and let the parent integrate and commit. Do not run `git` in a
subagent.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/) for commit
messages **and pull request titles**: `<type>(<scope>): <description>`. Pull
requests are squash-merged, so the PR title becomes the commit subject on `main`.

- Types: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`,
  `revert`.
- Scope is optional: the area changed, such as `cli`, `tui`, `web`, `ai`, `uds`,
  `store` or `docs`.
- Description: imperative, lower case, no full stop.
- Breaking change (a CLI flag, exit code, JSON key or stored data): add `!` before
  the colon and a `BREAKING CHANGE:` footer saying what to do about it.

Keep commits small and focused, with a body explaining *why* (and any adversarial
findings addressed). Examples:

- `feat(cli): add --unlock to write-did`
- `fix(web): wait for short reads before starting a stream`
- `feat(cli)!: exit 3 when a read was refused`

## Safety

- Never clear DTCs or write data without an explicit user request and a
  confirmation path. Front ends send `2E`/`31` only through `guarded.py`, and mode 04
  only through `obd_generic.clear_reviewed`; they add how they ask, never fewer checks.
  The one exception is `raw --force`, the expert escape hatch.
- Treat the SGW and any module write as high-risk; prefer read-only operations.
- Do not commit secrets, VINs, or captured vehicle data. Real captures live in
  the tool's local data dir (`~/.local/share/pacifica-obd/`, overridable with
  `PACIFICA_OBD_HOME`/`PACIFICA_OBD_DB`), and any assessment or dump belongs in
  a **separate private project outside this repo** (the operator chooses where).
  This repo must never contain a real VIN, DTC list, or scan of a specific car;
  `.gitignore` blocks `docs/vehicle-*.md` and `*.vehicle.json` as a backstop.
