<div class="hero" markdown>

# pacifica-obd

An **OBD-II and UDS diagnostics toolkit** for a 2021 Chrysler Pacifica, talking
to a **vLinker FS** USB adapter. Built on
[python-OBD](https://github.com/brendan-w/python-OBD), managed with
[uv](https://docs.astral.sh/uv/). A local web UI, a terminal UI and a scriptable
CLI all run on the same read-first logic.

Generic OBD-II reads are the tested core. The same adapter is then driven at the
raw ELM327/STN level for UDS work: module discovery, all-module DTC reads and
identification DIDs on either CAN bus — plus a deliberately guarded write path
you have to opt into explicitly.

```sh
uv sync
uv run pacifica-obd scan      # VIN + stored codes + supported PIDs

uv sync --extra web
uv run pacifica-obd web --demo --open   # try the web UI with no car attached
```

[Get started](getting-started.md){ .md-button .md-button--primary }
[Screenshots](screenshots.md){ .md-button }
[Command reference](usage.md){ .md-button }

<small>macOS · Python 3.12+ via uv · MIT · not affiliated with Stellantis</small>

</div>

## What this can and can't do here

| Task | Support | How |
|---|---|---|
| VIN, stored/pending/permanent codes, readiness monitors, live data, freeze frame | ✅ | Generic OBD-II: `scan`, `dtc`, `readiness`, `watch`, `freeze` |
| Codes from the other modules that answer on CAN-C / CAN-IHS | ✅ read-only | `dtc-all` — codes, state and status flags; descriptions where the bundled dataset has them |
| Part, software and hardware numbers per module | ✅ read-only | `module-info`, `read-did` (`F187`–`F191`) |
| Which modules should exist, and at which addresses | ✅ read-only | `module-map` (plus an optional read-only external ECU database) |
| Clear engine codes | ⚠️ | `dtc --clear` sends mode `04`. The Security Gateway may refuse it, and it erases freeze frames and readiness history |
| Unlock a module (`27`) and write a DID (`2E`) or run a routine (`31`) | ⚠️ experimental | Guarded behind `--confirm` (and `--unlock` for the key), not reversible by this tool, usually refused by the SGW, not verified on a vehicle |
| Coding, adaptations, module programming | ❌ | Beyond those primitives. Use Appcar DiagFCA / JScan / dealer wiTECH, with an SGW bypass |

## What it does

<div class="grid cards" markdown>

-   :material-engine-outline:{ .lg .middle } **Check-engine basics**

    ---

    VIN, stored (mode `03`) and pending (mode `07`) codes, permanent codes when
    the installed python-OBD exposes mode `0A`, readiness monitors, and the
    freeze frame behind a fault.

-   :material-gauge:{ .lg .middle } **Live dashboard**

    ---

    `watch` RPM, speed, coolant, load, throttle, intake temp, MAF and fuel level.
    Log every sample to CSV, or stream newline-delimited JSON into `jq`.

-   :material-car-wrench:{ .lg .middle } **Every module, not just the PCM**

    ---

    `dtc-all` discovers the modules that answer on one or both CAN buses, then
    asks each of them for its codes over UDS `19 02`.

-   :material-identifier:{ .lg .middle } **Who is on the bus**

    ---

    `modules` finds the responders, `module-info` reads their part and
    software/hardware numbers, and `module-map` shows which modules *should*
    exist and at which addresses.

-   :material-database-clock:{ .lg .middle } **History that stays local**

    ---

    Every run lands in a local SQLite database plus an append-only JSONL log, so
    this week's codes can be compared with last month's. Nothing is uploaded.

-   :material-console:{ .lg .middle } **Web UI, TUI or JSON**

    ---

    Browse in a local web UI (`web`) or the keyboard/mouse terminal UI (`tui`),
    or put `--json` on any read command for scripts, spreadsheets and CI.

</div>

!!! warning "Read-only by default — and park the van"

    Discovery and `dtc-all` put each module into an extended diagnostic session
    (`10 03`) while they read. Run them parked, with the ignition ON. Nothing
    writes unless you ask it to: the write services (`dtc --clear`, `write-did`,
    `routine`) are gated behind an explicit confirmation. `security` on its own
    only requests a seed and sends no key; `--unlock` sends one, computed by the
    built-in FCA selector or a provider you supply, and only after you confirm
    it — a wrong key can lock a module.

    On a 2021 Pacifica the **Security Gateway blocks writes** on the stock port,
    so expect a write to be refused without a 12+8 bypass cable. See the
    [Security Gateway deep dive](chrysler-sgw.md).

## Deep dives

<div class="grid cards" markdown>

-   **[Chrysler Security Gateway](chrysler-sgw.md)**

    ---

    What the SGW is, what it blocks on a 2021, when a 12+8 bypass cable is
    needed, and where Appcar / JScan / wiTECH fit.

-   **[Enhanced (manufacturer-aware) diagnostics](enhanced-diagnostics.md)**

    ---

    How manufacturer-aware tools actually work, what this adapter can already
    do, and the roadmap from generic OBD-II to UDS.

-   **[Vehicle support (RU family)](vehicle-support.md)**

    ---

    Other model years, the Voyager and Grand Caravan, and the PHEV: what is
    known to carry over and what still has to be mapped.

-   **[Technical reference](technical.md)**

    ---

    Architecture, ISO-TP/UDS notes, the `+8` versus `−0x280` addressing rule,
    bus presets, and the storage model.

</div>

## References & related work

- [python-OBD](https://github.com/brendan-w/python-OBD) — the library doing
  generic OBD-II PID work here. [pyobd](https://github.com/barracuda-fsh/pyobd)
  is a finished GUI front end built on the same library; this project is the
  engine plus a scriptable CLI.
- [comma.ai opendbc — Chrysler](https://github.com/commaai/opendbc/blob/master/opendbc/car/chrysler/values.py)
  — vehicle-observed ECU addresses, the `−0x280` response rule, and the
  non-standard FCA DID `F132`.
- [OBD Solutions STN11xx reference manual](https://www.scantool.net/scantool/downloads/234/stn1100-frpm-preliminary.pdf)
  — AT/ST command set and protocol presets.

MIT licensed — see the repository's `LICENSE`.
