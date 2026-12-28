"""Command-line interface for pacifica-obd: argparse wiring and rendering.

`pacifica-obd --help` lists the commands and exit codes; docs/usage.md describes each
one. Nothing here speaks a protocol: reads come from :mod:`obd_generic` and
:mod:`capture`, writes go through :class:`diag_session.SessionKeeper`.

Two rules hold for every command. With ``--json``, stdout carries only JSON and all
messages go to stderr. A read that failed is shown as "not read", never as "none",
and does not exit 0.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import obd
from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.table import Table

from pacifica_obd import (
    capture,
    fca_keys,
    guarded,
    obd_generic,
    pacifica_data,
    private_files,
    raw_guard,
)
from pacifica_obd.adapter import (
    AdapterError,
    ElmAdapter,
    address_module,
    configure_bus,
    must_ok,
)
from pacifica_obd.database import EcuDatabase
from pacifica_obd.diag_session import (
    HOLD_LIMIT_S,
    UNLOCK_NOTICE,
    SessionKeeper,
    confirm_unlock,
    prepare_unlock,
)
from pacifica_obd.elm import Elm327Error
from pacifica_obd.profiles import looks_like_vin, normalize_vin, year_from_vin
from pacifica_obd.report import check_formats, write_dump
from pacifica_obd.security import SecurityLeaseStore
from pacifica_obd.seedkey import (
    SeedKeyError,
    find_secrets,
    load_algorithm,
    load_provider,
    parse_pairs,
)
from pacifica_obd.store import Store, data_dir, logging_enabled
from pacifica_obd.uds import (
    BUS_PROTOCOL,
    DEFAULT_PROBES,
    MAX_DATA_BYTES,
    did_ascii,
    did_value,
    is_counted,
    read_did,
    read_wait,
    security_access,
)

console = Console()
err_console = Console(stderr=True)

# The vLinker FS runs its host UART at 115.2 kbaud (per FORScan guidance).
DEFAULT_BAUD = 115200

# Handy PIDs for the Pacifica's live dashboard.
DEFAULT_WATCH = [
    "RPM",
    "SPEED",
    "COOLANT_TEMP",
    "ENGINE_LOAD",
    "THROTTLE_POS",
    "INTAKE_TEMP",
    "MAF",
    "FUEL_LEVEL",
    "ELM_VOLTAGE",
]

EXIT_NOTHING = 1
EXIT_FAILED = 2
EXIT_INCOMPLETE = 3
EXIT_INTERRUPTED = 130

EXIT_CODES = """\
exit codes:
  0    done; an empty result (no trouble codes) is also a success
  1    nothing there: no module answered, no local database, no records for that VIN
  2    could not run: bad arguments, no adapter, the car is not answering, or a
       confirmation is missing
  3    ran, but not (fully) successful: a read was refused or got no answer, a write
       or unlock was not accepted, or the scan stopped part-way. A scan of many modules
       still exits 0 when only some refused: it lists them (`incomplete` in --json)
  130  stopped with Ctrl-C (`watch` and `monitor` end this way normally and exit 0)
"""


# --------------------------------------------------------------------------- #
# output helpers
# --------------------------------------------------------------------------- #
def jdump(obj) -> None:
    print(json.dumps(obj, indent=2, default=obd_generic.jsonable))


def diag(args: argparse.Namespace):
    """Diagnostic/status console: stderr in JSON mode so stdout stays clean."""
    return err_console if getattr(args, "json", False) else console


def fail(message: str, code: int = EXIT_FAILED):
    """Print an error (always on stderr) and exit."""
    err_console.print(f"[red]{escape(message)}[/red]")
    sys.exit(code)


def _cell(value) -> str:
    """Any stored value as table text; old databases may hold a VIN as raw bytes."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode(errors="replace")
    return "" if value is None else escape(str(value))


def _table(title: str, columns, rows) -> None:
    table = Table(title=title)
    for column in columns:
        table.add_column(column)
    for row in rows:
        table.add_row(*(_cell(value) for value in row))
    console.print(table)


#: Why a read has no result, in words.
_NOT_READ_TEXT = {
    "no_response": "no answer",
    "negative": "the car refused",
    "not_supported": "not supported by this car",
    "not_read": "not asked",
}


# --------------------------------------------------------------------------- #
# the run's store, session and VIN
# --------------------------------------------------------------------------- #
def _store(args: argparse.Namespace) -> Store | None:
    return getattr(args, "store", None)


def _session(args: argparse.Namespace):
    return getattr(args, "session_id", None)


def _vin(args: argparse.Namespace):
    """The VIN this run's rows are stored under: --vin, or one the car reported."""
    return getattr(args, "discovered_vin", None)


def _open_store(args: argparse.Namespace) -> Store:
    """Read-only store for history/show/vehicles; exits 1 when there is none."""
    store = Store(db_file=getattr(args, "db", None) or None, readonly=True)
    if not store.available:
        err_console.print(f"[yellow]No local database found at {escape(str(store.db_file))}."
                          "[/yellow]")
        sys.exit(EXIT_NOTHING)
    return store


def _vin_conflict(args: argparse.Namespace, reported: str | None) -> bool:
    typed = normalize_vin(getattr(args, "vin", None))
    return bool(typed and reported and reported != typed
                and not getattr(args, "allow_vin_mismatch", False))


def _refuse_vin(args: argparse.Namespace, reported: str):
    args.discovered_vin = None  # which car this is, is the open question
    fail(f"The car reports VIN {reported}, not the --vin you entered. Stopped so two cars' "
         "records are not mixed up. Fix --vin or leave it out; --allow-vin-mismatch keeps "
         "yours anyway.")


def _settle_vin(args: argparse.Namespace, reported: str | None) -> None:
    """Take the VIN the car reported, or stop if it contradicts the typed one."""
    if _vin_conflict(args, reported):
        _refuse_vin(args, reported)
    if reported and not normalize_vin(getattr(args, "vin", None)):
        args.discovered_vin = reported


def _store_readings(args: argparse.Namespace, records: list[dict], category: str) -> None:
    store = _store(args)
    if store:
        for record in records:
            store.add_reading(
                _session(args), _vin(args), record["bus"], record["module"], record["did"],
                record.get("name"), record.get("hex"), record.get("ascii"),
                record["status"], record.get("raw"), category=category)


# --------------------------------------------------------------------------- #
# connections and scans
# --------------------------------------------------------------------------- #
def connect(args: argparse.Namespace) -> obd.OBD:
    """The python-OBD connection for the generic commands (raises AdapterError)."""
    diag(args).print("[dim]Connecting to the adapter…[/dim]")
    obd.logger.setLevel("CRITICAL")  # it repeats, less clearly, what is reported here
    return obd_generic.open_connection(args.port, baudrate=args.baud, timeout=args.timeout,
                                       check_voltage=args.check_voltage)


def open_elm(args: argparse.Namespace) -> ElmAdapter:
    """The raw adapter for the module commands (raises AdapterError)."""
    return ElmAdapter(port=args.port, baudrate=args.baud, timeout=args.timeout)


@contextmanager
def _generic(args: argparse.Namespace):
    conn = connect(args)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _scanning(args: argparse.Namespace, label: str):
    """Yield ``(cancel, progress)`` for a long scan.

    The first Ctrl-C asks the scan to stop, so what was read is still shown and saved;
    a second one ends the program at once.
    """
    cancel = threading.Event()

    def stop(_signum, _frame) -> None:
        if cancel.is_set():
            raise KeyboardInterrupt
        cancel.set()
        # Not print(): a signal can arrive in the middle of another write.
        os.write(2, b"\nStopping... press Ctrl-C again to quit at once.\n")

    main_thread = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, stop) if main_thread else None
    try:
        with diag(args).status(label) as status:
            def progress(event: dict) -> None:
                where = event.get("request_id") or event.get("did") or event.get("bus") or ""
                status.update(f"{label} [dim]{where}[/dim]")

            yield cancel, progress
    finally:
        if main_thread:
            signal.signal(signal.SIGINT, previous)


def _finish(*, cancelled: bool = False, answered: bool = True, complete: bool = True) -> None:
    """Exit with the documented code for a scan whose results are already shown."""
    if cancelled:
        err_console.print("[yellow]Stopped early; this result is partial.[/yellow]")
        sys.exit(EXIT_INTERRUPTED)
    if not answered:
        err_console.print("[yellow]No module answered. Check that the ignition is ON, and "
                          "the bus and ID range.[/yellow]")
        sys.exit(EXIT_NOTHING)
    if not complete:
        sys.exit(EXIT_INCOMPLETE)


# --------------------------------------------------------------------------- #
# argument types
# --------------------------------------------------------------------------- #
def _can_id(text) -> int:
    try:
        value = int(str(text), 16)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a hex CAN ID: {text!r}") from None
    if not 0 <= value <= 0x7FF:
        raise argparse.ArgumentTypeError(f"CAN ID out of 11-bit range: {text!r}")
    return value


def _hex_request(text) -> str:
    value = str(text).upper()
    if len(value) < 2 or len(value) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", value):
        raise argparse.ArgumentTypeError(f"not a hex request: {text!r}")
    return value


def _hex_data(text) -> str:
    value = str(text).upper()
    if len(value) % 2 or not re.fullmatch(r"[0-9A-F]*", value):
        raise argparse.ArgumentTypeError(f"not whole hex bytes: {text!r}")
    if len(value) // 2 > MAX_DATA_BYTES:
        raise argparse.ArgumentTypeError(f"at most {MAX_DATA_BYTES} data bytes fit in one request")
    return value


def _integer(text, low: int, high: int | None, what: str) -> int:
    try:
        value = int(str(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if value < low or (high is not None and value > high):
        raise argparse.ArgumentTypeError(what)
    return value


def _timeout_ms(text) -> int:
    return _integer(text, 1, 65535, "timeout must be 1..65535 ms")


def _width(text) -> int:
    return _integer(text, 1, 4, "width must be 1..4 bytes")


def _tcp_port(text) -> int:
    return _integer(text, 0, 65535, "TCP port must be 0..65535")


def _positive_int(text) -> int:
    return _integer(text, 1, None, "must be 1 or more")


def _number(text) -> int:
    """A non-negative integer, decimal or 0x-prefixed."""
    value = str(text).strip().lower()
    try:
        number = int(value, 16) if value.startswith("0x") else int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def _level(text) -> int:
    level = _number(text)
    if level % 2 == 0 or level > 0x7D:
        raise argparse.ArgumentTypeError("security level must be an odd number, 1..125 (0x7D)")
    return level


def _positive_interval(text) -> float:
    try:
        value = float(str(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return value


def _did(text) -> int:
    value = str(text).upper().removeprefix("0X")
    if not re.fullmatch(r"[0-9A-Fa-f]{4}", value):
        raise argparse.ArgumentTypeError(f"not a 4-hex DID: {text!r}")
    return int(value, 16)


def _vin_arg(text) -> str:
    value = normalize_vin(text)
    if not looks_like_vin(value):
        raise argparse.ArgumentTypeError(f"not a valid VIN: {text!r}")
    return value


def _checked(check):
    """An argparse type from a shared validator that raises ValueError."""
    def parse(text):
        try:
            return check(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
    return parse


# --------------------------------------------------------------------------- #
# generic OBD-II commands
# --------------------------------------------------------------------------- #
def cmd_ports(args: argparse.Namespace) -> None:
    ports = obd.scan_serial()
    if args.json:
        jdump({"ports": ports})
    elif ports:
        _table("Candidate serial ports", ("#", "Device"), enumerate(ports, 1))
    else:
        console.print("[yellow]No candidate serial ports found.[/yellow]")
        console.print("[dim]Plug in the adapter, then run this again. If your system uses an "
                      "unusual name for it, pass --port PATH.[/dim]")


def cmd_info(args: argparse.Namespace) -> None:
    """Adapter and link summary; works with the ignition off, and says so."""
    with _generic(args) as conn:
        data = obd_generic.connection_info(conn)
    if args.json:
        jdump(data)
        return
    car = {"car": "answering", "adapter": "not answering (is the ignition ON?)"}
    _table("Connection info", ("Item", "Value"), [
        ("Port", data["port"]),
        ("Car", car.get(data["link"], "connection lost")),
        ("Protocol", data["protocol"] or "—"),
        ("Adapter (ATI)", data["adapter"] or "—"),
        ("Voltage (ATRV)", obd_generic.value_text(data["voltage"]) or "—"),
        ("VIN", data["vin"] or "not read (try the `vin` command)"),
    ])


def cmd_vin(args: argparse.Namespace) -> None:
    """Mode 09 first, then DID F190 from each known module (many hybrids need it)."""
    with _generic(args) as conn:
        vin = obd_generic.read_vin(conn)
        link = None if vin else obd_generic.link_state(conn)
    if vin is None:
        diag(args).print("[dim]Mode 09 gave no VIN; asking the modules (UDS F190)…[/dim]")
        with open_elm(args) as elm, _scanning(args, "Asking modules for the VIN") as (cancel, _):
            vin = capture.read_uds_vin(elm, cancel=cancel)
            cancelled = cancel.is_set()
        if vin is None and cancelled:
            sys.exit(EXIT_INTERRUPTED)
        if vin is None and link != "car":
            fail("The car is not answering. Turn the ignition to ON (or start the engine) and "
                 "try again.")
    args.discovered_vin = vin
    if args.json:
        jdump({"vin": vin})
    elif vin:
        console.print(f"[bold green]VIN:[/bold green] {vin}")
    else:
        console.print("[yellow]The car answers, but no module returned a VIN.[/yellow]")
    if vin is None:
        sys.exit(EXIT_INCOMPLETE)


def _render_codes(codes: dict, kind: str, label: str) -> None:
    items, status = codes[kind], codes["read"][kind]
    if items is None:
        console.print(f"[yellow]{label}: not read ({_NOT_READ_TEXT.get(status, status)})"
                      "[/yellow]")
        return
    if not items:
        console.print(f"[green]{label}: none[/green]")
        return
    _table(label, ("Code", "Description"),
           [(item["code"], item["description"]) for item in items])
    if status != "ok":
        console.print(f"[yellow]{label}: not every module gave its list "
                      f"({_NOT_READ_TEXT.get(status, status)}); there may be more.[/yellow]")


def _render_all_codes(codes: dict) -> None:
    _render_codes(codes, "stored", "Stored codes (mode 03)")
    _render_codes(codes, "pending", "Pending codes (mode 07)")
    _render_codes(codes, "permanent", "Permanent codes (mode 0A)")


def _codes_read(codes: dict) -> bool:
    """True unless a list that this car should have could not be read."""
    read = codes["read"]
    return read["stored"] == "ok" and all(
        status in ("ok", "not_supported") for status in read.values())


_NOTHING_TO_CLEAR = "nothing_to_clear"


def cmd_dtc(args: argparse.Namespace) -> None:
    if args.clear and args.json and not args.force:
        fail("--json --clear requires --force (no prompt in JSON mode).")
    with _generic(args) as conn:
        codes = obd_generic.read_codes(conn)
        if _store(args):
            _store(args).add_generic_codes(_session(args), _vin(args), codes)
        if not args.json:
            _render_all_codes(codes)
        cleared = _clear_codes(args, conn, codes) if args.clear else None
    if args.json:
        data = {**codes, "cleared": bool(cleared and cleared["cleared"])}
        if cleared:
            data["clear"] = cleared
        jdump(data)
    done = not cleared or cleared["cleared"] or cleared["status"] == _NOTHING_TO_CLEAR
    if not done or (not (cleared and cleared["cleared"]) and not _codes_read(codes)):
        sys.exit(EXIT_INCOMPLETE)


def _clear_codes(args: argparse.Namespace, conn, codes: dict) -> dict:
    """Run the clear and say what happened. ``status`` tells why, if nothing was cleared."""
    try:
        result = _checked_clear(args, conn, codes)
    except obd_generic.ClearRefused as exc:
        _note_clear(args, status=exc.code, sent=False, reason=str(exc))
        result = {"cleared": False, "status": exc.code, "reason": str(exc), "after": None,
                  "sent": False, "outcome": "refused"}
    if args.json:
        return result
    if result["cleared"]:
        console.print("[green]The car confirmed that it cleared its codes.[/green]")
        if result["after"] is None:
            console.print("[yellow]The connection was lost before the codes could be read "
                          "again.[/yellow]")
    elif result["status"] == _NOTHING_TO_CLEAR:
        console.print(f"[yellow]Nothing to clear.[/yellow] {escape(result['reason'])}")
    elif result["outcome"] == "unknown":
        err_console.print(f"[red]Codes may have been cleared.[/red] {escape(result['reason'])} "
                          "Do not send it again before you have read them.")
    else:
        err_console.print(f"[red]Not cleared.[/red] {escape(result['reason'])}")
    if result["after"]:
        console.print("[bold]Read again after clearing:[/bold]")
        _render_all_codes(result["after"])
    return result


def _note_clear(args: argparse.Namespace, **detail) -> int | None:
    store = _store(args)
    return store.event(_session(args), "clear-codes", "04", detail) if store else None


def _checked_clear(args: argparse.Namespace, conn, codes: dict) -> dict:
    """Check the car, keep what clearing erases, confirm, and clear once.

    The same checks as the web app; ``--force`` skips only the question.
    """
    evidence = obd_generic.clear_evidence(conn, codes)
    args.discovered_vin = _vin(args) or obd_generic.read_vin(conn)
    store = _store(args)
    if store:
        store.backfill_vin(_session(args), _vin(args))  # the codes were stored before it
    if args.log_failed or (store and not _note_clear(args, status="previewed", **evidence)):
        raise obd_generic.ClearRefused(
            "not_saved", "The codes could not be saved first, so nothing was cleared. Free the "
            "log database, or use --no-log to clear without a record.")
    confirmed = guarded.confirmation()
    if not args.force:
        console.print("\n[bold red]About to CLEAR codes.[/bold red] This erases freeze-frame "
                      "data and resets readiness monitors. "
                      + ("What could be read was saved in the log first." if store else
                         "Logging is off, so nothing was saved."))
        if not _typed("Type 'yes' to confirm: ", "yes"):
            _note_clear(args, status="not_confirmed", sent=False)
            fail("Not confirmed; nothing was cleared.")
    sending = False

    def authorize() -> None:
        nonlocal sending
        confirmed()
        sending = True

    try:
        result = obd_generic.clear_reviewed(conn, evidence, authorize=authorize)
    except (Exception, KeyboardInterrupt) as exc:
        if not sending:
            if not isinstance(exc, obd_generic.ClearRefused):  # noted by the caller
                _note_clear(args, status="not_sent", sent=False, reason=str(exc))
            raise
        _note_clear(args, status="unknown", sent=None, reason=str(exc) or "interrupted")
        fail("Stopped or disconnected after the request was sent, so the codes may or may not "
             "have been cleared. Do not send it again; read them first.",
             EXIT_INTERRUPTED if isinstance(exc, KeyboardInterrupt) else EXIT_FAILED)
    outcome = obd_generic.clear_status(result)
    _note_clear(args, status=outcome, sent=True, reason=result["reason"])
    if store and result["after"]:
        store.add_generic_codes(_session(args), _vin(args), result["after"])
    return {**result, "sent": True, "outcome": outcome, "before": evidence}


def _typed(prompt: str, expected: str) -> bool:
    try:
        return input(prompt).strip().lower() == expected.lower()
    except EOFError:  # stdin is closed: nobody confirmed
        return False


def cmd_live(args: argparse.Namespace) -> None:
    with _generic(args) as conn:
        obd_generic.require_link(conn)
        # supported_pids leaves out CLEAR_DTC, which python-OBD lists as "supported".
        rows = obd_generic.read_live(conn, obd_generic.supported_pids(conn))
    if args.json:
        jdump({"pids": rows})
        return
    _table("Current values — supported PIDs", ("PID", "Command", "Value"),
           [(row["name"], row["command"], obd_generic.value_text(row["value"]) or "—")
            for row in rows])


def cmd_watch(args: argparse.Namespace) -> None:
    commands, rejected = obd_generic.select_live(
        args.pids.split(",") if args.pids else DEFAULT_WATCH)
    if rejected:
        diag(args).print(f"[red]Skipping {escape(', '.join(rejected))}[/red]: unknown, or not a "
                         "live value. Run `pacifica-obd live` to see the names this car has.")
    if not commands:
        fail("None of those PIDs can be watched.")
    path = Path(args.csv).expanduser() if args.csv else None
    if path and not path.parent.is_dir():
        fail(f"Cannot write {path}: the folder does not exist.")

    csv_file = writer = live = None
    with _generic(args) as conn:
        obd_generic.require_link(conn)
        try:
            if path:  # opened only now, so a failed connection cannot empty an old log
                csv_file = open(path, "w", newline="", encoding="utf-8")
                writer = csv.writer(csv_file)
                writer.writerow(["timestamp", *[c.name for c in commands]])
                diag(args).print(f"[dim]Logging CSV to {escape(str(path))}[/dim]")
            diag(args).print(f"[dim]Polling {', '.join(c.name for c in commands)} every "
                             f"{args.interval}s — Ctrl-C to stop.[/dim]")
            if not args.json:
                live = Live(refresh_per_second=2, console=console)
                live.start()
            while True:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                values = {row["name"]: row["value"]
                          for row in obd_generic.read_live(conn, commands)}
                texts = {name: obd_generic.value_text(value) for name, value in values.items()}
                if args.json:
                    print(json.dumps({"timestamp": stamp, "values": values}), flush=True)
                else:
                    table = Table(title="Live data")
                    table.add_column("PID")
                    table.add_column("Value", justify="right")
                    for name, text in texts.items():
                        table.add_row(name, text or "—")
                    live.update(table)
                if writer:
                    writer.writerow([stamp, *[text or "" for text in texts.values()]])
                    csv_file.flush()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            pass
        finally:
            if live:
                live.stop()
            if csv_file:
                csv_file.close()
                diag(args).print(f"[dim]Saved {escape(str(path))}[/dim]")
    diag(args).print("[dim]Stopped.[/dim]")


def cmd_readiness(args: argparse.Namespace) -> None:
    """Readiness / I-M monitors (mode 01 PID 01) — useful before an emissions test."""
    with _generic(args) as conn:
        data = obd_generic.read_readiness(conn)
    if args.json:
        jdump(data)
    elif not data["available"]:
        reason = _NOT_READ_TEXT.get(data["status"], data["reason"])
        console.print(f"[yellow]Readiness: not read ({reason})[/yellow]")
    else:
        mil = "[red]ON[/red]" if data["mil"] else "[green]off[/green]"
        console.print(f"[bold]Ignition type:[/bold] {data['ignition_type']}")
        console.print(f"[bold]MIL (check-engine):[/bold] {mil}")
        console.print(f"[bold]Stored DTCs:[/bold] {data['dtc_count']}")
        if data["ready"]:
            console.print("[bold green]READY — monitors complete, no MIL, no codes.[/bold green]")
        else:
            console.print("[bold yellow]NOT READY[/bold yellow]")
        if data["monitors"]:
            _table("Readiness monitors", ("Monitor", "Status"),
                   [(m["name"].replace("_", " ").title(),
                     "complete" if m["complete"] else "incomplete") for m in data["monitors"]])
        else:
            console.print("[dim]No monitors reported as available.[/dim]")
    if not data["available"]:
        sys.exit(EXIT_INCOMPLETE)


def cmd_freeze(args: argparse.Namespace) -> None:
    """The snapshot stored with a trouble code (mode 02)."""
    with _generic(args) as conn:
        data = obd_generic.read_freeze(conn)
    if args.json:
        jdump(data)
    elif data["dtc"] is None:
        console.print(f"[yellow]{data['reason'].capitalize()}.[/yellow]")
        if data["status"] == "ok":
            console.print("[dim]A snapshot is only captured when an emissions fault sets.[/dim]")
    else:
        console.print(f"[bold]Freeze-frame DTC:[/bold] [red]{data['dtc']}[/red]")
        if data["params"]:
            _table("Freeze-frame snapshot (mode 02, frame 0)", ("PID", "Parameter", "Value"),
                   [(p["pid"], p["name"], f"{p['value']:g} {p['unit']}") for p in data["params"]])
        else:
            console.print(f"[yellow]{data['reason'].capitalize()}.[/yellow]")
    if data["status"] != "ok" or (data["dtc"] and not data["params"]):
        sys.exit(EXIT_INCOMPLETE)


def cmd_scan(args: argparse.Namespace) -> None:
    with _generic(args) as conn:
        codes = obd_generic.read_codes(conn)
        data = {
            "status": str(conn.status()),
            "protocol": conn.protocol_name(),
            "vin": obd_generic.read_vin(conn),
            "stored_dtcs": codes["stored"],
            "pending_dtcs": codes["pending"],
            "permanent_dtcs": codes["permanent"],
            "read": codes["read"],
            "total_dtcs": codes["total"],
            "supported_pids": len(obd_generic.supported_pids(conn)),
        }
    args.discovered_vin = data["vin"]
    if _store(args):
        _store(args).add_generic_codes(_session(args), data["vin"], codes)
    if args.json:
        jdump(data)
    else:
        console.print(f"[bold]Status:[/bold] {data['status']}")
        console.print(f"[bold]Protocol:[/bold] {data['protocol'] or '—'}")
        console.print(f"[bold]VIN:[/bold] {data['vin'] or 'not read (try the `vin` command)'}")
        _render_all_codes(codes)
        console.print(f"[bold]Supported OBD-II PIDs:[/bold] {data['supported_pids']}")
    if not _codes_read(codes):
        sys.exit(EXIT_INCOMPLETE)


# --------------------------------------------------------------------------- #
# raw commands
# --------------------------------------------------------------------------- #
def cmd_raw(args: argparse.Namespace) -> None:
    """Send arbitrary AT/ST/OBD/UDS commands straight to the adapter.

    The same three-tier guard as the web console (``pacifica_obd.raw_guard``) is
    applied first, but here the deny tier is *reachable* behind an explicit
    ``--force``: the CLI is the expert escape hatch, and the guard exists so that
    a dangerous command is never sent by accident. Classification happens before
    the port is opened, so a refused command cannot touch the adapter.
    """
    decisions = [(command, raw_guard.classify(command)) for command in args.commands]
    if args.force:
        denied = [command for command, decision in decisions
                  if decision.tier == raw_guard.DENY]
        if denied or args.no_auto_format or args.no_flow_control:
            err_console.print(
                f"[bold yellow]--force: sending {escape(', '.join(denied)) or 'adapter state'} "
                "past the guard. A wrong write can lock or damage a module; the "
                "SGW may refuse, and this tool cannot undo a change.[/bold yellow]"
            )
    else:
        _refuse_guarded(args, decisions)

    results: list[dict] = []
    error = None
    with open_elm(args) as elm:
        if args.protocol:
            must_ok(elm, "ATTP" + args.protocol)  # try protocol (non-saving, no EEPROM write)
        if args.header:
            if len(args.header) == 3:
                address_module(elm, args.header)  # also lets the module's replies through
            else:
                must_ok(elm, "ATSH " + args.header)
        for wanted, command in ((args.headers, "ATH1"), (args.no_auto_format, "ATCAF0"),
                                (args.no_flow_control, "ATCFC0"), (args.allow_long, "ATAL")):
            if wanted:
                must_ok(elm, command)
        for command, decision in decisions:
            # The classified form, so what is sent is exactly what was judged. Only
            # --force gets here with text the guard could not parse.
            text = decision.command or command
            try:
                response = elm.cmd(text, wait=args.timeout)
            except (Elm327Error, ValueError) as exc:
                error = str(exc)
                break
            results.append({"command": command, "response": response})
            if not args.json:
                console.print(f"[bold]{escape(command)}[/bold] -> {escape(str(response))}")
        port = elm.port
    if args.json and results:
        jdump({"port": port, "results": results, "error": error})
    if error:
        fail(error, EXIT_INCOMPLETE if results else EXIT_FAILED)


def _refuse_guarded(args: argparse.Namespace, decisions) -> None:
    """Exit 2 if anything here needs --confirm or --force that was not given."""
    blocked = False
    for command, decision in decisions:
        if decision.tier == raw_guard.DENY:
            why = "denied"
        elif decision.tier == raw_guard.CONFIRM and not args.confirm:
            why = "needs --confirm"
        else:
            continue
        blocked = True
        err_console.print(f"[red]refusing {escape(repr(command))} ({why}):[/red] "
                          f"{escape(decision.reason)}")
        if decision.note:
            err_console.print(f"  [dim]{escape(decision.note)}[/dim]")
    if blocked:
        err_console.print(
            "[yellow]Read-tier commands run as-is; confirm-tier needs --confirm; "
            "the deny tier needs --force (it can change a module).[/yellow]"
        )
        sys.exit(EXIT_FAILED)
    # These flags put the adapter into a mode the guard refuses by name.
    if args.no_auto_format:
        fail("--no-auto-format sends ATCAF0: with framing off the first data byte is the "
             "ISO-TP PCI, so a classified read can deliver any service. Add --force if that "
             "is genuinely what you want.")
    if args.no_flow_control:
        fail("--no-flow-control sends ATCFC0: without flow control a multi-frame reply cannot "
             "complete, so reads look like 'no response'. Add --force to override.")


# --------------------------------------------------------------------------- #
# whole-car module reads (UDS, CAN-C / CAN-IHS)
# --------------------------------------------------------------------------- #
def _check_range(args: argparse.Namespace) -> None:
    if args.end < args.start:
        fail("--end must be >= --start.")


def _module_label(request_id: str) -> str:
    row = pacifica_data.module_row(request_id) or {}
    return f"{request_id} {row.get('name') or ''}".strip()


def cmd_modules(args: argparse.Namespace) -> None:
    """Probe a CAN bus for UDS-responding modules."""
    _check_range(args)
    decision = raw_guard.classify(args.session)
    if decision.tier != raw_guard.READ:
        # Every ID in the range gets this request, so only harmless reads qualify.
        fail(f"--session {args.session} is refused: a scan only sends reads to a whole range "
             f"of modules ({decision.reason}).")

    with open_elm(args) as elm, \
            _scanning(args, f"Scanning {args.bus} for modules") as (cancel, progress):
        result = capture.discover(
            elm, bus=args.bus, start=args.start, end=args.end, timeout_ms=args.timeout_ms,
            probes=(args.session, *DEFAULT_PROBES[1:]), cancel=cancel, progress=progress)
        found = result["modules"]
        if args.identify:
            capture.identify_modules(elm, found, timeout_ms=args.timeout_ms, cancel=cancel)
        cancelled = cancel.is_set()

    args.discovered_powertrain = result["powertrain"]
    _settle_vin(args, next((entry["vin"] for entry in found if entry.get("vin")), None))
    if _store(args):
        for entry in found:
            _store(args).add_module(_session(args), _vin(args), args.bus, entry)

    protocol = BUS_PROTOCOL[args.bus]
    if args.json:
        jdump({
            "bus": args.bus,
            "protocol": protocol,
            "range": ["%03X" % args.start, "%03X" % args.end],
            "modules": found,
            "cancelled": cancelled,
        })
    elif found:
        _table(f"Modules on {args.bus} (STP {protocol})",
               ("Request", "Response", "Type", "VIN / Part"),
               [(_module_label(entry["request_id"]), entry["response_id"], entry["kind"],
                 entry.get("vin") or entry.get("part_number")) for entry in found])
        console.print(f"[dim]{len(found)} module(s) responded.[/dim]")
    _finish(cancelled=cancelled, answered=bool(found))


_STATE_ORDER = {"active": 0, "pending": 1, "stored": 2, "history": 3, "not_tested": 4}


def _dtc_rows(record: dict, dtcs: list[dict]) -> list[tuple]:
    ordered = sorted(dtcs, key=lambda dtc: _STATE_ORDER.get(dtc["state"], 9))
    return [(record["bus"], _module_label(record["request_id"]),
             f"{dtc['code']}-{dtc['failure_type']}", dtc["state"].replace("_", " "),
             dtc.get("description"), ", ".join(dtc["flags"])) for dtc in ordered]


def cmd_dtc_all(args: argparse.Namespace) -> None:
    """Read DTCs (UDS 0x19) from every responding module on one or both buses."""
    _check_range(args)
    with open_elm(args) as elm, _scanning(args, "Reading codes") as (cancel, progress):
        result = capture.scan_codes(
            elm, bus=args.bus, module=args.module, start=args.start, end=args.end,
            timeout_ms=args.timeout_ms, cancel=cancel, progress=progress)

    records = result["modules"]
    if _store(args):
        for record in records:
            _store(args).add_dtcs(_session(args), _vin(args), record["bus"],
                                  record["request_id"], record["dtcs"], record["raw"],
                                  read_status=record["status"])
    if args.json:
        jdump(result)
    elif records:
        _render_module_codes(args, result)
    _finish(cancelled=result["cancelled"],
            answered=any(record["status"] in ("ok", "negative", "not_supported")
                         for record in records),
            # Some modules always refuse this request; that alone is a normal scan.
            complete=result["total_dtcs"] is not None)


def _render_module_codes(args: argparse.Namespace, result: dict) -> None:
    rows, older, untested, unread = [], [], 0, 0
    for record in result["modules"]:
        if record["status"] != "ok":
            unread += 1
            rows.append((record["bus"], _module_label(record["request_id"]), "—", "not read",
                         record["detail"], ""))
            continue
        counted = [dtc for dtc in record["dtcs"] if is_counted(dtc)]
        rows += _dtc_rows(record, counted) or [
            (record["bus"], _module_label(record["request_id"]), "—", "none", "no codes", "")]
        rest = [dtc for dtc in record["dtcs"] if not is_counted(dtc)]
        shown = [dtc for dtc in rest if args.all or dtc["state"] != "not_tested"]
        older += _dtc_rows(record, shown)
        untested += len(rest) - len(shown)
    columns = ("Bus", "Module", "Code", "State", "Description", "Flags")
    _table("All-module DTCs (UDS 0x19)", columns, rows)
    if older:
        _table("Not current, not counted", columns, older)
    if untested:
        console.print(f"[dim]{untested} code(s) the modules listed as never tested are not "
                      "shown; --all lists them.[/dim]")
    total = result["total_dtcs"]
    modules = len(result["modules"])
    if total is None:
        console.print(f"[yellow]No codes could be read from {modules} module(s).[/yellow]")
    else:
        console.print(f"[dim]{total} DTC(s) across {modules - unread} module(s).[/dim]")
        if unread:
            console.print(f"[yellow]{unread} module(s) could not be read; they may hold codes."
                          "[/yellow]")


def cmd_read_did(args: argparse.Namespace) -> None:
    """Read Data Identifiers (UDS 0x22) from a single module."""
    wait = read_wait(args.timeout_ms)
    module = "%03X" % args.module
    with open_elm(args) as elm:
        configure_bus(elm, args.bus, args.timeout_ms)
        expected = capture.open_module(elm, args.module, wait=wait)
        results = [{**read_did(elm, did, wait, expect_header=expected),
                    "module": module, "bus": args.bus} for did in args.dids]
    if args.json:
        jdump({"module": module, "bus": args.bus, "dids": results})
    else:
        _table(f"DIDs from module {module} ({args.bus})", ("DID", "Name", "Hex", "ASCII"),
               [(r["did"], r.get("name"), did_value(r), did_ascii(r)) for r in results])
    _settle_vin(args, capture.vin_of(results))
    _store_readings(args, results, "did")
    _finish(answered=any(r["status"] != "no_response" for r in results),
            complete=all(r["status"] == "ok" for r in results))


def cmd_module_info(args: argparse.Namespace) -> None:
    """Read a module's identification block (F186..F191) from one module or a scan."""
    _check_range(args)
    with open_elm(args) as elm, \
            _scanning(args, "Reading identification") as (cancel, progress):
        result = capture.scan_identification(
            elm, bus=args.bus, module=args.module, start=args.start, end=args.end,
            timeout_ms=args.timeout_ms, cancel=cancel, progress=progress)
    records = result["modules"]
    if args.json:
        jdump(result)
    elif records:
        rows, last = [], None
        for record in records:
            key = (record["bus"], record["module"])
            rows.append((*(("", "") if key == last
                           else (record["bus"], _module_label(record["module"]))),
                         record.get("name") or record["did"], did_value(record),
                         did_ascii(record)))
            last = key
        _table("Module identification", ("Bus", "Module", "Item", "Hex", "ASCII"), rows)
    _settle_vin(args, result["vin"])
    _store_readings(args, records, "module-info")
    _finish(cancelled=result["cancelled"],
            answered=any(r["status"] != "no_response" for r in records),
            # Few modules have every identifier; only reading none at all is a failure.
            complete=any(r["status"] == "ok" for r in records))


def cmd_did_sweep(args: argparse.Namespace) -> None:
    """Sweep a DID range on one module and classify each reply (reads only).

    Sends ``10 03`` to open the session and ``22 <DID>`` per identifier — nothing
    else. The plan is bounded by :mod:`pacifica_obd.didsweep` and every command
    is checked against the Raw console's read/confirm/deny guard before the port
    is opened, so a non-read service is refused rather than sent.
    """
    from pacifica_obd import didsweep
    from pacifica_obd.web import service

    try:
        sweep = didsweep.plan(args.start, args.end, step=args.step, max_reads=args.max_reads)
        didsweep.assert_read_only(didsweep.session_commands(sweep))
    except ValueError as exc:
        fail(str(exc))
    preset_path = Path(args.save_preset).expanduser() if args.save_preset else None
    if preset_path and not preset_path.parent.is_dir():
        fail(f"Cannot write {preset_path}: the folder does not exist.")

    label = f"Sweeping {len(sweep.dids)} DID(s) on {args.module:03X} ({args.bus})"
    with open_elm(args) as elm, _scanning(args, label) as (cancel, progress):
        result = service.sweep_dids(
            elm, bus=args.bus, module=args.module, start=args.start, end=args.end,
            step=args.step, max_reads=args.max_reads, timeout_ms=args.timeout_ms,
            cancel=cancel, progress=progress,
        )

    saved = _save_sweep_preset(args, preset_path, result) if preset_path else None
    if args.json:
        jdump({**result, **({"saved_preset": saved} if preset_path else {})})
    else:
        _render_sweep(result)
    _finish(cancelled=bool(result.get("cancelled")),
            answered=any(entry["status"] != "no_response" for entry in result["dids"]),
            complete=not preset_path or saved is not None)


def _render_sweep(result: dict) -> None:
    rows = []
    for entry in result["dids"]:
        verdict = entry.get("verdict") or {}
        inferred = verdict.get("kind") or ""
        if verdict.get("confidence") and verdict["kind"] != "unknown":
            inferred = f"{inferred} · {verdict['confidence']}"
        rows.append((entry["did"], entry["status"], entry.get("hex"), inferred))
    _table(f"DID sweep on {result['module']} ({result['bus']}, read-only)",
           ("DID", "Status", "Hex", "Inferred"), rows)
    console.print(f"[dim]{result['answered']} of {result['plan']['count']} DID(s) answered.[/dim]")

    best = (result.get("candidates") or {}).get("best") or {}
    if best:
        _table("Best candidates", ("Role", "DID", "Confidence", "Scale", "Count", "Why"),
               [(role, best[role]["did"], best[role]["confidence"], best[role]["scale"],
                 best[role]["count"], best[role]["reason"])
                for role in ("cell_voltages", "pack_voltage", "soc", "temperature")
                if best.get(role)])
    else:
        console.print("[yellow]Nothing was classified — no candidate shape was found.[/yellow]")
    for note in (result.get("preset") or {}).get("notes", []):
        console.print(f"[dim]note: {escape(note)}[/dim]")
    console.print("[dim]Reads only: 10 03 then 22 <DID>; nothing was written to the bus.[/dim]")


def _save_sweep_preset(args: argparse.Namespace, path: Path, result: dict) -> str | None:
    """Write a battery preset JSON from the sweep's best candidates (or refuse)."""
    suggestion = result.get("preset") or {}
    if not suggestion.get("available") or not suggestion.get("preset"):
        err_console.print("[yellow]Not saving a preset: nothing was confidently classified."
                          "[/yellow]")
        return None
    try:
        path.write_text(json.dumps(suggestion["preset"], indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    except OSError as exc:
        err_console.print(f"[red]Could not write {escape(str(path))}: {escape(str(exc))}[/red]")
        return None
    diag(args).print(f"[green]wrote[/green] {escape(str(path))}")
    return str(path)


def cmd_monitor(args: argparse.Namespace) -> None:
    """Poll UDS DIDs on one or many modules and store each sample."""
    _check_range(args)
    wait = read_wait(args.timeout_ms)
    dids = list(dict.fromkeys(did for group in args.dids for did in group))
    store = _store(args)
    with open_elm(args) as elm:
        if args.module is not None:
            configure_bus(elm, args.bus, args.timeout_ms)
            modules = ["%03X" % args.module]
        else:
            with _scanning(args, f"Scanning {args.bus} for modules") as (cancel, progress):
                found = capture.discover(
                    elm, bus=args.bus, start=args.start, end=args.end,
                    timeout_ms=args.timeout_ms, cancel=cancel, progress=progress)
            modules = [entry["request_id"] for entry in found["modules"]]
            _finish(cancelled=found["cancelled"], answered=bool(modules))
        diag(args).print(f"[dim]Monitoring {len(modules)} module(s) x {len(dids)} DID(s) every "
                         f"{args.interval}s — Ctrl-C to stop.[/dim]")
        try:
            while True:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                rows = []
                for module in modules:
                    # A fresh session each cycle, so it never expires.
                    expected = capture.open_module(elm, module, wait=wait)
                    rows += [_sample(module, read_did(elm, did, wait, expect_header=expected))
                             for did in dids]
                if store:
                    store.add_samples(_session(args), _vin(args), [{
                        "bus": args.bus, "module": row["module"], "did": row["did"],
                        "name": row["name"], "value_num": row["num"],
                        "value_text": row["ascii"] or row["hex"], "status": row["status"],
                        "ts": stamp} for row in rows])
                if args.json:
                    print(json.dumps({"timestamp": stamp, "values": rows}), flush=True)
                else:
                    _table("Live UDS data", ("Module", "DID", "Name", "Hex", "ASCII"),
                           [(r["module"], r["did"], r["name"], did_value(r), r["ascii"])
                            for r in rows])
                time.sleep(args.interval)
        except KeyboardInterrupt:
            diag(args).print("[dim]Stopped.[/dim]")
    if store:
        diag(args).print(f"[dim]Saved samples to {escape(str(store.db_file))}[/dim]")


def _sample(module: str, record: dict) -> dict:
    value = record.get("hex")
    return {"module": module, "did": record["did"], "name": record.get("name"),
            "status": record["status"], "hex": value, "ascii": record.get("ascii"),
            "num": int(value, 16) if value and len(value) <= 4 else None}


# --------------------------------------------------------------------------- #
# full capture and dump
# --------------------------------------------------------------------------- #
def _snapshot(args: argparse.Namespace, elm, cancel, progress, assumed_vin=None) -> dict:
    snapshot = capture.capture_snapshot(
        elm, bus=args.bus, start=args.start, end=args.end, timeout_ms=args.timeout_ms,
        vin=args.vin, assumed_vin=assumed_vin, allow_vin_mismatch=args.allow_vin_mismatch,
        store=_store(args), session_id=_session(args), cancel=cancel, progress=progress)
    args.discovered_vin = snapshot["vin"]
    args.discovered_powertrain = snapshot["powertrain"]
    return snapshot


def cmd_capture(args: argparse.Namespace) -> None:
    """Full snapshot: discover modules, read DTCs and the ID block, persist it all."""
    _check_range(args)
    with open_elm(args) as elm, _scanning(args, "Capturing") as (cancel, progress):
        snapshot = _snapshot(args, elm, cancel, progress)
    if args.json:
        jdump(snapshot)
    else:
        totals = capture.assemble_dump(snapshot=snapshot)["totals"]
        console.print(f"[bold]VIN:[/bold] {snapshot['vin'] or '—'}")
        console.print(f"[bold]Modules:[/bold] {totals['modules']}  "
                      f"[bold]DTCs:[/bold] {_count(totals['dtcs'])}  "
                      f"[bold]Readings:[/bold] {totals['readings']}")
        _warn_unread(totals)
        if _store(args):
            console.print(f"[dim]Stored to {escape(str(_store(args).db_file))}[/dim]")
        else:
            console.print("[dim]Not stored (logging is off).[/dim]")
    if snapshot["vin_mismatch"] and not args.allow_vin_mismatch:
        _refuse_vin(args, snapshot["vin_mismatch"]["reported"])
    if snapshot["aborted"] and not snapshot["cancelled"]:
        fail(f"Stopped part-way: {snapshot['aborted']}",
             EXIT_INCOMPLETE if snapshot["modules"] else EXIT_FAILED)
    _finish(cancelled=snapshot["cancelled"], answered=bool(snapshot["modules"]))


def _count(total: int | None) -> str:
    return "not read" if total is None else str(total)


def _warn_unread(totals: dict) -> None:
    if totals["unread_modules"]:
        err_console.print(f"[yellow]The codes of {totals['unread_modules']} module(s) could not "
                          "be read; they may hold some.[/yellow]")


def _dump_dir(args: argparse.Namespace) -> Path:
    """The folder a dump goes to, created now: a bad --out must not cost a full scan."""
    if args.out:
        directory = Path(args.out).expanduser()
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        parent = private_files.make_dir(private_files.make_dir(data_dir()) / "dumps")
        directory, suffix = parent / stamp, 1
        while directory.exists():
            directory, suffix = parent / f"{stamp}-{suffix}", suffix + 1
    if not directory.exists():
        private_files.make_dir(directory)
    if not directory.is_dir() or not os.access(directory, os.W_OK):
        fail(f"Cannot write to {directory}.")
    return directory


def build_vehicle_dump(args: argparse.Namespace, cancel=None, progress=None) -> dict:
    """Collect everything readable from the vehicle into one dict (`assemble_dump`).

    Adapter failures end up in ``aborted`` with everything read so far kept.
    """
    generic, adapter, snapshot, reported = None, {}, {}, None
    problems: list[str] = []

    if not args.no_generic:
        conn = None
        try:
            conn = connect(args)
            info = obd_generic.connection_info(conn)
            adapter = {"port": info["port"], "protocol": info["protocol"],
                       "status": info["status"], "identity": info["adapter"],
                       "voltage": obd_generic.value_text(info["voltage"])}
            reported = info["vin"]
            if not _vin_conflict(args, reported):
                generic = obd_generic.read_generic(conn, DEFAULT_WATCH)
        except (AdapterError, Elm327Error) as exc:
            problems.append(f"generic pass failed: {exc}")
        finally:
            if conn is not None:
                conn.close()
        time.sleep(0.3)  # let the adapter settle before the UDS pass reopens it

    if not (args.no_uds or _vin_conflict(args, reported) or (cancel and cancel.is_set())):
        try:
            with open_elm(args) as elm:
                snapshot = _snapshot(args, elm, cancel, progress, assumed_vin=reported)
            if snapshot["aborted"] and not snapshot["cancelled"]:
                problems.append(f"uds pass failed: {snapshot['aborted']}")
        except (AdapterError, Elm327Error) as exc:
            problems.append(f"uds pass failed: {exc}")
    if cancel and cancel.is_set():
        problems.append("cancelled")

    if snapshot.get("vin_mismatch"):
        reported = snapshot["vin_mismatch"]["reported"]
    conflict = _vin_conflict(args, reported)
    vin = None if conflict else snapshot.get("vin") or normalize_vin(args.vin) or reported
    dump = capture.assemble_dump(snapshot=snapshot, generic=generic, adapter=adapter, vin=vin,
                                 aborted="; ".join(problems) or None)
    dump["vin_mismatch"] = {"entered": normalize_vin(args.vin), "reported": reported} \
        if conflict else None
    return dump


def cmd_dump(args: argparse.Namespace) -> None:
    """Dump everything readable and write it as JSON, XML and/or an HTML report."""
    _check_range(args)
    if args.no_generic and args.no_uds:
        fail("--no-generic and --no-uds together leave nothing to read.")
    out_dir = _dump_dir(args)
    with _scanning(args, "Reading the car") as (cancel, progress):
        dump = build_vehicle_dump(args, cancel, progress)
    cancelled = cancel.is_set()

    if dump["vin_mismatch"]:
        _drop_empty_dump(args, out_dir)
        _refuse_vin(args, dump["vin_mismatch"]["reported"])
    if dump["aborted"] and not dump["modules"] and dump["generic"].get("live") is None:
        # Nothing was read at all: an empty report would only look like a clean car.
        _drop_empty_dump(args, out_dir)
        if cancelled:
            fail("Interrupted before anything was read.", EXIT_INTERRUPTED)
        fail(f"Nothing could be read, so no report was written ({dump['aborted']}).")

    paths = write_dump(dump, out_dir, args.formats)
    vehicle, totals = dump["vehicle"], dump["totals"]
    args.discovered_vin = vehicle["vin"]
    store = _store(args)
    if store:
        if vehicle["vin"]:
            store.upsert_vehicle(vehicle["vin"], **{
                key: vehicle[key] for key in ("make", "model", "year", "profile_id",
                                              "powertrain")})
        store.add_generic_codes(_session(args), vehicle["vin"], dump["generic"]["dtcs"])

    if args.json:
        jdump({
            "formats": args.formats,
            "files": [str(path) for path in paths],
            "totals": totals,
            "aborted": dump["aborted"],
        })
    else:
        for path in paths:
            console.print(f"[green]wrote[/green] {escape(str(path))}")
        console.print(f"[dim]{totals['modules']} module(s), DTCs: {_count(totals['dtcs'])}, "
                      f"{totals['readings']} reading(s)[/dim]")
    _warn_unread(totals)
    if dump["aborted"]:
        # Artifacts were written, but the scan did not finish: signal it to scripts.
        err_console.print("[yellow]Partial dump — the scan did not finish: "
                          f"{escape(dump['aborted'])}[/yellow]")
        sys.exit(EXIT_INTERRUPTED if cancelled else EXIT_INCOMPLETE)


def _drop_empty_dump(args: argparse.Namespace, directory: Path) -> None:
    if not args.out:  # a folder the user named is left alone
        try:
            directory.rmdir()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# stored history
# --------------------------------------------------------------------------- #
def cmd_history(args: argparse.Namespace) -> None:
    """List stored vehicles and recent sessions."""
    store = _open_store(args)
    vehicles, sessions = store.vehicles(), store.sessions(limit=args.limit)
    if args.json:
        jdump({"vehicles": vehicles, "sessions": sessions})
    else:
        columns = ("vin", "make", "model", "year", "last_seen")
        if vehicles:
            _table("Vehicles", columns, [[row.get(c) for c in columns] for row in vehicles])
        columns = ("id", "started_at", "command", "status", "vin")
        _table("Recent sessions", columns, [[row.get(c) for c in columns] for row in sessions])
        console.print(f"[dim]Database: {escape(str(store.db_file))}[/dim]")
    store.close()


def cmd_show(args: argparse.Namespace) -> None:
    """Show everything stored for a VIN."""
    store = _open_store(args)
    known = store.vehicle(args.vin)
    summary = store.vehicle_summary(args.vin)
    store.close()
    if not known and not any(summary[key] for key in ("dtcs", "modules", "readings", "samples")):
        err_console.print(f"[yellow]No records for {args.vin}. `pacifica-obd vehicles` lists the "
                          "stored ones.[/yellow]")
        sys.exit(EXIT_NOTHING)
    if args.json:
        jdump(summary)
        return

    console.print(f"[bold]VIN:[/bold] {summary['vin']}")
    console.print(f"[dim]{len(summary['modules'])} module rows · {len(summary['dtcs'])} DTC rows"
                  f" · {len(summary['readings'])} readings[/dim]")
    for title, key, columns in (
        ("Stored DTCs", "dtcs",
         ("ts", "module", "code", "failure_type", "state", "status", "flags")),
        ("Stored readings", "readings",
         ("ts", "module", "did", "name", "value_ascii", "value_hex", "status")),
    ):
        _table(title, [column.removeprefix("value_") for column in columns],
               [[row.get(column) for column in columns] for row in summary[key]])


def cmd_vehicles(args: argparse.Namespace) -> None:
    """List vehicles we have records for."""
    store = _open_store(args)
    vehicles = store.vehicles()
    store.close()
    if args.json:
        jdump({"vehicles": vehicles})
    elif not vehicles:
        console.print("[yellow]No vehicles recorded yet.[/yellow]")
    else:
        columns = ("vin", "make", "model", "year", "profile_id", "powertrain", "last_seen")
        _table("Vehicles", columns, [[row.get(c) for c in columns] for row in vehicles])
        console.print(f"[dim]Database: {escape(str(store.db_file))}[/dim]")


def cmd_module_map(args: argparse.Namespace) -> None:
    """Show known module addresses (bundled dataset + optional external ECU DB)."""
    def _id3(value) -> str:
        if value is None:
            return ""
        return str(value).replace("0x", "").replace("0X", "").upper()

    data: dict = {"bundled": {}, "external": None}
    for row in pacifica_data.modules():
        bus = row.get("bus") or "?"
        data["bundled"].setdefault(bus, []).append(
            {
                "module": row.get("name"), "ecu": row.get("ecu"),
                "powertrain": row.get("powertrain"),
                "request": _id3(row.get("request")), "response": _id3(row.get("response")),
            }
        )
    for rows in data["bundled"].values():
        rows.sort(key=lambda item: (item["request"], str(item["module"])))

    db = EcuDatabase(path=args.ecu_db)
    try:
        if db.available:
            data["external"] = {
                "path": str(db.path),
                "modules": [
                    {"ecu": row["ecu"], "name": row["name"], "bus": row["bus"],
                     "request": _id3(None if row["request"] is None else "%03X" % row["request"]),
                     "response": _id3(None if row["response"] is None
                                      else "%03X" % row["response"])}
                    for row in db.pn_modules()
                ],
            }
        elif args.ecu_db:
            fail(f"Not a readable ECU database: {args.ecu_db}")
    finally:
        db.close()

    if args.json:
        jdump(data)
        return

    total = sum(len(rows) for rows in data["bundled"].values())
    console.print(f"[dim]Bundled dataset: {total} module(s)[/dim]")
    columns = ("module", "request", "response", "powertrain")
    for bus, rows in sorted(data["bundled"].items()):
        _table(f"Modules on {bus} ({len(rows)})", [c.capitalize() for c in columns],
               [[row[c] for c in columns] for row in rows])
    if data["external"]:
        columns = ("ecu", "name", "bus", "request", "response")
        _table(f"External ECU database — {data['external']['path']}",
               ("ECU", "Name", "Bus", "Request", "Response"),
               [[row[c] for c in columns] for row in data["external"]["modules"]])


# --------------------------------------------------------------------------- #
# interactive front ends
# --------------------------------------------------------------------------- #
def cmd_tui(args: argparse.Namespace) -> None:
    """Launch the interactive Textual UI."""
    try:
        from pacifica_obd.tui import run
    except ImportError as exc:  # pragma: no cover - depends on optional build
        fail(f"Interactive UI not available: {exc}", EXIT_NOTHING)
    run(port=args.port, no_log=args.no_log, db=args.db)


def cmd_web(args: argparse.Namespace) -> None:
    """Launch the local web UI (read-only unless --allow-writes).

    The web stack is an optional extra: the import is deliberately lazy and the
    call is wrapped, so this module (and the CLI/TUI) keeps working when FastAPI
    is not installed and the user gets a one-line install hint instead of a
    traceback.
    """
    try:
        from pacifica_obd.web.__main__ import run_server

        run_server(
            host=args.host,
            port=args.web_port,
            token=args.token,
            read_only=not args.allow_writes,
            demo=args.demo,
            open_browser=args.open,
            allow_remote=args.allow_remote,
            no_log=args.no_log,
            db=args.db,
            serial_port=args.port,
        )
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        err_console.print(f"[red]Web UI not available: {escape(str(exc))}[/red]")
        err_console.print(
            "Install the web extra, then re-run:\n"
            "  [bold]uv sync --extra web[/bold]\n"
            "  [bold]uv run --extra web pacifica-obd web[/bold]"
        )
        sys.exit(EXIT_NOTHING)
    except SystemExit as exc:
        if isinstance(exc.code, str):  # a refused combination of options
            fail(exc.code)
        raise


# --------------------------------------------------------------------------- #
# unlock, write and routine (UDS 0x27 / 0x2E / 0x31)
# --------------------------------------------------------------------------- #
_WRITE_WARNING = (
    "[bold red]WRITE OPERATION[/bold red] — this can change module configuration "
    "and is not reversible by this tool. The Security Gateway (SGW) on 2018+ "
    "vehicles will usually block it without a bypass. You accept the risk."
)

#: What a state-changing request's status means, for someone deciding what to do next.
_OUTCOME_TEXT = {
    "ok": "The module accepted it.",
    "no_response": "The module did not answer, so the outcome is unknown. Read it back before "
                   "trying again.",
    "not_sent": "The adapter rejected the command; nothing was sent to the car.",
    "wrong_responder": "A different module answered, so the outcome is unknown.",
    "unexpected": "The reply was not a confirmation, so the outcome is unknown.",
    "malformed": "The module's reply had no seed in it.",
    "key_error": "The key could not be computed; no key was sent.",
    "key_overflow": "The computed key has the wrong size; no key was sent.",
    "no_key_provider": "The provider gave no key for this seed; no key was sent.",
}
#: Refusals (NRC) after which another try makes things worse, or cannot help.
_NRC_ADVICE = {
    "33": "Add --unlock to unlock it first. On 2018 and newer cars the Security Gateway may "
          "be what refused.",
    "35": "Do not try more keys: too many wrong ones lock the module.",
    "36": "Stop here. Leave the ignition on for some minutes before any new attempt.",
    "37": "Stop here. Leave the ignition on for some minutes before any new attempt.",
}


def _outcome(result: dict) -> str:
    """One line on what happened to a write, routine, seed request or key."""
    if result.get("nrc") and result["status"] != "pending":
        text = f"The module refused: {result['nrc_text']} (code {result['nrc']})."
        return f"{text} {_NRC_ADVICE.get(result['nrc'], '')}".strip()
    return result.get("reason") or _OUTCOME_TEXT.get(result["status"], result["status"])


def _builtin_key_provider(args: argparse.Namespace):
    """The built-in key algorithm for --module/--ecu: ``(provider or None, info)``."""
    return fca_keys.resolve_builtin(
        "%03X" % args.module, args.level, ecu=args.ecu, device_id=args.device_id,
        variant_id=args.variant, supplier=args.supplier)


def _key_provider(args: argparse.Namespace):
    """``(provider or None, selector info or None)``; --provider wins."""
    if not args.provider:
        return _builtin_key_provider(args)
    try:
        return load_provider(args.provider), None
    except SeedKeyError as exc:
        fail(str(exc))


def _print_builtin_info(info: dict, out=console) -> None:
    """Print the built-in selector's choice, or why it refused."""
    if info["status"] == "resolved":
        ids = ", ".join(f"{k}={v}" for k, v in info["ids"].items()) or "none"
        out.print(f"algorithm: [cyan]{info['algorithm']}[/cyan] "
                  f"({info['module']} level 0x{info['level']:02X}; {ids})")
    else:
        out.print(f"[yellow]built-in selector {info['status']}: {escape(info['reason'])}[/yellow]")
        for cand in info["candidates"]:
            sels = ", ".join(f"{s['field']}={s['value']}" for s in cand["selectors"])
            out.print(f"  {cand['algorithm']}  ({sels})", style="dim", markup=False)
    if info.get("ignored_ids"):
        ids = ", ".join(f"{k}={v}" for k, v in info["ignored_ids"].items())
        out.print(f"[bold yellow]Not used for this choice: {escape(ids)}. If that does not "
                  "match your module, the algorithm may be wrong.[/bold yellow]")


def _prepare_key(args: argparse.Namespace):
    """Everything --unlock can refuse before the adapter is opened."""
    asks = not args.json and sys.stdin.isatty()
    if not asks and not args.confirm:
        fail("--unlock requires --confirm when nobody can answer a prompt (--json, or no "
             "terminal). A wrong key can lock the module.")
    provider, info = _key_provider(args)
    if provider is None:
        reason = ("Refusing --unlock: no single seed→key algorithm could be "
                  "chosen; a wrong key can lock the module.")
        if args.json:
            jdump({"module": "%03X" % args.module, "level": args.level,
                   "status": "refused", "reason": reason, "selector": info})
        else:
            _print_builtin_info(info, err_console)
        fail(reason)
    return provider, info, asks


def _unlock(args: argparse.Namespace, keeper: SessionKeeper, prepared) -> dict:
    """One seed, its key reviewed, then sent in the same session.

    Never asks for a second seed: some modules count each request as a failed attempt.
    """
    provider, info, asks = prepared
    # Held as long as the session is, so there is time to read and type.
    leases = SecurityLeaseStore(ttl_s=HOLD_LIMIT_S)
    target = {"bus": args.bus, "module": args.module, "level": args.level,
              "timeout_ms": args.timeout_ms}
    preview = prepare_unlock(keeper, leases, provider=provider, **target)
    token = preview.pop("token")
    if preview["status"] != "preview":
        return preview
    err_console.print(f"[yellow]{UNLOCK_NOTICE}[/yellow]")
    diag(args).print(f"seed: [yellow]{preview['seed']}[/yellow]   key: "
                     f"[yellow]{preview['key']}[/yellow]   will send: {preview['request']}")
    if info:
        _print_builtin_info(info, diag(args))
    if asks:
        with keeper.keep_alive():
            agreed = _typed(f"Type 'send' within {HOLD_LIMIT_S:.0f} s to send this key to module "
                            f"{preview['module']} (a wrong key can lock it): ", "send")
        if not agreed:
            fail("Not confirmed; no key was sent.")
    result = confirm_unlock(keeper, leases, token, **target)
    return {**result, "seed": preview["seed"]}


def _with_selector(result: dict, info: dict | None) -> dict:
    if info is not None:
        result["selector"] = {"status": info["status"], "ignored_ids": info.get("ignored_ids")}
        if info["status"] == "resolved":
            result["algorithm"] = info["algorithm"]
            result["ids"] = info["ids"]
    return result


def cmd_security(args: argparse.Namespace) -> None:
    """Read a UDS security seed (0x27); with --unlock, also send its key."""
    if args.explain:
        if args.provider:
            err_console.print("[dim]--provider overrides the built-in selector; "
                              "--explain describes only the built-in choice.[/dim]")
        _provider, info = _builtin_key_provider(args)
        if args.json:
            jdump(info)
        else:
            _print_builtin_info(info)
        return

    prepared = _prepare_key(args) if args.unlock else None
    info = prepared[1] if prepared else _key_provider(args)[1]
    with open_elm(args) as elm:
        keeper = SessionKeeper(elm)
        if prepared:
            result = _unlock(args, keeper, prepared)
        else:
            session = keeper.open(args.bus, args.module, timeout_ms=args.timeout_ms)
            result = security_access(keeper, args.level, wait=read_wait(args.timeout_ms),
                                     expect_header=session.response_id)
            result["module"] = session.request_id
    _with_selector(result, info)
    dry_run = not args.unlock and result["status"] == "no_key_provider"
    if args.json:
        jdump(result)
    else:
        console.print(f"[bold]Module {result['module']} · 0x27 level {args.level:02X}[/bold] -> "
                      f"{result['status']}")
        if result.get("seed") and not args.unlock:
            console.print(f"seed: [yellow]{result['seed']}[/yellow]")
        if dry_run:
            if info:
                _print_builtin_info(info)
            console.print("[dim]Seed only; the module is still locked. --unlock asks for its own "
                          "seed, shows the key and waits for you to confirm it. Some modules "
                          "count every seed request, so do not repeat this needlessly "
                          "(--explain needs no seed).[/dim]")
        elif result["unlocked"]:
            console.print("[green]Security access granted.[/green] It ends with this command: "
                          "use --unlock on write-did or routine to change something.")
        else:
            console.print(f"[red]{escape(_outcome(result))}[/red]")
    if not result["unlocked"] and not dry_run:
        sys.exit(EXIT_INCOMPLETE)


def _note(args: argparse.Namespace, kind: str, status: str, **detail) -> bool:
    """Log one guarded request; False if logging is on and the entry was lost."""
    if not _store(args):
        return not args.log_failed
    return _store(args).event(_session(args), kind, "%03X" % args.module,
                              {"bus": args.bus, "status": status, **detail}) is not None


def _guarded(args: argparse.Namespace, action: str, preview, execute, params: dict) -> None:
    """Review one state-changing request, confirm it and send it once.

    With --unlock the module is unlocked first, in the same session. ``preview`` and
    ``execute`` are the pair from :mod:`pacifica_obd.guarded`.
    """
    asks = not args.confirm and not args.json and sys.stdin.isatty()
    if not args.confirm and not asks:
        fail(f"Refusing to {action} without --confirm.")
    if args.log_failed:
        raise AdapterError(guarded.NOT_SAVED)
    prepared = _prepare_key(args) if args.unlock else None
    err_console.print(_WRITE_WARNING)
    params = {"bus": args.bus, "module": args.module, "timeout_ms": args.timeout_ms, **params}
    unlock = None
    with open_elm(args) as elm:
        keeper = SessionKeeper(elm)
        if prepared:
            unlock = _with_selector(_unlock(args, keeper, prepared), prepared[1])
        if unlock and not unlock["unlocked"]:
            result = {"status": "not_sent", "module": unlock["module"],
                      "reason": f"The module was not unlocked, so nothing was changed. "
                                f"{_outcome(unlock)}"}
        else:
            result = _review_and_send(args, action, keeper, preview, execute, params, asks)
    if unlock:
        result["unlock"] = unlock
    if args.json:
        jdump(result)
    else:
        console.print(f"[bold]{action[:1].upper() + action[1:]} on {result['module']}[/bold] -> "
                      f"{result['status']}")
        colour = "green" if result["status"] == "ok" else "red"
        console.print(f"[{colour}]{escape(_outcome(result))}[/{colour}]")
    if result["status"] != "ok":
        sys.exit(EXIT_INCOMPLETE)


def _review_and_send(args: argparse.Namespace, action: str, keeper: SessionKeeper, preview,
                     execute, params: dict, asks: bool) -> dict:
    try:
        seen = preview(keeper, **params)
    except (AdapterError, Elm327Error) as exc:
        _note(args, "write-preview", "refused", reason=str(exc))
        raise
    confirmed = guarded.confirmation()
    if not _note(args, "write-preview", "previewed", request=seen["request"],
                 current=seen["current"]):
        raise AdapterError(guarded.NOT_SAVED)
    params["expected_level"] = seen["unlocked_level"]
    if seen["current"] is not None:
        diag(args).print(f"current value: [yellow]{seen['current']}[/yellow]   (keep this: it is "
                         "what to write back)")
        params["expected_current"] = seen["current"]
    diag(args).print(f"will send: [yellow]{seen['request']}[/yellow] to module "
                     f"{escape(_module_label(seen['module']))} on {args.bus}")
    if asks:
        with keeper.keep_alive():
            limit = HOLD_LIMIT_S if seen["unlocked_level"] is not None else guarded.CONFIRM_TTL_S
            agreed = _typed(f"Type the module ID {seen['module']} within {limit:.0f} s to "
                            f"{action}: ", seen["module"])
        if not agreed:
            _note(args, args.command, "not_confirmed", request=seen["request"])
            fail("Not confirmed; nothing was changed.")
    sending = False

    def authorize() -> None:
        nonlocal sending
        confirmed()
        sending = True

    try:
        result = execute(keeper, authorize=authorize, **params)
    except (Exception, KeyboardInterrupt) as exc:
        _note(args, args.command, "unknown" if sending else "not_sent",
              request=seen["request"], reason=str(exc) or "interrupted")
        if sending and isinstance(exc, KeyboardInterrupt):
            fail("Interrupted after the request was sent, so the outcome is unknown: do not "
                 "repeat it. Read the value back first.", EXIT_INTERRUPTED)
        raise
    _note(args, args.command, result["status"], request=seen["request"],
          current=seen["current"], nrc=result.get("nrc"), reason=result.get("reason"))
    return result


def cmd_write_did(args: argparse.Namespace) -> None:
    """Write a Data Identifier (UDS 0x2E). Guarded and experimental."""
    if not args.data:
        fail("--data must be non-empty, even-length hex.")
    _guarded(args, f"write DID {args.did:04X}", guarded.preview_write_did,
             guarded.execute_write_did, {"did": args.did, "data": args.data})


def cmd_routine(args: argparse.Namespace) -> None:
    """Run a UDS routine (0x31, e.g. activations/calibrations). Guarded/experimental."""
    _guarded(args, f"run routine {args.rid:04X}", guarded.preview_routine,
             guarded.execute_routine, {"rid": args.rid, "sub": args.sub, "data": args.data})


def cmd_seedkey_brute(args: argparse.Namespace) -> None:
    """Recover a short per-ECU secret from observed (seed,key) pairs + an algorithm."""
    try:
        algorithm = load_algorithm(args.algorithm)
        pairs = parse_pairs(",".join(args.pair), width=args.width)
        matches = find_secrets(algorithm, pairs, width=args.width)
    except SeedKeyError as exc:
        fail(str(exc))

    candidates = ["%0*X" % (args.width * 2, match) for match in matches]
    if args.json:
        jdump({
            "width": args.width,
            "pairs": [{"seed": "%X" % seed, "key": "%X" % key} for seed, key in pairs],
            "candidates": candidates,
        })
    elif not matches:
        console.print("[yellow]No secret consistent with those pairs.[/yellow]")
    elif len(matches) > 1:
        console.print("[yellow]Ambiguous: multiple secrets fit; supply more pairs.[/yellow]")
    else:
        console.print(f"[green]Recovered {args.width}-byte secret:[/green] {candidates[0]}")
    if len(matches) != 1:
        sys.exit(EXIT_NOTHING if not matches else EXIT_INCOMPLETE)


# --------------------------------------------------------------------------- #
# argparse plumbing
# --------------------------------------------------------------------------- #
def _add_global_options(parser: argparse.ArgumentParser, *, repeat: bool = False,
                        port_flag: str = "--port") -> None:
    """The global options, accepted before and (``repeat``) after the subcommand.

    The repeated ones have no default, so they cannot undo a value given earlier.
    """
    group = parser.add_argument_group("global options") if repeat else parser

    def add(*flags, default=None, **kwargs):
        group.add_argument(*flags, default=argparse.SUPPRESS if repeat else default, **kwargs)

    add(port_flag, dest="port", metavar="PATH", help="serial device (default: auto-detect)")
    add("--baud", type=_positive_int, metavar="N", default=DEFAULT_BAUD,
        help="host baud (default 115200)")
    add("--timeout", type=_positive_interval, metavar="SECONDS", default=1.0,
        help="per-query timeout (default 1.0)")
    add("--check-voltage", action="store_true", default=False,
        help="verify battery voltage during init (leave off when bench-testing)")
    add("--json", action="store_true", default=False, help="emit machine-readable JSON")
    add("--db", metavar="PATH", help="SQLite database path (default: XDG data dir)")
    add("--no-log", action="store_true", default=False, help="do not persist this run")


def _add_bus(parser, *, both: bool = False, default: str = "can-c") -> None:
    parser.add_argument(
        "--bus", choices=["can-c", "can-ihs", *(["both"] if both else [])], default=default,
        help="can-c = HS 500k (pins 6/14); can-ihs = MS 125k (pins 3/11); "
             f"default {default}")
    parser.add_argument("--timeout-ms", type=_timeout_ms, default=100, metavar="MS",
                        help="per-request timeout (STPTO, default 100)")


def _add_range(parser, module_help: str | None = None) -> None:
    if module_help:
        parser.add_argument("--module", type=_can_id, metavar="ID", help=module_help)
    parser.add_argument("--start", type=_can_id, default=0x700, metavar="ID",
                        help="first request ID, hex (default 700; the default range also tries "
                             "the known modules outside it, such as 620)")
    parser.add_argument("--end", type=_can_id, default=0x7FF, metavar="ID",
                        help="last request ID, hex (default 7FF)")


def _add_vin(parser) -> None:
    parser.add_argument("--vin", type=_vin_arg,
                        help="store the results under this VIN; stops if the car reports another")
    parser.add_argument("--allow-vin-mismatch", action="store_true",
                        help="keep the --vin you gave even if the car reports a different one")


def _add_key_options(parser) -> None:
    parser.add_argument("--level", type=_level, default=1, metavar="N",
                        help="security level, an odd number (default 1)")
    parser.add_argument("--provider", metavar="FILE",
                        help="Python file exposing key_for(seed, **ctx) -> int")
    parser.add_argument("--ecu", metavar="NAME",
                        help="ECU name for the built-in selector (default: from --module)")
    parser.add_argument("--device-id", type=_number, metavar="N",
                        help="ECU device id for the built-in selector")
    parser.add_argument("--variant", type=_number, metavar="N",
                        help="ECU variant id for the built-in selector (0x.. ok)")
    parser.add_argument("--supplier", metavar="CODE",
                        help="supplier/isocode for the built-in selector, e.g. 00C6")


def _add_unlock_option(parser) -> None:
    parser.add_argument("--unlock", action="store_true",
                        help="unlock the module first, in the same session (experimental: not "
                             "yet verified on a vehicle)")
    _add_key_options(parser)


def build_parser() -> argparse.ArgumentParser:
    raw_text = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="pacifica-obd",
        description="OBD-II toolkit for the 2021 Chrysler Pacifica via a vLinker FS adapter.",
        epilog=EXIT_CODES, formatter_class=raw_text, allow_abbrev=False,
    )
    _add_global_options(parser)

    # allow_abbrev: `--conf` must not count as `--confirm`.
    sub = parser.add_subparsers(
        dest="command", required=True, metavar="COMMAND",
        parser_class=partial(argparse.ArgumentParser, epilog=EXIT_CODES,
                             formatter_class=raw_text, allow_abbrev=False))

    def command(name: str, func, text: str) -> argparse.ArgumentParser:
        added = sub.add_parser(name, help=text, description=text[:1].upper() + text[1:])
        added.set_defaults(func=func)
        return added

    command("ports", cmd_ports, "list candidate serial ports")
    command("info", cmd_info, "adapter + vehicle info")
    command("vin", cmd_vin, "read the VIN")

    p_dtc = command("dtc", cmd_dtc, "read (optionally clear) trouble codes")
    p_dtc.add_argument("--clear", action="store_true", help="clear codes after reading")
    p_dtc.add_argument("--force", action="store_true",
                       help="skip the confirmation prompt (never the checks before clearing)")

    command("live", cmd_live, "dump current value of all supported PIDs")

    p_watch = command("watch", cmd_watch, "live-poll PIDs")
    p_watch.add_argument("--pids", help="comma-separated PID names (e.g. RPM,SPEED)")
    p_watch.add_argument("--interval", type=_positive_interval, default=0.5, metavar="SECONDS",
                         help="time between polls (default 0.5)")
    p_watch.add_argument("--csv", metavar="PATH", help="log every sample to a CSV file")

    command("readiness", cmd_readiness, "readiness / I-M monitors (pre-emissions-test)")
    command("freeze", cmd_freeze, "show the freeze-frame snapshot behind a DTC")
    command("scan", cmd_scan, "one-shot VIN + DTC + PID summary")

    p_raw = command("raw", cmd_raw, "send raw AT/OBD/UDS commands to the adapter")
    p_raw.add_argument("commands", nargs="+", help="commands, e.g. ATI 22F190")
    p_raw.add_argument("--header", type=_checked(raw_guard.parse_header), metavar="ID",
                       help="address this module first (ATSH, plus its known reply address), "
                            "e.g. 7E0")
    p_raw.add_argument("--protocol", type=_checked(raw_guard.parse_protocol), metavar="N",
                       help="try protocol first (ATTP, non-saving), e.g. 6 for CAN 11/500")
    p_raw.add_argument("--headers", action="store_true", help="show response headers (ATH1)")
    p_raw.add_argument("--no-auto-format", action="store_true",
                       help="ATCAF0, raw CAN without ISO-TP (needs --force)")
    p_raw.add_argument("--no-flow-control", action="store_true", help="ATCFC0 (needs --force)")
    p_raw.add_argument("--allow-long", action="store_true",
                       help="ATAL (allow >7-byte messages)")
    p_raw.add_argument("--confirm", action="store_true",
                       help="allow the guard's confirm tier (unknown/advanced commands)")
    p_raw.add_argument("--force", action="store_true",
                       help="allow the guard's deny tier (writes, clears, framing changes)")

    p_modules = command("modules", cmd_modules, "discover UDS modules on a CAN bus")
    _add_bus(p_modules)
    _add_range(p_modules)
    p_modules.add_argument("--session", type=_hex_request, default="1003", metavar="HEX",
                           help="first probe request; reads only (default 1003)")
    p_modules.add_argument("--identify", action="store_true",
                           help="also read VIN/part number (22F190 / 22F187)")
    # Accepted for old scripts. It used to allow non-read probes, which are now refused.
    p_modules.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    _add_vin(p_modules)

    p_dtc_all = command("dtc-all", cmd_dtc_all,
                        "read DTCs from every responding module (UDS 0x19)")
    _add_bus(p_dtc_all, both=True)
    _add_range(p_dtc_all, "query one request ID (e.g. 7E0) instead of scanning")
    p_dtc_all.add_argument("--all", action="store_true",
                           help="also list codes the modules never tested")
    _add_vin(p_dtc_all)

    p_read_did = command("read-did", cmd_read_did,
                         "read Data Identifiers (UDS 0x22) from a module")
    p_read_did.add_argument("dids", nargs="+", type=_did, help="DIDs, e.g. F190 F187")
    p_read_did.add_argument("--module", type=_can_id, required=True, metavar="ID",
                            help="request ID, e.g. 7E0")
    _add_bus(p_read_did)
    _add_vin(p_read_did)

    p_sweep = command("did-sweep", cmd_did_sweep,
                      "sweep a DID range on a module and classify replies (reads only)")
    p_sweep.add_argument("--module", type=_can_id, required=True, metavar="ID",
                         help="request ID, e.g. 7E7")
    _add_bus(p_sweep)
    p_sweep.add_argument("--start", type=_did, default=0xF100, metavar="DID",
                         help="first DID (default F100)")
    p_sweep.add_argument("--end", type=_did, default=0xF1FF, metavar="DID",
                         help="last DID (default F1FF)")
    p_sweep.add_argument("--step", type=_positive_int, default=1, metavar="N",
                         help="stride between DIDs (default 1)")
    p_sweep.add_argument("--max-reads", type=_positive_int, default=None, metavar="N",
                         help="cap on the number of reads (default 512, absolute max 4096)")
    p_sweep.add_argument("--save-preset", metavar="PATH", default=None,
                         help="write a battery preset JSON from the best candidates")
    p_sweep.add_argument("--vin", type=_vin_arg, help="record this run under this VIN")

    p_module_info = command("module-info", cmd_module_info,
                            "read a module's identification block (F186..F191)")
    _add_bus(p_module_info, both=True)
    _add_range(p_module_info, "one request ID; omit to scan the range")
    _add_vin(p_module_info)

    p_capture = command("capture", cmd_capture, "full snapshot: modules + DTCs + ID block, stored")
    _add_bus(p_capture, both=True)
    _add_range(p_capture)
    _add_vin(p_capture)

    p_dump = command("dump", cmd_dump, "dump everything readable to json/xml/html")
    _add_bus(p_dump, both=True, default="both")
    _add_range(p_dump)
    p_dump.add_argument("--formats", type=_checked(check_formats), default="json,xml,html",
                        metavar="LIST", help="comma list: json,xml,html (default: all)")
    p_dump.add_argument("--out", metavar="DIR",
                        help="output dir (default: data dir / dumps / <timestamp>)")
    p_dump.add_argument("--no-generic", action="store_true", help="skip the generic OBD-II pass")
    p_dump.add_argument("--no-uds", action="store_true", help="skip the UDS module pass")
    _add_vin(p_dump)

    p_monitor = command("monitor", cmd_monitor, "poll UDS DIDs on modules and store samples")
    _add_bus(p_monitor)
    _add_range(p_monitor, "one request ID; omit to scan")
    p_monitor.add_argument("--did", dest="dids", type=_did, nargs="+", action="append",
                           required=True, metavar="DID",
                           help="DID(s) to poll (repeatable), e.g. --did F190 F187")
    p_monitor.add_argument("--interval", type=_positive_interval, default=1.0, metavar="SECONDS",
                           help="time between polls (default 1.0)")
    p_monitor.add_argument("--vin", type=_vin_arg, help="store the samples under this VIN")

    p_history = command("history", cmd_history, "show stored vehicles and sessions")
    p_history.add_argument("--limit", type=_positive_int, default=25, metavar="N",
                           help="max sessions to list (default 25)")
    command("vehicles", cmd_vehicles, "list vehicles with stored records")
    p_show = command("show", cmd_show, "show everything stored for a VIN")
    p_show.add_argument("--vin", type=_vin_arg, required=True,
                        help="vehicle identification number")

    p_map = command("module-map", cmd_module_map, "show known module addresses (read-only)")
    p_map.add_argument("--ecu-db", metavar="PATH",
                       help="path to an optional external ECU database")

    p_sec = command("security", cmd_security, "request a UDS 0x27 security seed from a module")
    p_sec.add_argument("--module", type=_can_id, required=True, metavar="ID",
                       help="request ID, e.g. 7E0")
    _add_bus(p_sec)
    _add_key_options(p_sec)
    p_sec.add_argument("--explain", action="store_true",
                       help="print the built-in selector choice and exit (no adapter)")
    p_sec.add_argument("--unlock", action="store_true",
                       help="also send the key, after showing it and asking (experimental)")
    p_sec.add_argument("--confirm", action="store_true",
                       help="with --unlock: send without asking, when there is no terminal to "
                            "ask on or with --json")

    p_sk = command("seedkey-brute", cmd_seedkey_brute,
                   "recover a short per-ECU secret from seed/key pairs")
    p_sk.add_argument("--pair", action="append", required=True,
                      help="SEED:KEY in hex (repeatable)")
    p_sk.add_argument("--algorithm", required=True, metavar="FILE",
                      help="Python file exposing algorithm(seed, secret) -> key")
    p_sk.add_argument("--width", type=_width, default=2,
                      help="secret width in bytes, 1..4 (default 2)")

    p_wd = command("write-did", cmd_write_did, "write a DID, UDS 0x2E (guarded/experimental)")
    p_wd.add_argument("--module", type=_can_id, required=True, metavar="ID",
                      help="request ID, e.g. 742")
    p_wd.add_argument("--did", type=_did, required=True, metavar="DID",
                      help="identifier to write (4 hex)")
    p_wd.add_argument("--data", type=_hex_data, required=True, metavar="HEX",
                      help="hex payload, e.g. 01")
    p_wd.add_argument("--confirm", action="store_true",
                      help="send without asking; required with --json or without a terminal")
    _add_bus(p_wd)
    _add_unlock_option(p_wd)

    p_rt = command("routine", cmd_routine, "run a UDS routine, 0x31 (guarded/experimental)")
    p_rt.add_argument("--module", type=_can_id, required=True, metavar="ID",
                      help="request ID, e.g. 742")
    p_rt.add_argument("--rid", type=_did, required=True, metavar="RID",
                      help="routine identifier (4 hex)")
    p_rt.add_argument("--sub", type=int, default=1, choices=[1, 2, 3],
                      help="1 start, 2 stop, 3 results")
    p_rt.add_argument("--data", type=_hex_data, default="", metavar="HEX",
                      help="hex payload (optional)")
    p_rt.add_argument("--confirm", action="store_true",
                      help="send without asking; required with --json or without a terminal")
    _add_bus(p_rt)
    _add_unlock_option(p_rt)

    command("tui", cmd_tui, "launch the interactive Textual UI")

    p_web = command("web", cmd_web, "launch the local web UI (needs the [web] extra)")
    p_web.add_argument("--host", default="127.0.0.1",
                       help="bind address (default 127.0.0.1; never 0.0.0.0 without "
                            "--allow-remote)")
    p_web.add_argument("--port", dest="web_port", type=_tcp_port, default=8765, metavar="N",
                       help="TCP port (default 8765)")
    p_web.add_argument("--token", nargs="?", const=True, default=None,
                       help="require a bearer token; bare --token generates and prints one")
    p_web.add_argument("--demo", action="store_true",
                       help="synthetic adapter + seeded DB (no car needed)")
    p_web.add_argument("--open", action="store_true", help="open the UI in a browser")
    p_web.add_argument("--allow-remote", action="store_true",
                       help="allow a non-loopback bind (requires --token)")
    writes = p_web.add_mutually_exclusive_group()
    writes.add_argument("--read-only", action="store_true",
                        help="no write routes at all (this is the default)")
    writes.add_argument("--allow-writes", action="store_true",
                        help="enable the guarded write surface (0x27 / 2E / 31)")

    for name, added in sub.choices.items():
        # `web --port` has always meant the TCP port.
        _add_global_options(added, repeat=True,
                            port_flag="--serial-port" if name == "web" else "--port")
    return parser


#: Arguments never written to the session log: secrets, and what only this process uses.
_NOT_LOGGED = {"func", "store", "token", "pair"}


def _run(args: argparse.Namespace) -> None:
    """Run the command; expected failures become one line on stderr and an exit code."""
    try:
        args.func(args)
        sys.stdout.flush()
    except BrokenPipeError:  # `... | head` closed our output
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(EXIT_INCOMPLETE)
    except (AdapterError, Elm327Error, OSError) as exc:
        message = str(exc)
        if "no serial port" in message:
            message = ("No adapter found. Plug it in and check `pacifica-obd ports`, or pass "
                       "--port PATH.")
        fail(message)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    # The demo keeps its own data; it must leave no trace in the user's.
    keeps_no_record = args.command in ("history", "show", "vehicles") \
        or getattr(args, "demo", False)
    store = None
    args.log_failed = False
    if logging_enabled(flag_disabled=args.no_log) and not keeps_no_record:
        store = Store(db_file=args.db or None)
        if not store.available:
            diag(args).print("[yellow]Warning: could not open the log database; continuing "
                             "without persistence.[/yellow]")
            store = None
            args.log_failed = True
    args.store = store
    args.discovered_vin = normalize_vin(getattr(args, "vin", None))
    args.discovered_powertrain = None
    args.session_id = None
    if store is not None:
        logged = {key: value for key, value in vars(args).items() if key not in _NOT_LOGGED}
        args.session_id = store.start_session(args.command, logged, args.port)

    status = "ok"
    try:
        _run(args)
    except SystemExit as exc:
        status = "interrupted" if exc.code == EXIT_INTERRUPTED else f"exit {exc.code or 0}"
        raise
    except KeyboardInterrupt:
        status = "interrupted"
        fail("Interrupted.", EXIT_INTERRUPTED)
    except Exception:
        status = "error"
        raise
    finally:
        if store is not None:
            vin = args.discovered_vin
            if vin:
                store.upsert_vehicle(vin, year=year_from_vin(vin),
                                     powertrain=args.discovered_powertrain)
            store.finish_session(args.session_id, status, vin)
            store.close()


if __name__ == "__main__":
    main()
