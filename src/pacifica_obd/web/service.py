"""What the web routes (and the assistant's tools) call to read and write.

The logic lives in the core modules shared with the CLI and the TUI
(:mod:`~pacifica_obd.capture`, :mod:`~pacifica_obd.obd_generic`,
:mod:`~pacifica_obd.diag_session`). What is left here is the input validation for
text that arrives over HTTP, the result shapes the browser expects, the bounded DID
sweep, and the two guarded writes. No printing, no argparse, no FastAPI.
"""

from __future__ import annotations

import re
import threading
from typing import Callable, Iterable

from pacifica_obd import capture, didsweep, obd_generic, pacifica_data
from pacifica_obd.adapter import AdapterError, configure_bus
from pacifica_obd.diag_session import Session, SessionKeeper
from pacifica_obd.obd_generic import jsonable
from pacifica_obd.obd_guard import command_text, is_read_only_command
from pacifica_obd.uds import (
    BUS_PROTOCOL,
    MAX_PAYLOAD_BYTES,
    read_did,
    read_wait,
    routine_control,
    write_did,
)

__all__ = [
    "read_wait", "jsonable", "command_text", "is_read_only_command",
    "parse_can_id", "parse_did", "parse_hex_request", "parse_hex_payload", "parse_timeout_ms",
    "discover_modules", "read_module_dtcs", "read_dids", "module_info", "sweep_dids",
    "obd_dtcs", "obd_live", "obd_live_rows", "obd_pids", "obd_readiness", "obd_freeze",
    "obd_info", "obd_vin", "require_link",
    "uds_vin", "dtc_description", "OperationCancelled",
    "preview_write_did", "preview_routine", "execute_write_did", "execute_routine",
]

Cancel = threading.Event | None
Progress = Callable[[dict], None] | None


# --------------------------------------------------------------------------- #
# validation (mirrors the CLI's argparse types exactly)
# --------------------------------------------------------------------------- #
def parse_can_id(text) -> int:
    """An 11-bit hex CAN ID (mirrors ``cli._can_id``).

    A JSON number is read as its digits: ``744`` means module 744, as people write it.
    """
    try:
        value = int(str(text), 16)
    except (TypeError, ValueError):
        raise ValueError(f"not a hex CAN ID: {text!r}")
    if not 0 <= value <= 0x7FF:
        raise ValueError(f"CAN ID out of 11-bit range: {text!r}")
    return value


def parse_hex_request(text) -> str:
    """An uppercase, even-length hex service request (mirrors ``cli._hex_request``)."""
    value = str(text).upper()
    if len(value) < 2 or len(value) % 2 or not re.fullmatch(r"[0-9A-F]+", value):
        raise ValueError(f"not a hex request: {text!r}")
    return value


def parse_timeout_ms(text) -> int:
    """A per-request timeout in ms, 1..65535 (mirrors ``cli._timeout_ms``)."""
    try:
        value = int(str(text))
    except (TypeError, ValueError):
        raise ValueError(f"not an integer: {text!r}")
    if not 1 <= value <= 65535:
        raise ValueError("timeout must be 1..65535 ms")
    return value


#: Room for data after the longest request header here (``31 <sub> <routine>``).
MAX_DATA_BYTES = MAX_PAYLOAD_BYTES - 4


def parse_hex_payload(text, *, allow_empty: bool = False) -> str:
    """Uppercase, even-length data bytes that fit in one ISO-TP message."""
    value = str(text or "").strip().upper().removeprefix("0X")
    if not value:
        if allow_empty:
            return ""
        raise ValueError("data must be non-empty even-length hex")
    if len(value) % 2 or not re.fullmatch(r"[0-9A-F]+", value):
        raise ValueError(f"not an even-length hex payload: {text!r}")
    if len(value) // 2 > MAX_DATA_BYTES:
        raise ValueError(f"at most {MAX_DATA_BYTES} data bytes fit in one request")
    return value


def parse_did(text) -> int:
    """A 4-hex data identifier, optional ``0x`` (mirrors ``cli._did``)."""
    value = str(text).upper().removeprefix("0X")
    if not re.fullmatch(r"[0-9A-F]{4}", value):
        raise ValueError(f"not a 4-hex DID: {text!r}")
    return int(value, 16)


def _request_id(module) -> str:
    """``"7E0"`` for an ID given as a number or as hex text."""
    return "%03X" % (module if isinstance(module, int) else parse_can_id(module))


def _cancelled(cancel: Cancel) -> bool:
    return cancel is not None and cancel.is_set()


class OperationCancelled(RuntimeError):
    """The client went away (or the job timed out) before anything was sent."""


def ensure_live(cancel: Cancel) -> None:
    """Refuse to *begin* an irreversible step once the job is cancelled.

    A job cancelled while blocked in session setup would otherwise still reach
    ``2E``/``31``/``27 <key>`` after its HTTP response timed out. Checked
    immediately before the transmit, not only at the start.
    """
    if _cancelled(cancel):
        raise OperationCancelled("cancelled before the operation was sent")


# --------------------------------------------------------------------------- #
# UDS reads
# --------------------------------------------------------------------------- #
def _named(rows: list[dict]) -> list[dict]:
    """Add each module's plain name, so no screen has to show only an address."""
    for row in rows:
        entry = pacifica_data.module_row(row["request_id"]) or {}
        row["name"] = entry.get("name")
    return rows


def discover_modules(adapter, *, bus: str = "can-c", start: int = capture.SCAN_START,
                     end: int = capture.SCAN_END, timeout_ms: int = 100, identify: bool = False,
                     cancel: Cancel = None, progress: Progress = None) -> dict:
    """Every module that answers; with ``identify`` also its VIN and part number."""
    result = capture.discover(adapter, bus=bus, start=start, end=end, timeout_ms=timeout_ms,
                              cancel=cancel, progress=progress)
    if identify:
        wait, selected = read_wait(timeout_ms), None
        for entry in result["modules"]:
            if _cancelled(cancel):
                result["cancelled"] = True
                break
            if entry["bus"] != selected:
                selected = entry["bus"]
                configure_bus(adapter, selected, timeout_ms)
            expected = capture.open_module(adapter, entry["request_id"], wait=wait)
            for did, key in ((0xF190, "vin"), (0xF187, "part_number")):
                text = read_did(adapter, did, wait, expect_header=expected).get("ascii")
                if text:
                    entry[key] = text
    _named(result["modules"])
    return {"bus": bus, "protocol": BUS_PROTOCOL.get(bus),
            "range": ["%03X" % start, "%03X" % end], **result}


def read_module_dtcs(adapter, *, bus: str = "can-c", start: int = capture.SCAN_START,
                     end: int = capture.SCAN_END, module=None, timeout_ms: int = 100,
                     cancel: Cancel = None, progress: Progress = None) -> dict:
    """Trouble codes of one module or of all of them (:func:`capture.scan_codes`)."""
    result = capture.scan_codes(
        adapter, bus=bus, start=start, end=end, timeout_ms=timeout_ms, cancel=cancel,
        module=None if module is None else _request_id(module), progress=progress)
    _named(result["modules"])
    return result


def read_dids(adapter, *, bus: str = "can-c", module, dids: Iterable[int],
              timeout_ms: int = 100, cancel: Cancel = None) -> dict:
    """Read Data Identifiers (``22``) from one module."""
    rid, wait = _request_id(module), read_wait(timeout_ms)
    configure_bus(adapter, bus, timeout_ms)
    expected = capture.open_module(adapter, rid, wait=wait)
    records: list[dict] = []
    for did in dids:
        if _cancelled(cancel):
            break
        records.append({**read_did(adapter, int(did), wait, expect_header=expected),
                        "module": rid, "bus": bus})
    return {"module": rid, "bus": bus, "dids": records, "vin": capture.vin_of(records),
            "cancelled": _cancelled(cancel)}


def module_info(adapter, *, bus: str = "can-c", module=None, start: int = capture.SCAN_START,
                end: int = capture.SCAN_END, timeout_ms: int = 100, cancel: Cancel = None,
                progress: Progress = None) -> dict:
    """The identification block (F1xx) of one module or of all of them."""
    return capture.scan_identification(
        adapter, bus=bus, start=start, end=end, timeout_ms=timeout_ms, cancel=cancel,
        module=None if module is None else _request_id(module), progress=progress)


def uds_vin(adapter, *, bus: str = "both", timeout_ms: int = 100,
            cancel: Cancel = None) -> str | None:
    return capture.read_uds_vin(adapter, bus=bus, timeout_ms=timeout_ms, cancel=cancel)


def sweep_dids(
    adapter,
    *,
    bus: str = "can-c",
    module,
    start: int,
    end: int,
    step: int = 1,
    max_reads: int | None = None,
    timeout_ms: int = 100,
    cancel: Cancel = None,
    progress: Progress = None,
) -> dict:
    """Plan and run a bounded DID sweep (``10 03`` then ``22 <DID>``) on one module.

    Reads only, and structurally so: the plan is validated and every command it
    will put on the wire is checked against :mod:`pacifica_obd.raw_guard` before
    the port is addressed, so no write service can be sent however the caller
    calls this. The plan is built by :func:`pacifica_obd.didsweep.plan` (bounded,
    deterministic) and each 0x22 reply is classified by
    :func:`pacifica_obd.didsweep.classify`. Returns plain JSON-able dicts; the
    caller (CLI or route) renders them.
    """
    sweep = didsweep.plan(start, end, step=step, max_reads=max_reads)
    # Refuse anything that is not a read service *before* touching the adapter.
    didsweep.assert_read_only(didsweep.session_commands(sweep))

    rid = _request_id(module)

    def _stopped() -> dict:
        return {
            "module": rid, "bus": bus, "plan": sweep.as_dict(), "dids": [],
            "answered": 0,
            "candidates": {"best": {}, "all": []},
            "preset": didsweep.preset_suggestion({"best": {}}, module=rid,
                                                 soc_module=rid, bus=bus),
            "cancelled": True,
        }

    # A job cancelled before it starts must not put *any* command on the bus —
    # not even the session control.
    if _cancelled(cancel):
        return _stopped()

    wait = read_wait(timeout_ms)
    configure_bus(adapter, bus, timeout_ms)
    expected = capture.open_module(adapter, rid, wait=wait)

    records: list[dict] = []
    total = sweep.count
    for index, did in enumerate(sweep.dids):
        if _cancelled(cancel):
            break
        record = read_did(adapter, did, wait, expect_header=expected)
        verdict = None
        if record.get("status") == "ok":
            # ``hex`` is already the data after ``62 <DID>``; do not ask the
            # classifier to strip a full reply (it could eat real data bytes).
            verdict = didsweep.classify(record.get("hex"))
        entry = {
            "did": "%04X" % did,
            "status": record.get("status"),
            "hex": record.get("hex"),
            "ascii": record.get("ascii"),
            "raw": record.get("raw"),
        }
        records.append({**entry, "verdict": verdict})
        if progress is not None:
            progress({"kind": "did", "did": entry["did"], "index": index + 1, "total": total,
                      "status": entry["status"], "inferred": verdict.kind if verdict else None})

    found = didsweep.candidates([{"did": record["did"], "verdict": record["verdict"]}
                                 for record in records])
    suggestion = didsweep.preset_suggestion(found, module=rid, soc_module=rid, bus=bus)
    dids = [
        {**{key: value for key, value in record.items() if key != "verdict"},
         "verdict": record["verdict"].as_dict() if record["verdict"] else None}
        for record in records
    ]
    answered = [entry for entry in dids if entry["status"] == "ok"]
    return {
        "module": rid,
        "bus": bus,
        "plan": sweep.as_dict(),
        "dids": dids,
        "answered": len(answered),
        "candidates": {
            "best": {role: candidate.as_dict() for role, candidate in found["best"].items()},
            "all": [candidate.as_dict() for candidate in found["all"]],
        },
        "preset": suggestion,
        "cancelled": _cancelled(cancel),
    }


# --------------------------------------------------------------------------- #
# guarded writes: 0x2E and 0x31 (0x27 is in diag_session)
# --------------------------------------------------------------------------- #
def _open(adapter, bus: str, module, timeout_ms: int, cancel: Cancel
          ) -> tuple[SessionKeeper, Session]:
    """The module in an extended session, reusing one that is still open.

    A module that was just unlocked is kept that way while the user types the next
    confirmation; opening a new session would lock it again.
    """
    ensure_live(cancel)
    keeper = SessionKeeper.wrap(adapter)
    session = keeper.open(bus, _request_id(module), timeout_ms=timeout_ms)
    if session.unlocked_level is not None:
        keeper.hold()
    ensure_live(cancel)
    return keeper, session


def _read_current(keeper, session: Session, did: int, timeout_ms: int) -> tuple[str | None, str]:
    record = read_did(keeper, did, read_wait(timeout_ms), expect_header=session.response_id)
    status = record["status"]
    return (record.get("hex") if status == "ok" else None), status


def preview_write_did(adapter, *, bus: str, module, did: int, data: str,
                      timeout_ms: int = 100, cancel: Cancel = None) -> dict:
    """The current value and the exact bytes of a ``2E`` write. Writes nothing.

    A DID whose current value cannot be read is **refused**: a transient read
    failure must not silently disable the check that nothing changed since.
    """
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    current, status = _read_current(keeper, session, did, timeout_ms)
    if current is None:
        raise AdapterError(
            f"could not read the current value of DID {did:04X} on module "
            f"{session.request_id} ({status}); refusing to preview a blind write")
    return {"module": session.request_id, "bus": bus, "did": "%04X" % did, "data": data,
            "request": "2E%04X%s" % (did, data), "service": "2E", "current": current,
            "current_status": status, "response_id": session.response_id,
            "unlocked_level": session.unlocked_level, "sent": False}


def preview_routine(adapter, *, bus: str, module, rid: int, sub: int, data: str,
                    timeout_ms: int = 100, cancel: Cancel = None) -> dict:
    """The exact bytes of a ``31`` routine, on a module proven to answer."""
    _keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    return {"module": session.request_id, "bus": bus, "routine": "%04X" % rid, "sub": sub,
            "data": data, "request": "31%02X%04X%s" % (sub, rid, data), "service": "31",
            "current": None, "response_id": session.response_id,
            "unlocked_level": session.unlocked_level, "sent": False}


def execute_write_did(adapter, *, bus: str, module, did: int, data: str, timeout_ms: int = 100,
                      expected_current: str | None = None, cancel: Cancel = None) -> dict:
    """Send a reviewed ``2E`` write once; refuses if the current value changed.

    The value is re-read in the same job as the write, so nothing can change it
    between the check and the send.
    """
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    base = {"module": session.request_id, "bus": bus, "did": "%04X" % did,
            "request": "2E%04X%s" % (did, data), "current": None}
    if expected_current is not None:
        base["current"], status = _read_current(keeper, session, did, timeout_ms)
        if base["current"] != expected_current:
            changed = base["current"] is not None
            return {**base, "sent": False, "status": "confirm_stale",
                    "reason": "the current value changed since the preview" if changed else
                    f"the current value could not be read again ({status}); nothing was sent"}
    ensure_live(cancel)
    result = write_did(keeper, did, data, wait=read_wait(timeout_ms),
                       expect_header=session.response_id)
    return {**base, **result, "sent": result["status"] != "not_sent"}


def execute_routine(adapter, *, bus: str, module, rid: int, sub: int, data: str,
                    timeout_ms: int = 100, cancel: Cancel = None) -> dict:
    """Send a reviewed ``31`` routine control once."""
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    result = routine_control(keeper, rid, sub=sub, data_hex=data, wait=read_wait(timeout_ms),
                             expect_header=session.response_id)
    return {"module": session.request_id, "bus": bus,
            "request": "31%02X%04X%s" % (sub, rid, data), **result,
            "sent": result["status"] != "not_sent"}


# --------------------------------------------------------------------------- #
# generic OBD-II (python-OBD connection)
# --------------------------------------------------------------------------- #
obd_dtcs = obd_generic.read_codes
obd_readiness = obd_generic.read_readiness
obd_freeze = obd_generic.read_freeze
obd_info = obd_generic.connection_info
obd_vin = obd_generic.read_vin
obd_live_rows = obd_generic.read_live
require_link = obd_generic.require_link
dtc_description = pacifica_data.dtc_text


def select_pids(names: Iterable[str]) -> list:
    """The commands for user-typed PID names; ValueError if one is not a read."""
    commands, rejected = obd_generic.select_live(names)
    if rejected and not commands:
        raise ValueError(f"not a read-only PID: {', '.join(rejected)}")
    return commands


def obd_live(conn, names: Iterable[str] | None = None) -> list[dict]:
    """Current value of the named PIDs, or of everything the car supports.

    ``conn.supported_commands`` contains ``CLEAR_DTC``; only mode-01 reads get past
    the core's allowlist, so this can never clear a code.
    """
    obd_generic.require_link(conn)
    commands = select_pids(names) if names else obd_generic.supported_pids(conn)
    return obd_generic.read_live(conn, commands)


def obd_pids(conn) -> list[dict]:
    """Supported read-only PIDs as picker rows (name, command, pid hex)."""
    obd_generic.require_link(conn)
    rows = []
    for command in obd_generic.supported_pids(conn):
        text = command_text(command)
        rows.append({"name": command.name, "command": text, "pid": text[2:4] or None,
                     "description": getattr(command, "desc", None)})
    return rows
