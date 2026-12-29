# pacifica-obd

An OBD-II and UDS diagnostics toolkit for a **2021 Chrysler Pacifica** talking to
a **vLinker FS** (FTDI FT230X) USB adapter, built on
[python-OBD](https://github.com/brendan-w/python-OBD) and managed with
[uv](https://docs.astral.sh/uv/). It runs on your own computer and keeps what it
reads there.

Three front ends share one diagnostics layer:

| Front end | Start it | For |
|---|---|---|
| **Web UI** | `uv run pacifica-obd web` | Plain-words dashboard, live charts, history, reports, optional AI assistant |
| **Terminal UI** | `uv run pacifica-obd tui` | Pre-trip check and every read, by keyboard or mouse, no browser |
| **CLI** | `uv run pacifica-obd <command>` | Scripts, JSON output, logging |

## Setup

```sh
git clone https://github.com/yorch/pacifica-obd.git
cd pacifica-obd
uv sync                 # CLI and terminal UI
uv sync --extra web     # also the web UI
```

## Web UI

[![Dashboard of the web UI in demo mode, with the result of a pre-trip check](docs/images/dashboard.webp)](docs/screenshots.md)

*The Dashboard in demo mode: a made-up car, no adapter attached.
**[See all screenshots](docs/screenshots.md)**, including phone and terminal UI.*

Try it with no car and no adapter:

```sh
uv sync --extra web
uv run pacifica-obd web --demo --open
```

Demo mode shows a made-up car and writes to a temporary folder of its own, so it
never touches your history. With the adapter plugged in, leave out `--demo`. The
server listens on `http://127.0.0.1:8765` and is **read-only** unless started
with `--allow-writes`. See [`docs/usage.md`](docs/usage.md#web).

## CLI

```sh
uv run pacifica-obd ports          # list serial ports (finds the vLinker FS)
uv run pacifica-obd info           # adapter + vehicle + protocol info
uv run pacifica-obd vin            # read the VIN
uv run pacifica-obd scan           # one-shot: VIN + codes + PID count
uv run pacifica-obd dtc            # stored, pending and permanent codes
uv run pacifica-obd dtc --clear    # read, then clear (asks to confirm)
uv run pacifica-obd readiness      # readiness / I-M monitors
uv run pacifica-obd freeze         # freeze-frame snapshot behind a code
uv run pacifica-obd live           # current value of every supported PID
uv run pacifica-obd watch --pids RPM,SPEED,COOLANT_TEMP
uv run pacifica-obd watch --csv drive.csv

uv run pacifica-obd modules                       # UDS modules on CAN-C
uv run pacifica-obd modules --bus can-ihs --identify --json
uv run pacifica-obd dtc-all --bus both            # codes from every module
uv run pacifica-obd read-did --module 7E0 F190 F187
uv run pacifica-obd did-sweep --module 7E7 --start F100 --end F1FF
uv run pacifica-obd module-info --bus both        # identification block per module
uv run pacifica-obd monitor --module 7E0 --did F190   # poll DIDs and store them
uv run pacifica-obd capture --bus both            # full snapshot, stored locally
uv run pacifica-obd dump --out ~/car-dumps        # json + xml + html report
uv run pacifica-obd history                       # stored vehicles and sessions
uv run pacifica-obd show --vin <VIN>              # everything stored for a VIN
uv run pacifica-obd module-map                    # known addresses, no car needed

uv run pacifica-obd raw ATI ATRV                  # raw adapter commands (guarded)
uv run pacifica-obd raw 22F190 --header 7E0 --protocol 6 --json
```

`security`, `write-did`, `routine` and `seedkey-brute` also exist; read
[Writes and unlocking](#writes-and-unlocking) first. Keep `dump` output outside
this repository: it holds your VIN and codes.

Global flags (`--port`, `--baud`, `--timeout`, `--check-voltage`, `--json`,
`--db`, `--no-log`) work before or after the subcommand. In `--json` mode data
goes to stdout and status messages to stderr. Exit codes are listed by
`pacifica-obd --help` and in [`docs/usage.md`](docs/usage.md#exit-codes).

Turn the ignition **ON** before reading: the adapter powers up from USB, the
vehicle bus does not.

## What it can and can't do on a 2021 Pacifica

**Works:** generic OBD-II (VIN, readiness, stored, pending and permanent codes,
live data, freeze frame, clearing engine codes), and UDS reads from the modules
that answer on CAN-C and CAN-IHS (module discovery, trouble codes,
identification and other data identifiers).

A read that failed is reported as not read, never as "no codes". Codes a module
has never tested, or only remembers from the past, are listed separately and not
counted.

**Limits:**

- The DID and routine maps of many modules are unknown, and code descriptions
  cover only part of what a module may report.
- No coding, adaptations or programming. For those look at a manufacturer-aware
  tool such as Appcar DiagFCA or JScan (not FORScan, which is Ford/Mazda only).
- The Security Gateway (SGW) on 2018+ cars blocks most writes without a bypass
  cable. See [`docs/chrysler-sgw.md`](docs/chrysler-sgw.md).
- A clean code read is not an inspection. It says nothing about tyres, worn
  brakes, fluids or anything no module monitors.

### Writes and unlocking

Everything is read-only by default. Clearing codes, `write-did`, `routine` and
sending a security key each need an explicit confirmation, and the command line,
terminal UI and web app make the same checks first: a write shows and saves the
current value and is refused if it cannot be read; codes are cleared only with the
engine off and after they were saved. `write-did` and
`routine` accept `--unlock`, which unlocks the module and writes in the same
diagnostic session. This is **experimental and has not been verified on a
vehicle**. A wrong key or value can lock or damage a module, and this tool cannot
undo a write.

### One page for a mechanic

**Reports** and each repair in the web UI can make a one-page summary to print: the VIN,
the codes with the most urgent first, the freeze frame, the self-tests, what a repair
changed, and what could not be read. You can add what you notice and the odometer reading.
It is about the scan it was made from, and it contains the VIN.

### Before and after a repair

The web UI's **Repairs** screen scans the car before you start, keeps the repair open
while you work, scans the same modules again afterwards and shows what changed. A code
that is gone is reported as gone, not as fixed: it may have been cleared, or its test may
not have run again yet.

With `--allow-writes`, a repair can also clear the **engine's** codes (as `dtc --clear`
does). It is offered only after a finished first scan of the same car, with the engine
off, and after you review the codes and type `CLEAR`. The codes, freeze frame and
self-tests are saved with the repair first. Brake, airbag and body modules keep their
codes. This has not been verified on a vehicle.

## Local storage and privacy

Runs are logged to a SQLite database (`pacifica.db`) and a JSONL log
(`events.jsonl`) in `$PACIFICA_OBD_HOME`, else `$XDG_DATA_HOME/pacifica-obd`,
else `~/.local/share/pacifica-obd`. The folder is private to your user (`0700`,
files `0600`). Override with `--db`, `PACIFICA_OBD_DB` or `PACIFICA_OBD_LOG`;
disable with `--no-log` or `PACIFICA_OBD_NO_LOG=1`. Nothing is uploaded unless
you configure the AI assistant with a remote provider and allow it to send
vehicle data.

> Versions before this one could record a web access token (`--token`) in
> `pacifica.db` and `events.jsonl`. Stored rows are not rewritten. If you used
> `--token`, delete those files or the rows that hold it, and do not reuse the
> token.

## Development

```sh
uv sync --extra web
uv run ruff check
uv run python tests/run_all.py          # every tests/test_*.py, in parallel
node tests/browser/smoke.js             # web UI in a real browser (needs playwright)
node tests/browser/guards.js            # expert screens: nothing stale is ever sent
node tools/screenshots/take.js          # take the pictures in docs/images/ again
```

## Layout

```
src/pacifica_obd/
  cli.py  tui.py  web/       front ends (web/ai/ is the assistant)
  capture.py  obd_generic.py  obd_link.py  uds.py  verdict.py
                             shared reads, decoding and the pre-trip verdict
  adapter.py  elm.py         serial port and ELM327/STN transport
  diag_session.py  security.py  seedkey.py  fca_keys.py
                             sessions, unlock and key algorithms
  raw_guard.py  obd_guard.py  what may be sent
  profiles.py  pacifica_data.py  database.py  models.py  data/
  store.py  report.py  private_files.py  didsweep.py
docs/                        documentation, published by tools/build_site.py
tests/                       standalone test scripts, run_all.py, browser/
tools/                       site builder, screenshots and code generators
```

See [`AGENTS.md`](AGENTS.md) for conventions and hardware facts, and
[`docs/technical.md`](docs/technical.md) for how the layers fit together.

## References & related work

- [`grantUser/fca-ecu-diagnostics`](https://github.com/grantUser/fca-ecu-diagnostics)
  — FCA/Stellantis ECU/CAN map, Mode‑22 PIDs, DTC text (currently unavailable).
- [`grantUser/seedkey-fca-stellantis`](https://github.com/grantUser/seedkey-fca-stellantis)
  — FCA/Stellantis Security Access (0x27) seed→key generators (currently unavailable).
- [`ludwig-v/psa-seedkey-algorithm`](https://github.com/ludwig-v/psa-seedkey-algorithm)
  (GPL‑3.0) — PSA/Stellantis seed/key *technique*. Different platform (PSA, not
  FCA); referenced for method only, no code copied.
- [pyobd](https://github.com/barracuda-fsh/pyobd) — a desktop GUI built on the
  same python-OBD library.
- [OBD Solutions STN11xx reference manual](https://www.scantool.net/scantool/downloads/234/stn1100-frpm-preliminary.pdf)
  — AT/ST command set and protocol presets.

## License and provenance

MIT, see [LICENSE](LICENSE). The seed→key algorithms in
`src/pacifica_obd/fca_keys.py` are a mechanical translation from the operator's
licensed copy of a third-party FCA diagnostic application, as described in
[`docs/fca-keys.md`](docs/fca-keys.md). Not affiliated with Stellantis.
