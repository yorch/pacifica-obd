"""Generic OBD-II reads over a python-OBD connection, shared by every front end.

The rule here is that **a read that failed never looks like a clean result**. Every
read reports one of:

``ok``             the car answered; an empty list really means none
``no_response``    nobody answered
``negative``       the car refused the request
``not_supported``  the car says it does not have this service
``not_read``       it was never asked

python-OBD hides these differences (a refused mode 03 decodes to an empty list), so
replies are judged from the raw messages. Every request goes through ``conn.query``
and never the interface underneath: python-OBD sends a bare carriage return to repeat
its last command, which would repeat ours instead.

No printing and no argparse here. Reads of individual modules are in :mod:`capture`.
"""

from __future__ import annotations

from typing import Iterable

from pacifica_obd import pacifica_data
from pacifica_obd.adapter import AdapterError, find_port
from pacifica_obd.obd_guard import command_text, is_live_command, is_read_only_command
from pacifica_obd.profiles import looks_like_vin
from pacifica_obd.uds import decode_dtc, nrc_text

OK, NO_RESPONSE, NEGATIVE = "ok", "no_response", "negative"
NOT_READ, NOT_SUPPORTED = "not_read", "not_supported"

#: An explicit protocol (6 = ISO 15765-4, 11-bit, 500K) makes python-OBD use ATTP.
#: Without one it sends ATSP0, which writes the adapter's EEPROM.
GENERIC_PROTOCOL = "6"


class VehicleNotAnswering(AdapterError):
    """The adapter works, but no control module on the car replied."""


# --------------------------------------------------------------------------- #
# the connection
# --------------------------------------------------------------------------- #
def open_connection(port: str | None = None, *, baudrate: int = 115200, timeout: float = 2.0,
                    check_voltage: bool = False, protocol: str | None = GENERIC_PROTOCOL):
    """Open python-OBD on the adapter; raises AdapterError if nothing answers.

    ``obd.OBD()`` returns normally even when the port does not exist, so the result
    must be checked. A connection to an adapter with no car behind it is returned:
    ``ATRV`` and the adapter identity still work. Data reads need
    :func:`require_link`.
    """
    import obd

    resolved = find_port(port)
    if not resolved:
        raise AdapterError("no serial port found (is the adapter plugged in?)")
    try:
        conn = obd.OBD(portstr=resolved, baudrate=baudrate, fast=True, timeout=timeout,
                       protocol=protocol, check_voltage=check_voltage)
    except Exception as exc:  # noqa: BLE001 - surface any driver error clearly
        raise AdapterError(f"could not open {resolved}: {exc}") from exc
    if _adapter_lost(conn):
        conn.close()
        raise AdapterError(f"no OBD adapter answered on {resolved}. Check the cable, and "
                           "close any other app that is using it.")
    return conn


def _adapter_lost(conn) -> bool:
    return str(conn.status()).strip().lower() in ("not connected", "")


def link_state(conn) -> str:
    """``car`` (reads work) | ``adapter`` (no car answering) | ``none``.

    With a fixed protocol python-OBD says "Car Connected" even when its first
    request got ``NO DATA``, so that is only believed once the car has answered
    something: it then has PIDs beyond the few python-OBD always assumes.
    """
    if _adapter_lost(conn):
        return "none"
    if str(conn.status()).strip().lower() != "car connected":
        return "adapter"
    known = getattr(conn, "supported_commands", None)
    if known is None or any(is_read_only_command(c) and command_text(c) != "0100"
                            for c in known):
        return "car"
    import obd

    # Nothing answered at connect time; the ignition may have been turned on since.
    return "adapter" if conn.query(obd.commands.PIDS_A, force=True).is_null() else "car"


def require_link(conn) -> None:
    """Raise unless the car itself is answering. Call before any data read."""
    state = link_state(conn)
    if state == "none":
        raise AdapterError("the connection to the adapter was lost; reconnect it")
    if state != "car":
        raise VehicleNotAnswering(
            "The adapter works, but the car is not answering. "
            "Turn the ignition to ON (or start the engine) and try again.")


# --------------------------------------------------------------------------- #
# requests
# --------------------------------------------------------------------------- #
def _raw_command(name: str, description: str, request: str):
    """A python-OBD command it does not ship, answered as raw messages."""
    from obd import OBDCommand
    from obd.protocols import ECU

    return OBDCommand(name, description, request.encode("ascii"), 0,
                      lambda messages: messages, ECU.ALL, False)


def _ask(conn, command) -> tuple[str, list[bytes], object]:
    """``(status, positive payloads, decoded value)`` for one request.

    Raises if the adapter went away: python-OBD reports that as an empty reply.
    """
    response = conn.query(command, force=True)
    messages = getattr(response, "messages", None) or []
    if not messages:
        if _adapter_lost(conn):
            raise AdapterError("the connection to the adapter was lost")
        # A connection stand-in may carry only a decoded value.
        return (NO_RESPONSE if response.is_null() else OK), [], response.value
    service = command_text(command)[:2]
    positive = "%02X" % (int(service, 16) + 0x40)
    payloads = [bytes(message.data) for message in messages]
    good = [data for data in payloads if data[:1].hex().upper() == positive]
    if good:
        return OK, good, response.value
    refusals = [data for data in payloads if data[:1] == b"\x7f" and len(data) >= 3]
    if not refusals:
        return NO_RESPONSE, [], None
    codes = {"%02X" % data[2] for data in refusals}
    if codes <= {"11", "12"}:
        return NOT_SUPPORTED, [], None
    return (NO_RESPONSE if codes == {"78"} else NEGATIVE), [], None


# --------------------------------------------------------------------------- #
# trouble codes (modes 03 / 07 / 0A) and clearing (mode 04)
# --------------------------------------------------------------------------- #
CODE_KINDS = ("stored", "pending", "permanent")


def _describe(code: str) -> str:
    from obd.codes import DTC

    return DTC.get(code) or pacifica_data.dtc_text(code) or ""


def _decode_codes(payloads: list[bytes]) -> list[str]:
    """Codes from ``4x <count> (<2 bytes>)*`` replies, one per answering module."""
    codes: list[str] = []
    for data in payloads:
        body = data[2:]
        pairs = [body[i:i + 2] for i in range(0, len(body) - 1, 2)]
        if len(data) > 1 and 0 < data[1] < len(pairs):
            pairs = pairs[:data[1]]  # the rest is padding
        codes += [decode_dtc(pair[0], pair[1], 0)[0] for pair in pairs if any(pair)]
    return list(dict.fromkeys(codes))


def _read_code_list(conn, command, state: str) -> tuple[str, list[dict] | None]:
    status, payloads, value = _ask(conn, command)
    if status != OK:
        return status, None
    if payloads:
        codes = [(code, _describe(code)) for code in _decode_codes(payloads)]
    else:
        codes = [(str(code), str(text)) for code, text in value]
    return OK, [{"code": code, "description": text, "state": state} for code, text in codes]


def read_codes(conn) -> dict:
    """Stored, pending and permanent codes, each with how its read went.

    ``{"stored": list|None, "pending": …, "permanent": …, "read": {kind: status},
    "total": int|None}``. A list is None unless its status is ``ok``. ``total`` counts
    distinct codes and is None when the stored codes could not be read.
    """
    import obd

    require_link(conn)
    permanent = _raw_command("GET_PERMANENT_DTC", "Permanent DTCs", "0A")
    result: dict = {"read": {}}
    for kind, command, state in (
        ("stored", obd.commands.GET_DTC, "stored"),
        ("pending", obd.commands.GET_CURRENT_DTC, "pending"),
        ("permanent", permanent, "stored"),
    ):
        status, codes = _read_code_list(conn, command, state)
        if status == NO_RESPONSE:  # reading twice is harmless; one lost reply is common
            status, codes = _read_code_list(conn, command, state)
        if kind == "permanent" and status == NO_RESPONSE and result["read"]["stored"] == OK:
            # Cars without mode 0A do not refuse a broadcast request, they ignore it.
            status = NOT_SUPPORTED
        result[kind] = codes
        result["read"][kind] = status
    result["total"] = None if result["stored"] is None else len(
        {item["code"] for kind in CODE_KINDS for item in result[kind] or []})
    return result


def unread_codes() -> dict:
    """The :func:`read_codes` shape for codes that were never asked for."""
    return {**{kind: None for kind in CODE_KINDS},
            "read": {kind: NOT_READ for kind in CODE_KINDS}, "total": None}


def clear_codes(conn) -> dict:
    """Send mode 04 **once** and report what the car said, then re-read.

    ``{"cleared": bool, "status", "reason", "after": read_codes|None}``. ``cleared``
    is True only for a positive reply from every module that answered. Callers own
    the confirmation; nothing here asks.
    """
    import obd

    require_link(conn)
    response = conn.query(obd.commands.CLEAR_DTC, force=True)
    payloads = [bytes(m.data) for m in getattr(response, "messages", None) or []]
    accepted = [data for data in payloads if data[:1] == b"\x44"]
    refused = [data for data in payloads if data[:1] == b"\x7f"]
    result = {"cleared": bool(accepted) and not refused, "status": OK, "reason": None,
              "after": None}
    if refused:
        nrc = "%02X" % refused[0][2] if len(refused[0]) > 2 else None
        result["status"] = NEGATIVE
        result["reason"] = (
            f"The car refused to clear its codes ({nrc_text(nrc) or 'no reason given'}). "
            "On 2018 and newer cars the Security Gateway usually blocks this.")
        if accepted:
            result["reason"] = "Only some modules cleared their codes. " + result["reason"]
    elif not accepted:
        result["status"] = NO_RESPONSE
        result["reason"] = ("The car did not confirm the request, so the codes may still be "
                            "there. Read them again to check.")
    if accepted:
        result["after"] = read_codes(conn)
    return result


# --------------------------------------------------------------------------- #
# VIN (mode 09)
# --------------------------------------------------------------------------- #
def decode_vin(payload) -> str | None:
    """A VIN from a mode-09 payload, or None if it is not a whole one."""
    if isinstance(payload, str):
        text = payload.strip()
    else:
        text = bytes(payload).strip(bytes(range(0x21)) + b"\xff").decode("ascii", "replace")
    return text.upper() if looks_like_vin(text) else None


def read_vin(conn) -> str | None:
    """VIN over mode 09 02, or None (then try :func:`capture.read_uds_vin`).

    python-OBD's own decoder strips the characters 0, 1, 2 and x from both ends of
    the VIN, so it is decoded from the raw reply here.
    """
    import obd

    _status, payloads, value = _ask(conn, obd.commands.VIN)
    for data in payloads:
        vin = decode_vin(data[2:])
        if vin:
            return vin
    return decode_vin(value) if value and not payloads else None


# --------------------------------------------------------------------------- #
# readiness and freeze frame
# --------------------------------------------------------------------------- #
def read_readiness(conn) -> dict:
    """Emissions readiness (mode 01 PID 01). ``available`` False = it was not read."""
    import obd

    require_link(conn)
    status, _payloads, value = _ask(conn, obd.commands.STATUS)
    if status != OK or value is None:
        return {"available": False, "status": status, "reason": "no readiness data"}
    monitors = [{"name": name, "complete": bool(test.complete)}
                for name, test in vars(value).items()
                if hasattr(test, "available") and hasattr(test, "complete") and test.available]
    mil = bool(value.MIL)
    return {
        "available": True, "status": OK,
        "ignition_type": value.ignition_type, "mil": mil, "dtc_count": value.DTC_count,
        "ready": not mil and value.DTC_count == 0 and all(m["complete"] for m in monitors),
        "monitors": monitors,
    }


# (pid, label, unit, decoder); the decoder gets the bytes after the frame number.
FREEZE_PIDS = [
    (0x04, "Engine load", "%", lambda b: b[0] * 100 / 255),
    (0x05, "Coolant temp", "°C", lambda b: b[0] - 40),
    (0x0B, "Intake pressure", "kPa", lambda b: b[0]),
    (0x0C, "Engine RPM", "rpm", lambda b: ((b[0] << 8) | b[1]) / 4),
    (0x0D, "Vehicle speed", "km/h", lambda b: b[0]),
    (0x0E, "Timing advance", "°", lambda b: b[0] / 2 - 64),
    (0x0F, "Intake temp", "°C", lambda b: b[0] - 40),
    (0x10, "MAF", "g/s", lambda b: ((b[0] << 8) | b[1]) / 100),
    (0x11, "Throttle", "%", lambda b: b[0] * 100 / 255),
    (0x06, "Short fuel trim", "%", lambda b: b[0] / 1.28 - 100),
    (0x07, "Long fuel trim", "%", lambda b: b[0] / 1.28 - 100),
    (0x1F, "Run time", "s", lambda b: (b[0] << 8) | b[1]),
    (0x2F, "Fuel level", "%", lambda b: b[0] * 100 / 255),
    (0x42, "Module voltage", "V", lambda b: ((b[0] << 8) | b[1]) / 1000),
    (0x5C, "Oil temp", "°C", lambda b: b[0] - 40),
    (0x33, "Barometric pressure", "kPa", lambda b: b[0]),
]


def read_freeze(conn) -> dict:
    """The snapshot stored with a code (mode 02 frame 0).

    ``{"dtc", "params", "status", "reason"}``; ``dtc`` None with status ``ok`` means
    the car holds no snapshot, any other status means it was not read.
    """
    require_link(conn)
    # python-OBD's FREEZE_DTC leaves out the frame number and misreads the reply.
    status, payloads, value = _ask(conn, _raw_command("FREEZE_DTC", "Freeze DTC", "020200"))
    dtc = None
    data = next((p[3:5] for p in payloads if len(p) >= 5 and p[1] == 0x02), b"")
    if any(data):
        dtc = decode_dtc(data[0], data[1], 0)[0]
    elif not payloads and value:
        dtc = str(value[0] if isinstance(value, (list, tuple)) else value)
    result: dict = {"dtc": dtc, "params": [], "status": status, "reason": None}
    if dtc is None:
        result["reason"] = ("no freeze-frame data stored" if status == OK
                            else "the freeze-frame data could not be read")
        return result
    for pid, label, unit, decode in FREEZE_PIDS:
        command = _raw_command("FREEZE_%02X" % pid, label, "02%02X00" % pid)
        _status, frames, _value = _ask(conn, command)
        data = next((f[3:] for f in frames if len(f) > 3 and f[1] == pid), None)
        if data is None:
            continue
        try:
            number = decode(data)
        except IndexError:  # shorter than this PID should be
            continue
        result["params"].append({"pid": "0x%02X" % pid, "name": label,
                                 "value": number, "unit": unit})
    if not result["params"]:
        result["reason"] = "the car named the code but returned no snapshot values"
    return result


# --------------------------------------------------------------------------- #
# live values
# --------------------------------------------------------------------------- #
def jsonable(value):
    """Convert a python-OBD value (quantities, bytes, nested) for ``json.dumps``."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if hasattr(value, "magnitude") and hasattr(value, "units"):
        try:
            return {"value": float(value.magnitude), "unit": str(value.units)}
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode(errors="replace")
    return str(value)


def value_text(value) -> str | None:
    """One live value as text: ``12.4 volt``."""
    value = jsonable(value)
    if isinstance(value, dict) and "value" in value:
        return f"{value['value']:g} {value.get('unit') or ''}".strip()
    return None if value is None else str(value)


def supported_pids(conn) -> list:
    """The mode-01 commands the car reports, by name (never ``CLEAR_DTC``)."""
    return sorted((c for c in conn.supported_commands if is_read_only_command(c)),
                  key=lambda command: command.name)


def select_live(names: Iterable[str]) -> tuple[list, list[str]]:
    """``(commands, rejected names)`` for user-typed PID names, in the order given.

    A name is rejected when it is unknown or not a read; show those to the user.
    """
    import obd

    commands, rejected = [], []
    for name in dict.fromkeys(str(name).strip().upper() for name in names):
        command = getattr(obd.commands, name, None) if name.isidentifier() else None
        if command is not None and hasattr(command, "command") and is_live_command(command):
            commands.append(command)
        elif name:
            rejected.append(name)
    return commands, rejected


def read_live(conn, commands) -> list[dict]:
    """``{name, command, value, status}`` for each command (values are JSON-ready)."""
    rows = []
    for command in commands:
        text = command_text(command)
        if text.upper().startswith("AT"):  # the adapter's own voltage
            response = conn.query(command)
            value = None if response.is_null() else response.value
            status = NO_RESPONSE if value is None else OK
        elif is_read_only_command(command):
            status, _payloads, value = _ask(conn, command)
        else:
            raise ValueError(f"not a live-data command: {command.name}")
        rows.append({"name": command.name, "command": text, "status": status,
                     "value": jsonable(value) if status == OK else None})
    return rows


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #
def connection_info(conn) -> dict:
    """Port, link, protocol, adapter identity, voltage and VIN (None = not read)."""
    import obd

    def value(command):
        response = conn.query(command)
        return None if response.is_null() else jsonable(response.value)

    link = link_state(conn)
    return {
        "port": conn.port_name(), "status": str(conn.status()), "link": link,
        "protocol": conn.protocol_name(), "adapter": value(obd.commands.ELM_VERSION),
        "voltage": value(obd.commands.ELM_VOLTAGE),
        "vin": read_vin(conn) if link == "car" else None,
    }


def read_generic(conn, live_names: Iterable[str]) -> dict:
    """The ``generic`` section of a dump: codes, readiness and a live snapshot."""
    commands, _rejected = select_live(live_names)
    codes = read_codes(conn)
    return {
        "dtcs": codes,
        "readiness": read_readiness(conn),
        "live": {row["name"]: value_text(row["value"]) for row in read_live(conn, commands)},
        "supported_pids": len(supported_pids(conn)),
    }
