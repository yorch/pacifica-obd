# Command reference

```text
uv run pacifica-obd [GLOBAL FLAGS] <command> [COMMAND FLAGS]
```

Every command accepts the global flags below, before **or** after the subcommand.
Commands that never open the adapter (`ports`, `history`, `show`, `vehicles`)
ignore the adapter flags. On `web`, the serial device is `--serial-port` because
`--port` is the TCP port.

## Global flags

| Flag | Default | Meaning |
|---|---|---|
| `--port PATH` | auto-detect | Serial device, e.g. `--port /dev/cu.usbserial-1420`. Auto-detect prefers `usbserial` / `vlinker` / `ftdi` names. |
| `--baud N` | `115200` | Host UART baud rate (the vLinker FS runs at 115.2 kbaud). |
| `--timeout F` | `1.0` | Per-query timeout in seconds. |
| `--check-voltage` | off | Verify battery voltage during python-OBD init. Leave **off** when bench-testing. |
| `--json` | off | Machine-readable output. |
| `--db PATH` | data dir | SQLite database to write/read (`PACIFICA_OBD_DB`). |
| `--no-log` | off | Do not persist this run (`PACIFICA_OBD_NO_LOG=1`). |

### Machine-readable output

`--json` keeps **stdout** clean: data goes to stdout, status messages go to
**stderr**.

```sh
uv run pacifica-obd --json dtc        # same as: dtc --json
uv run pacifica-obd scan --json | jq .vin
uv run pacifica-obd dtc-all --bus both --json | jq '.modules[] | select(.dtcs | length > 0)'
```

Streaming commands emit **newline-delimited JSON** (one object per sample), so
they pipe cleanly into `jq`, `tee`, or a file:

```sh
uv run pacifica-obd watch --pids RPM,SPEED --json | tee drive.jsonl
uv run pacifica-obd monitor --module 7E0 --did F190 --json | jq -c .values
```

`--csv PATH` (on `watch`) writes a header row plus one row per sample, into a new
file.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Done. An empty result (no trouble codes) is also a success. |
| `1` | Nothing there: no module answered, no local database, no records for that VIN. |
| `2` | Could not run: bad arguments, no adapter, the car is not answering, or a confirmation is missing. |
| `3` | Ran, but not (fully) successful: a read was refused or got no answer, a write or unlock was not accepted, or the scan stopped part-way. A scan of many modules still exits `0` when only some refused: it lists them (`incomplete` in `--json`). |
| `130` | Stopped with Ctrl-C (`watch` and `monitor` end this way normally and exit `0`). |

`pacifica-obd <command> --help` prints the same table.

### "Not read" is not "none"

Every read carries a status. A read that failed (no answer, refused, not
supported, not asked) is shown as such and has no count; it is never reported as
zero codes. Codes a module never tested, and codes it only remembers from the
past, are kept apart from current ones and not counted. `dtc-all --all` also
lists the never-tested ones.

### Partial captures

`dump` collects the generic OBD‑II pass and the UDS pass separately and keeps
results as it goes. If the adapter drops mid‑scan (USB dropout, another app
grabbing the port), the command keeps what was read, marks the dump `aborted`
(a **Partial capture** banner in the HTML), writes the files and exits `3`.
Ctrl-C part-way through a scan likewise keeps the partial result.

## Command map

| Command | Bus | What it does |
|---|---|---|
| [`ports`](#ports) | — | List candidate serial ports. |
| [`info`](#info) | OBD-II | Adapter identity, status, protocol, voltage, VIN. |
| [`vin`](#vin) | OBD-II | Read the VIN (mode `09 02`). |
| [`scan`](#scan) | OBD-II | One-shot: VIN + stored DTCs + supported PID count. |
| [`dtc`](#dtc) | OBD-II | Stored / pending / permanent codes, optionally clear. |
| [`live`](#live) | OBD-II | Current value of every supported PID. |
| [`watch`](#watch) | OBD-II | Live PID dashboard, CSV or JSONL logging. |
| [`readiness`](#readiness) | OBD-II | Readiness / I-M monitors (pre-emissions-test). |
| [`freeze`](#freeze) | OBD-II | Freeze-frame snapshot behind a DTC (mode `02`). |
| [`modules`](#modules) | UDS | Discover responding modules on a bus. |
| [`module-map`](#module-map) | — | Known module addresses (built-in, plus an optional external ECU database if one is given). |
| [`dtc-all`](#dtc-all) | UDS | Read DTCs (`19 02`) from every responding module. |
| [`read-did`](#read-did) | UDS | Read DIDs (`22`) from one module. |
| [`did-sweep`](#did-sweep) | UDS | Sweep a DID range on one module and classify the replies (reads only). |
| [`module-info`](#module-info) | UDS | Identification block (`F186`–`F191`) per module. |
| [`capture`](#capture) | UDS | Full snapshot (modules + DTCs + DIDs), stored locally. |
| [`monitor`](#monitor) | UDS | Poll UDS DIDs on modules and store every sample. |
| [`dump`](#dump) | both | Everything readable, written to json / xml / html. |
| [`security`](#security) | UDS | ⚠️ Request a `0x27` security seed from a module. |
| [`write-did`](#write-did) | UDS | ⚠️ Write a DID (`2E`). Guarded, experimental. |
| [`routine`](#routine) | UDS | ⚠️ Run a routine (`31`). Guarded, experimental. |
| [`seedkey-brute`](#seedkey-brute) | — | Recover a short per-ECU secret from seed/key pairs (offline). |
| [`raw`](#raw) | raw | Send arbitrary AT/ST/OBD/UDS commands to the adapter. |
| [`history`](#history) | — | Stored vehicles and recent sessions. |
| [`show`](#show) | — | Everything stored for one VIN. |
| [`vehicles`](#vehicles) | — | Vehicles with stored records. |
| [`tui`](#tui) | both | Interactive Textual UI over the same helpers. |
| [`web`](#web) | both | Local web UI (read-only by default; optional `[web]` extra). |

## ports

List serial ports python-OBD can see, newest first.

```sh
uv run pacifica-obd ports
uv run pacifica-obd ports --json
```

## info

Open the adapter and report port, connection status, protocol name, adapter
version (`ATI`), battery voltage (`ATRV`) and the VIN.

```sh
uv run pacifica-obd info
uv run pacifica-obd info --json
```

With the ignition off you will see a live adapter and an empty protocol — that is
the normal "adapter up, car asleep" state, not an error.

## vin

Read the VIN through generic OBD-II (mode `09`, PID `02`). The VIN is also how
the tool knows which vehicle a stored capture belongs to.

```sh
uv run pacifica-obd vin
uv run pacifica-obd vin --json
```

If the PCM refuses `09 02`, try the UDS route:
`read-did --module 7E0 F190 --json`.

## scan

One shot: connection status, protocol, VIN, stored codes, and how many PIDs the
vehicle reports as supported. This is the quickest "is it working?" check, and it
stores the VIN when persistence is enabled. If the car does not answer it exits
`2`; it does not report zero codes.

```sh
uv run pacifica-obd scan
uv run pacifica-obd scan --json
```

## dtc

Read stored (mode `03`), pending (mode `07`) and permanent (mode `0A`) trouble
codes from the engine/transmission computer. In `--json`, `read` gives the status
of each list; a list that could not be read is `null`.

```sh
uv run pacifica-obd dtc
uv run pacifica-obd dtc --json
```

Clearing is a **write** and needs an explicit decision:

```sh
uv run pacifica-obd dtc --clear              # asks you to type 'yes'
uv run pacifica-obd dtc --clear --force      # no prompt
uv run pacifica-obd dtc --clear --json --force   # JSON mode has no prompt
```

| Flag | Meaning |
|---|---|
| `--clear` | Clear codes after reading. Erases freeze-frame data and resets readiness monitors. |
| `--force` | Skip the confirmation prompt (required for `--clear` together with `--json`). It never skips the checks below. |

These checks run every time, as in the web app. Nothing is cleared, and
`clear.status` in `--json` says why, when:

| `clear.status` | Exit | Meaning |
|---|---|---|
| `not_standing` | `3` | The engine runs, the car moves, or neither could be read. Switch the engine off and leave the ignition on. |
| `codes_unread` | `3` | The stored or pending codes could not be read, so nobody would know what was erased. |
| `not_saved` | `3` | The log database did not take the codes. Use `--no-log` to clear without a record. |
| `codes_changed` | `3` | The codes changed between the review and the send. |
| `nothing_to_clear` | `0` | There are no stored or pending codes. Permanent codes go away by themselves. |

The codes, freeze frame and readiness are saved in the log before the clear (and are
in `clear.before` with `--json`). `clear.outcome` is `ok`, `refused` or `unknown`;
after `unknown`, read the codes before you try again. The clear is sent once, and the codes are read back
to check what happened.

!!! warning "The SGW usually blocks this on a 2021"

    Clearing is a write, and the Security Gateway gates writes on 2018+ vehicles
    without a 12+8 bypass cable. See
    [Chrysler Security Gateway](chrysler-sgw.md#read-vs-write).

## live

Query every PID the vehicle reports as supported and print the current value —
one sweep, no polling. Useful to see what this van actually exposes.

```sh
uv run pacifica-obd live
uv run pacifica-obd live --json | jq '.pids[] | select(.value != null)'
```

## watch

A live dashboard, refreshed twice a second, until you press ++ctrl+c++.

```sh
uv run pacifica-obd watch                                    # default PID set
uv run pacifica-obd watch --pids RPM,SPEED,COOLANT_TEMP
uv run pacifica-obd watch --interval 0.25
uv run pacifica-obd watch --csv drive.csv                    # log every sample
uv run pacifica-obd watch --pids RPM,SPEED --json | tee drive.jsonl
```

| Flag | Default | Meaning |
|---|---|---|
| `--pids A,B,C` | see below | Comma-separated python-OBD PID names. |
| `--interval F` | `0.5` | Seconds between polls. |
| `--csv PATH` | — | Write every sample to a new CSV file. The file is **created fresh** (truncated if it exists), so use a new name per capture. |

The default set is `RPM`, `SPEED`, `COOLANT_TEMP`, `ENGINE_LOAD`,
`THROTTLE_POS`, `INTAKE_TEMP`, `MAF`, `FUEL_LEVEL`, `ELM_VOLTAGE`. In JSON mode
each line looks like:

```json
{"timestamp": "2026-10-17T18:04:11.512Z",
 "values": {"RPM": {"value": 812.5, "unit": "revolutions_per_minute"}, "SPEED": 0}}
```

## readiness

Readiness / I-M monitors (mode `01`, PID `01`) — the "will it pass an emissions
test?" view. Reports ignition type, MIL state, stored DTC count, and each
monitor as complete or incomplete.

```sh
uv run pacifica-obd readiness
uv run pacifica-obd readiness --json
```

## freeze

The freeze-frame snapshot (mode `02`, frame 0) captured when an emissions fault
set: engine load, coolant, RPM, speed, timing, fuel trims, MAF, intake temp and
friends. A snapshot only exists **because** a fault was stored — "no
freeze-frame data stored" is the normal answer on a clean van.

```sh
uv run pacifica-obd freeze
uv run pacifica-obd freeze --json
```

## modules

Probe an address range on a CAN bus and report every module that answers UDS
session control. Because a responding module may answer from an unexpected ID,
discovery records the **actual** request/response pair rather than assuming one.

```sh
uv run pacifica-obd modules                                  # CAN-C, 700–7FF
uv run pacifica-obd modules --bus can-ihs
uv run pacifica-obd modules --start 7E0 --end 7E1 --timeout-ms 40 --json
uv run pacifica-obd modules --bus can-c --identify            # + VIN and part number
```

| Flag | Default | Meaning |
|---|---|---|
| `--bus can-c\|can-ihs` | `can-c` | `can-c` = HS 500 kbit/s (pins 6/14); `can-ihs` = MS 125 kbit/s (pins 3/11). |
| `--start ID` / `--end ID` | `700` / `7FF` | Inclusive 11-bit request-ID range (hex). |
| `--session HEX` | `1003` | First probe request. Read requests only; anything else is refused, because every ID in the range receives it. |
| `--identify` | off | After a hit, also read `22 F190` (VIN) and `22 F187` (part number). |
| `--timeout-ms N` | `100` | Per-request adapter timeout (`STPTO`). |
| `--vin VIN` | — | Attach the stored result to this VIN. Stops if the car reports another. |
| `--allow-vin-mismatch` | off | Keep your `--vin` even if the car reports a different one. |

## module-map

Show the module addresses this tool already knows, for both buses, without
touching the vehicle — useful before a scan to know what to expect.

```sh
uv run pacifica-obd module-map
uv run pacifica-obd module-map --json
uv run pacifica-obd module-map --ecu-db ~/ecu-db.sqlite
```

| Flag | Meaning |
|---|---|
| `--ecu-db PATH` | Optional path to an external ECU SQLite database (`PACIFICA_OBD_ECU_DB`). It is opened **read-only** and only used to print the full FCA PowerNet ECU map. |

Without the database, the built-in profile addresses are listed and a note says
so. The database is opt-in: the tool ships no default and never requires one.

## dtc-all

Discover modules, then read `19 02` from each one — the all-module code read
that generic OBD-II cannot do. Every target is reported, including the ones that
refused or did not answer, so a gap is visible rather than implied.

```sh
uv run pacifica-obd dtc-all
uv run pacifica-obd dtc-all --bus both --json
uv run pacifica-obd dtc-all --module 7E0 --timeout-ms 40
uv run pacifica-obd dtc-all --bus both --json | jq '.total_dtcs'
```

| Flag | Default | Meaning |
|---|---|---|
| `--bus can-c\|can-ihs\|both` | `can-c` | One bus, or both in sequence. |
| `--start ID` / `--end ID` | `700` / `7FF` | Address range scanned when `--module` is omitted. |
| `--module ID` | — | Query one request ID instead of scanning (e.g. `7E0`). |
| `--timeout-ms N` | `100` | Per-request adapter timeout. |
| `--all` | off | Also list codes the modules never tested. |
| `--vin VIN`, `--allow-vin-mismatch` | — | As for `modules`. |

Per-module `status` is `ok`, `negative` (refused), `no_response` or `not_read`
(the adapter would not address it). `dtcs` means nothing unless the status is
`ok`. Each code has a `state`: `active`, `pending`, `stored`, `history` or
`not_tested`; only the first three are counted in `total_dtcs`, which is `null`
when no module could be read. `incomplete: true` means at least one module was not
read cleanly.

## read-did

Read one or more Data Identifiers (`22`) from a single module. The CLI enters an
extended session first and correlates replies against the responding ECU, so a
stray frame from another module cannot be mistaken for an answer.

```sh
uv run pacifica-obd read-did --module 7E0 F190                     # VIN
uv run pacifica-obd read-did --module 7E0 F187 F188 F191           # part / SW / HW
uv run pacifica-obd read-did --module 747 F190 --bus can-c --json
uv run pacifica-obd read-did --module 744 F186 F187 F188 F189 F18A F18C F190 F191
```

| Flag | Default | Meaning |
|---|---|---|
| `--module ID` | **required** | Request ID of the target module (e.g. `7E0`). |
| DIDs (`F190`, …) | **required** | One or more 4-hex Data Identifiers. |
| `--bus can-c\|can-ihs` | `can-c` | Bus to address the module on. |
| `--timeout-ms N` | `100` | Per-request adapter timeout. |
| `--vin VIN` | — | Attach stored readings to this VIN. |

Common DIDs: `F186` active diagnostic session, `F187` spare part number, `F188`
ECU software number, `F189` software version, `F18A` system supplier identifier,
`F18C` ECU serial number, `F190` VIN, `F191` ECU hardware number, `F194`
supplier ECU software number, `F132` FCA identification (non-standard, observed
on these ECUs).

## did-sweep

Sweep a *range* of Data Identifiers on one module and guess what each reply is
(read-only: `10 03` then `22 <DID>`, nothing else). The plan is bounded — 512
reads by default, 4096 maximum — and each payload is classified by
`pacifica_obd.didsweep` against conservative shapes (`cell_voltages`,
`pack_voltage`, `soc`, `temperature`, `identification`); a payload that fits more
than one is reported `ambiguous` rather than guessed. `--save-preset` writes a
battery preset JSON from the best candidates (still unverified — confirm a DID
in the Raw console with `22 <DID>` before trusting a read).

```sh
uv run pacifica-obd did-sweep --module 7E7 --start F200 --end F2FF
uv run pacifica-obd did-sweep --module 7E7 --start F100 --end F1FF --json
uv run pacifica-obd did-sweep --module 7E7 --start F200 --end F2FF --save-preset ~/pack.json
uv run pacifica-obd did-sweep --module 7E7 --start F200 --end F2FF --step 4 --max-reads 256
```

| Flag | Default | Meaning |
|---|---|---|
| `--module ID` | **required** | Request ID of the module to sweep (e.g. `7E7`). |
| `--bus can-c\|can-ihs` | `can-c` | Bus to address the module on. |
| `--start DID` / `--end DID` | `F100` / `F1FF` | Inclusive DID range (4-hex). |
| `--step N` | `1` | Stride between DIDs. |
| `--max-reads N` | `512` | Cap on the number of reads (absolute maximum 4096). |
| `--timeout-ms N` | `100` | Per-request adapter timeout. |
| `--save-preset PATH` | — | Write a battery preset JSON from the best candidates. |

## module-info

The identification block (`F186`–`F191`) for one module, or for every module that
answers a scan.

```sh
uv run pacifica-obd module-info --module 7E0
uv run pacifica-obd module-info --bus both
uv run pacifica-obd module-info --bus both --json
```

Without `--module`, the address range is scanned first (`--start`, `--end`,
`--timeout-ms` as above) and each responder is read in turn.

## capture

The full read-only sweep: discover modules, read each one's DTCs and
identification block, and persist everything under one session and VIN.

```sh
uv run pacifica-obd capture --bus both
uv run pacifica-obd capture --bus both --json | jq '{vin, modules: (.modules|length), dtcs: (.dtcs|length)}'
```

The JSON snapshot has `vin`, `buses`, `modules`, `dtcs` and `readings`. Without
`--json` it prints a summary and the database path it wrote to. A `--vin` that
contradicts the car stops the capture (see `modules`).

## dump

Everything the tool can read, written as files: the generic OBD‑II pass and the
UDS module pass.

```sh
uv run pacifica-obd dump --out ~/car-dumps
uv run pacifica-obd dump --formats html --bus can-c --no-generic
```

| Flag | Default | Meaning |
|---|---|---|
| `--out DIR` | data dir `dumps/<timestamp>` | Output folder. Files are written `0600`. |
| `--formats LIST` | `json,xml,html` | Which files to write. |
| `--no-generic` / `--no-uds` | off | Skip one of the two passes. |
| `--bus`, `--start`, `--end`, `--timeout-ms` | `both`, `700`, `7FF`, `100` | As above. |
| `--vin VIN`, `--allow-vin-mismatch` | — | As for `modules`. |

A dump contains your VIN and codes. Keep it out of any shared repository.

## monitor

Poll UDS DIDs on one module or across a scan, on an interval, storing every
sample. Like `watch`, but for manufacturer-specific data rather than OBD-II PIDs.

```sh
uv run pacifica-obd monitor --module 7E0 --did F190
uv run pacifica-obd monitor --module 7E0 --did F187 --did F188 --interval 30
uv run pacifica-obd monitor --module 747 --did F190 --json | jq -c .values
```

| Flag | Default | Meaning |
|---|---|---|
| `--did HEX` | **required** | One or more DIDs to poll; repeat the flag to group them. |
| `--module ID` | — | One request ID; omit to scan `--start`–`--end` instead. |
| `--interval F` | `1.0` | Seconds between polls. |
| `--bus`, `--start`, `--end`, `--timeout-ms`, `--vin` | as above | Bus, range, timeout, VIN attribution. |

Each sample is stored in the `samples` table; short (≤ 4 hex digit) values are
also stored as a number, so `monitor` doubles as a poor-man's data logger.

## Guarded write path

!!! danger "These commands send write or security services"

    `security`, `write-did` and `routine` exist as **experimental escape hatches**,
    not as features. `write-did` and `routine` ask you to type the module ID (or
    need `--confirm`), print a write warning, and are **not reversible by this tool**. On a 2021
    Pacifica the **SGW will usually refuse them** unless a 12+8 bypass cable is
    fitted — and with a bypass fitted, a mistake is *more* likely to be accepted
    by the vehicle. Change one thing at a time.

The command line, the terminal UI and the web app make the same checks before they
send a write or a routine:

1. The module must answer in an extended session.
2. A write first reads the current value, shows it with the exact bytes, and saves it
   in the log. If the log is on but cannot save it, nothing is sent (use `--no-log` to
   go on without a record). If the value cannot be read, the write is **refused**: there would be no
   way back. With `--unlock` it is read after the unlock.
3. You confirm by typing the module ID, within two minutes, or within 60 seconds if the
   module was unlocked. If the unlock ends first, nothing is sent. On the command line,
   `--confirm` replaces this question, but no other check.
4. The value is read again right before the write. If it changed, nothing is sent
   (`confirm_stale`).
5. The request is sent once and never repeated.

### Unlock, then write

A module forgets an unlock when a new diagnostic session starts, and a session
left quiet ends after a few seconds. So the unlock and the write must happen in
one run: add `--unlock` to `write-did` or `routine`. The tool opens one session,
requests **one** seed, shows the key and the exact bytes, waits for you to type
`send`, keeps the session alive with TesterPresent (up to 60 s), sends the key
and then the write.

```sh
uv run pacifica-obd write-did --module 742 --device-id 11872 --did F1A0 --data 01 \
    --unlock --confirm
```

**This is experimental.** It follows the UDS standard and is tested against a
simulated module only; it has not been verified on a vehicle.

## security

Request a UDS `0x27` security seed from a module and, with `--unlock`, send the
key. For the modules this project covers, a built-in selector picks the FCA
algorithm with no external provider file (see [`fca-keys.md`](fca-keys.md)).
Without `--unlock` it is a dry run: it reads the seed and never sends a key.

```sh
uv run pacifica-obd security --module 742 --device-id 11872 --level 1 --explain  # offline
uv run pacifica-obd security --module 742 --device-id 11872 --level 1            # seed only
uv run pacifica-obd security --module 742 --device-id 11872 --level 1 --unlock   # asks first
uv run pacifica-obd security --module 742 --device-id 11872 --level 1 --unlock --confirm
```

With `--unlock` at a terminal, the command shows one seed, its key and the request,
and sends only after you type `send` within 60 s. With `--json`, or with no
terminal, there is nobody to ask and `--confirm` is required. Either way only one
seed is requested: some modules count each request as an attempt. An unlock ends
with the command, so to change something use `--unlock` on `write-did` or
`routine`.

| Flag | Default | Meaning |
|---|---|---|
| `--module ID` | **required** | Request ID of the target module. |
| `--level N` | `1` | Security level (odd = request seed). |
| `--provider FILE` | — | Your own `key_for(seed, **ctx)`; overrides the built-in selector. |
| `--ecu NAME` | from `--module` | ECU name for the built-in selector. |
| `--device-id N`, `--variant N`, `--supplier CODE` | — | Discriminators for the built-in selector. |
| `--explain` | off | Print the chosen algorithm and exit (no adapter). |
| `--unlock` | off | Also send the key, after showing it and asking. |
| `--confirm` | off | With `--unlock`: send without asking. |
| `--bus`, `--timeout-ms` | `can-c`, `100` | Bus and per-request timeout. |

The built-in selector picks exactly one algorithm or it **refuses**: a wrong key
can lock a module. The device id is **never filled in for you**. If several
algorithms match, the refusal lists them and names the option to pass, such as
`--device-id` (IPC: `11871` or `11872`). With `--unlock`, an unresolved module
stops with exit `2` before the adapter is opened.

`status` is one of `ok` (seed returned), `already_unlocked`, `no_key_provider`
(seed returned, no key sent), `unlocked`, `rejected`, `negative`, `pending`
(outcome unknown: do not retry blindly), `no_response`, `wrong_responder`,
`malformed`, `unexpected`, `not_sent`, `key_error` or `key_overflow`.

## write-did

Write one Data Identifier (UDS `2E`) on a module, after the
[checks above](#guarded-write-path). The previous value is `current` in `--json`.

```sh
uv run pacifica-obd write-did --module 7E0 --did F190 --data 01      # shows it, then asks
uv run pacifica-obd write-did --module 7E0 --did F190 --data 01 --confirm --json
```

| Flag | Default | Meaning |
|---|---|---|
| `--module ID` | **required** | Request ID of the target module. |
| `--did HEX` | **required** | 4-hex Data Identifier to write. |
| `--data HEX` | **required** | Even-length hex payload. |
| `--confirm` | off | Send without asking. Without it, `--json` or no terminal exits `2`. |
| `--unlock` | off | Unlock first, in the same session (experimental). |
| `--level`, `--provider`, `--ecu`, `--device-id`, `--variant`, `--supplier` | as `security` | Choose the key for `--unlock`. |
| `--bus`, `--timeout-ms` | `can-c`, `100` | Bus and per-request timeout. |

A write whose outcome is unknown (`pending`) is never resent. Read the value
back before doing anything else.

## routine

Run a UDS `31` routine — activations, calibrations, self-tests. Also guarded.

```sh
uv run pacifica-obd routine --module 7E0 --rid 0203 --sub 1 --confirm
uv run pacifica-obd routine --module 7E0 --rid 0203 --sub 3 --confirm --json
```

| Flag | Default | Meaning |
|---|---|---|
| `--module ID` | **required** | Request ID of the target module. |
| `--rid HEX` | **required** | Routine identifier (4 hex). |
| `--sub N` | `1` | `1` start, `2` stop, `3` request results. |
| `--data HEX` | — | Optional even-length hex payload. |
| `--confirm` | off | Send without asking. Without it, `--json` or no terminal exits `2`. |
| `--unlock` | off | As for `write-did`, with the same key options. |
| `--bus`, `--timeout-ms` | `can-c`, `100` | Bus and per-request timeout. |

## seedkey-brute

Offline helper: given `SEED:KEY` pairs you captured and a Python file with
`algorithm(seed, secret) -> key`, try every secret of 1 to 4 bytes.

```sh
uv run pacifica-obd seedkey-brute --pair 1A2B:3C4D --pair 5E6F:7081 --algorithm algo.py
```

`--pair` is repeatable and `--width` (default `2`) is the secret width in bytes.
The algorithm file is executed: only use one you wrote or have read.

## raw

Send arbitrary commands to the adapter, in order, printing each response. This is
the layer below python-OBD — the one the UDS commands are built on.

```sh
uv run pacifica-obd raw ATI STI
uv run pacifica-obd raw ATRV STPRS
uv run pacifica-obd raw 22F190 --header 7E0 --protocol 6 --json
uv run pacifica-obd raw 1003 --header 7E0 --protocol 6 --no-auto-format --force --json
uv run pacifica-obd raw "ATSH 7E0" 22F187 --allow-long --headers
```

Each positional argument is sent as its **own** command, so `ATSH 7E0` must be
quoted (or use `--header 7E0`).

| Flag | Meaning |
|---|---|
| `--header ID` | Address a module first (`ATSH`, plus its known reply address), e.g. `7E0`. |
| `--protocol N` | Try a protocol first (`ATTP`, **non-saving**, e.g. `6` = CAN 11-bit/500k) — unlike `ATSP`, which would persist to adapter EEPROM. |
| `--headers` | Show response headers (`ATH1`). |
| `--no-auto-format` | `ATCAF0` — raw CAN, no ISO-TP framing. **Needs `--force`.** |
| `--no-flow-control` | `ATCFC0`. **Needs `--force`.** |
| `--allow-long` | `ATAL` — allow messages longer than 7 bytes. |
| `--confirm` | Allow the guard's confirm tier (a service that is not a known read and not a known hazard). |
| `--force` | Allow the guard's deny tier (writes, clears, framing changes). Prints a loud warning. |

### The tier guard

`raw` classifies every command **before opening the port**, using the same
`pacifica_obd.raw_guard` rules as the web Raw console:

- **read** — OBD `01/02/03/07/09/0A`; UDS `10` (sessions `01`/`03`), `19`, `22`,
  `23`, `24`, `3E`; a short list of addressing and information AT/ST commands.
  Sent as-is.
- **confirm** — anything else that is not a known hazard (including UDS `2A`).
  Needs `--confirm`.
- **deny** — `27`, `2E`, `31`, `2F`, `3D`, `34`–`37`, `11`, `14`, `28`, `85`,
  including their suppress-reply forms and `10 02`/`10 82`; OBD `04`; manual
  flow control; resets and monitor modes; anything that writes the adapter's
  memory (`ATSP`, `ATPP`, `ATSD`, `STWBR`, `STSBR`, …); `ATCAF0`, `ATCEA`.
  Needs `--force`, and the reason is printed.

The web console and the terminal UI use the same tiers, but never send a
deny-tier command. `GET /api/raw/allowlist` returns the exact lists.

A refused command exits `2` **before** the adapter is opened, and the parser
rejects a smuggled second command (`;`, a newline, a backtick). The CLI is the
expert path, so `--force` really does send: a wrong write can lock a module and
this tool cannot undo a change.

*Residual risk, stated plainly:* the web console refuses `ATCAF0` and `ATCEA` and
re-asserts `ATCAF1` before every hex request, but it cannot undo *extended
addressing* that another application left enabled on the same adapter — a
different program can change how the first data byte is interpreted. Reconnect the
adapter (or reset it) after using another tool with it. This is a limitation of a
shared serial adapter, not something the HTTP layer can see.

!!! danger "`--force` is unfiltered"

    `--force` reaches the deny tier on purpose. Prefer read services
    (`19`, `22`) and remember that the SGW is there for a reason: on a stock port
    writes are refused, and with a bypass cable installed a mistake is *more*
    likely to be accepted by the vehicle, not less.

For a guarded alternative, the web UI's **Raw console** (`#/raw`) sends one
bounded command at a time and classifies it into read / confirm / deny tiers
before anything reaches the adapter (see [Web UI](web-ui.md)); the CLI `raw`
command above stays the expert escape hatch.

## history

Stored vehicles plus the most recent sessions (command, status, VIN).

```sh
uv run pacifica-obd history
uv run pacifica-obd history --limit 100 --json
```

## show

Everything stored for one VIN: DTC rows and DID readings, newest first. Exits `1`
if there is no database or nothing is stored for that VIN.

```sh
uv run pacifica-obd show --vin <VIN>
uv run pacifica-obd show --vin <VIN> --json
```

## vehicles

Vehicles we have records for, with model year and profile fields when known.

```sh
uv run pacifica-obd vehicles
uv run pacifica-obd vehicles --json
```

## tui

A terminal interface over the same shared layer: the pre-trip check, codes, live
data, readiness, freeze frame, VIN, module scans, DID reads, capture, local history,
the raw console and guarded writes. Press `?` or F1 for the keys.

```sh
uv run pacifica-obd tui
uv run pacifica-obd tui --port /dev/cu.usbserial-1420 --db ~/car.db
uv run pacifica-obd tui --no-log
```

**Pre-trip check.** Press `k`, or **Check the car**. It reads the engine codes, the
emissions self-tests and every module on both networks, whatever bus and range are
chosen on the left, and only reads. The findings come first and the verdict last, so it is
on screen when the check ends. The [verdicts](#web) are the same as in the web app. `s`
stops the check. A stopped check, or one that could not read everything, does not take
back a worse verdict from an earlier check of the same car, and says so.

Anything that changes the car or the adapter opens a dialog that starts on
Cancel and shows the exact request; you type the module ID (for a key or write) or
the exact raw command before it can be sent. Deny-tier raw commands are refused.
Operations run one at a time: a second request while one is running is refused.
On quit, the previous adapter protocol is restored.

## web

A local web UI. It is an **optional extra**; the CLI and terminal UI work without
it.

```sh
uv sync --extra web                     # installs fastapi + uvicorn + httpx
uv run pacifica-obd web                 # http://127.0.0.1:8765 (read-only)
uv run pacifica-obd web --demo --open   # made-up car, no adapter needed
uv run pacifica-obd web --token         # requires a bearer token; prints a #t=… URL
uv run pacifica-obd web --allow-writes  # enable the guarded write surface
uv run pacifica-obd-web                 # same server, standalone entry point
```

| Flag | Default | Meaning |
|---|---|---|
| `--host HOST` | `127.0.0.1` | Bind address. Another address needs `--allow-remote`. |
| `--port N` | `8765` | TCP port. |
| `--serial-port PATH` | auto-detect | Adapter device. |
| `--token [TOKEN]` | off | Require a bearer token. A bare flag generates one and prints a URL with it in the fragment, which browsers do not send to the server. |
| `--demo` | off | Made-up car and data, in a temporary folder removed on exit. Your history, reports and settings are neither read nor changed. |
| `--read-only` | **on** | The default: no write routes exist. |
| `--allow-writes` | off | Adds `0x27` unlock, `2E` write and `31` routine. Each needs a typed confirmation and is audited (unless `--no-log`). |
| `--allow-remote` | off | Permit a non-loopback bind (requires `--token`). |
| `--open` | off | Open a browser. |
| `--no-log`, `--db PATH` | — | As for the CLI. `--no-log` also stops AI usage and conversations being saved. |

With the extra missing, the command prints an install hint and exits `1`.

**Screens.** Dashboard, Live data, Modules & codes, Identifiers (DIDs), Security
0x27, Writes, Assistant, Hybrid battery, Capture, Database, Reports, Raw console,
Settings and Help. The everyday screens use plain words with the technical term
beside them.

**Live data.** A stream that is not recording stops about 15 s after the last
viewer leaves. A recording continues without a viewer, for at most four hours,
and can be stopped from the Live screen. Asking to record when nothing could be
saved (`--no-log`, or the database cannot be written) fails with
`recording_unavailable`; turn saving off to only watch.

**Units.** Speeds, distances and temperatures are shown in km/h, km and °C. Under
Settings → Units you can choose mph, miles and °F instead. The choice is kept in that
browser and covers live data (with its CSV export), freeze frames and the hybrid
battery. The database, reports, the assistant and the CLI stay metric.

**On a phone.** The computer stays plugged into the car and the phone shows the
screens. Both must be on the same Wi-Fi:

```sh
uv run pacifica-obd web --host 0.0.0.0 --allow-remote --token
```

Open the "from another device" address it prints, with its `#t=…` part, on the
phone. The connection is plain HTTP, so use a network you trust, and leave
`--allow-writes` off. The Hybrid battery screen is laid out for this: the button
stays at the bottom, the answer comes first, and choosing a bar shows that cell. If a
read fails, the earlier values stay, dimmed and with their time.

**Pre-trip verdict.** One of:

| Verdict | Meaning |
|---|---|
| Do not drive | An active fault in the airbag, brake or steering system, or an active engine misfire. |
| Attention | Any other trouble code, or the check-engine light. |
| Incomplete | Nothing bad found, but part of the check could not be read; the missing parts are listed. |
| Ready | Everything was read and it is clean. Comfort equipment that cannot report trouble codes is named as not checked. |

Some modules answer but have no trouble-code service, so no check can ever read them.
For the radio and screens, climate, seats and doors, that alone does not prevent
"Ready". For every other module, and for one this tool does not know, it does. So does
a module that did not answer or refused for another reason.

Missing data never lowers a fault that was found. The verdict is computed from
trouble codes by the tool, not by the AI. It does **not** cover tyres, brake wear,
fluids, lights or anything no module monitors.

**Raw console.** One command per send: read-tier commands go at once, confirm-tier
commands need `--allow-writes` and a typed acknowledgement of the exact bytes, and
deny-tier commands are never sent. A hex request goes to the module and bus
chosen on the screen; the preview names them and the confirmation is bound to
them.

**Writes.** Without `--allow-writes` the write routes are not registered and a
request to one returns `403`. With it, each action is previewed and then
confirmed by typing. The seed is held and the key is sent against it; no second
seed is requested unless the strict re-read setting (in Settings, off by default) is
on. The session is kept
alive for up to 60 s. Unlock-then-write is experimental and not verified on a
vehicle.

**Requests.** Every `/api` request that changes something needs the
`X-Pacifica-Request: 1` header and is refused with a foreign `Origin`. Every
`/api` request is refused if the browser says it comes from another site, and,
without `--allow-remote`, a request with a non-loopback `Host` is refused.
Interactive API docs (`/api/docs`) are disabled; the schema is at
`/api/openapi.json`.

The AI assistant is bring-your-own-key and has **no write capability**. See
[AI assistant setup](ai-setup.md). One owner talks to the adapter at a time: a
second bus operation while a stream is running is refused with `409 bus_busy`.

See [Web UI design record](web-ui.md) for the background.

## Storage and environment

| Variable | Effect |
|---|---|
| `PACIFICA_OBD_HOME` | Folder for `pacifica.db`, `events.jsonl`, dumps and AI settings. |
| `PACIFICA_OBD_DB` | Explicit SQLite path. |
| `PACIFICA_OBD_LOG` | Explicit JSONL log path. |
| `PACIFICA_OBD_NO_LOG=1` | Disable persistence entirely. |
| `PACIFICA_OBD_ECU_DB` | Optional external ECU database for `module-map`. |
| `PACIFICA_OBD_WEB_TOKEN` | Bearer token for the web UI (same as `--token`). |
| `PACIFICA_OBD_AI_*` | AI provider, model, endpoint and keys; see [AI setup](ai-setup.md#environment-variables). |

`--db PATH` and `--no-log` override the corresponding variables for one run. The
data folder is private to your user (`0700`) and the database, log, reports and
salt files are `0600`; a report written to your own `--out` is `0600` too.

!!! warning "Tokens logged by older versions"

    Earlier versions could record a web `--token` value in `pacifica.db` and
    `events.jsonl`. Stored rows are not rewritten. Delete them yourself and do
    not reuse that token.

See [Storage model](technical.md#storage-model) for the tables.

!!! tip "Isolate experiments"

    Point `PACIFICA_OBD_HOME` at a scratch directory when testing, so synthetic
    captures never mix with real vehicle data:

    ```sh
    export PACIFICA_OBD_HOME=$(mktemp -d)
    uv run pacifica-obd modules --start 7E0 --end 7E1 --timeout-ms 40 --json
    ```
