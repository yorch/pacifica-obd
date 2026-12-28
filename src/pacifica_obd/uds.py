"""Pure UDS / ISO-TP protocol logic for pacifica-obd.

This module contains no I/O, no printing, and no CLI concerns: it turns raw
ELM327 response lines into validated UDS payloads, decodes DTCs, and reads data
identifiers through any object exposing ``cmd(command, wait=...) -> list[str]``
(the adapter layer). Everything here is safe to unit-test with synthetic frames.
"""

from __future__ import annotations

import inspect
import re

# ST/ELM protocol presets: 33 = ISO 15765 11-bit 500k (HS/CAN-C),
# 53 = ISO 15765 11-bit 125k (MS/CAN-IHS).
BUS_PROTOCOL = {"can-c": 33, "can-ihs": 53}

_HEADER_LEN = 3  # 11-bit CAN; our STP presets (33/53) are 11-bit

#: Services tried on every ID during discovery. Many modules reject `10 03` but
#: answer a read (and vice versa), so every front end must probe all three.
DEFAULT_PROBES = ("1003", "22F100", "22F190")

#: IDs a range scan never sends to: 7DF is the functional broadcast (any ECU may
#: answer, and `10 03` would reach all of them); 7E8-7EF are response addresses.
NEVER_PROBED = frozenset({0x7DF, *range(0x7E8, 0x7F0)})

#: ISO-TP carries at most 4095 bytes in one message.
MAX_PAYLOAD_BYTES = 0xFFF
#: Room for data after the longest request header here (``31 <sub> <routine>``).
MAX_DATA_BYTES = MAX_PAYLOAD_BYTES - 4


def read_wait(timeout_ms: int = 100) -> float:
    """How long to wait for the *next* byte of a reply (not for the whole reply)."""
    return max(0.25, timeout_ms / 1000 + 0.15)


def acknowledged(lines) -> bool:
    """True if a configuration command was answered with 'OK'."""
    if isinstance(lines, str):
        lines = [lines]
    return any("OK" in line.upper() for line in lines or [])


# --------------------------------------------------------------------------- #
# negative responses
# --------------------------------------------------------------------------- #
NRC_TEXT = {
    "10": "general reject",
    "11": "service not supported",
    "12": "subfunction not supported",
    "13": "incorrect message length or format",
    "21": "busy, repeat the request",
    "22": "conditions not correct",
    "24": "request sequence error",
    "31": "request out of range",
    "33": "security access denied (the module is locked)",
    "35": "invalid key",
    "36": "too many failed attempts; the module is locked out for now",
    "37": "the lockout delay has not expired yet; wait before trying again",
    "70": "upload/download not accepted",
    "71": "transfer suspended",
    "72": "programming failure",
    "78": "response pending; the module is still working",
    "7E": "subfunction not supported in this session",
    "7F": "service not supported in this session",
}


def negative_code(uds_hex: str | None) -> str | None:
    """The NRC byte of a ``7F <service> <nrc>`` reply, or None."""
    if uds_hex and uds_hex.startswith("7F") and len(uds_hex) >= 6:
        return uds_hex[4:6]
    return None


def nrc_text(code: str | None) -> str | None:
    """Plain words for a negative response code."""
    if not code:
        return None
    return NRC_TEXT.get(code.upper(), f"negative response 0x{code.upper()}")


# --------------------------------------------------------------------------- #
# ISO-TP reassembly
# --------------------------------------------------------------------------- #
def collect_frames(lines: list[str],
                   header_len: int = _HEADER_LEN) -> list[tuple[str, list[bytes]]]:
    """Group response lines by CAN header, preserving arrival order.

    Handles both spaced ("7E8 06 50 03") and compact ("7E8065003") formats.
    """
    frames: dict[str, list[bytes]] = {}
    order: list[str] = []
    for line in lines:
        tokens = line.split()
        if len(tokens) >= 2:
            header, data = tokens[0], "".join(tokens[1:])
        else:
            token = tokens[0] if tokens else ""
            if len(token) <= header_len or not re.fullmatch(r"[0-9A-Fa-f]+", token):
                continue
            header, data = token[:header_len], token[header_len:]
        header = header.upper()
        if not re.fullmatch(r"[0-9A-Fa-f]{3}|[0-9A-Fa-f]{8}", header):
            continue
        if not re.fullmatch(r"[0-9A-Fa-f]+", data) or len(data) % 2:
            continue
        if len(data) > 16:  # classic CAN carries at most 8 bytes per frame
            continue
        if header not in frames:
            frames[header] = []
            order.append(header)
        frames[header].append(bytes.fromhex(data))
    return [(h, frames[h]) for h in order]


def messages_from_frames(frames: list[bytes]) -> list[str]:
    """Split a frame list into one or more complete, validated UDS payloads."""
    messages: list[str] = []
    i = 0
    n = len(frames)
    while i < n:
        first = frames[i]
        i += 1
        if not first or len(first) > 8:  # classic CAN: at most 8 bytes/frame
            continue
        pci = first[0] >> 4
        if pci == 0:  # single frame: length must be 1..7
            length = first[0] & 0x0F
            if not 1 <= length <= 7:
                continue
            data = first[1:1 + length]
            if len(data) == length:
                messages.append(data.hex().upper())
        elif pci == 1:  # first frame: always a full 8-byte classic-CAN frame
            if len(first) != 8:
                continue
            length = ((first[0] & 0x0F) << 8) | first[1]
            if not 8 <= length <= 0xFFF:
                continue
            payload = bytearray(first[2:])
            expected = 1
            while i < n and len(payload) < length:
                cf = frames[i]
                if not cf:
                    i += 1
                    continue
                if len(cf) > 8 or (cf[0] >> 4) != 2 or (cf[0] & 0x0F) != expected:
                    break  # invalid / missing / duplicated / reordered -> abandon
                if len(cf) < 8 and len(payload) + (len(cf) - 1) < length:
                    break  # a non-final consecutive frame must be full
                payload += cf[1:]
                expected = (expected + 1) & 0x0F
                i += 1
            if len(payload) >= length:
                messages.append(bytes(payload[:length]).hex().upper())
        # stray consecutive/flow-control frames are ignored
    return messages


def parse_uds_frame(lines: list[str],
                    prefer_header: str | None = None) -> tuple[str | None, str | None]:
    """Return (response_header, uds_hex), reassembling ISO-TP if needed.

    Prefers the last non-responsePending (NRC 0x78) message so a pending
    acknowledgement does not mask the real answer. When `prefer_header` is
    given, that responder wins (so a stray frame cannot be mis-attributed).
    """
    groups = collect_frames(lines)
    if prefer_header:
        want = prefer_header.upper()
        groups = sorted(groups, key=lambda group: group[0] != want)
    for header, frames in groups:
        messages = messages_from_frames(frames)
        if not messages:
            continue
        final = [
            m for m in messages
            if not (m.startswith("7F") and len(m) >= 6 and m[4:6] == "78")
        ]
        return header, (final[-1] if final else messages[-1])
    return None, None


def ascii_payload(uds_hex: str, prefix: str) -> str | None:
    """Decode the printable ASCII payload after `prefix`, or None."""
    if not uds_hex.startswith(prefix):
        return None
    body = uds_hex[len(prefix):]
    if not body or len(body) % 2:
        return None
    try:
        raw = bytes.fromhex(body)
    except ValueError:
        return None
    raw = raw.rstrip(b"\x00\xff")  # fixed-width fields are padded with these
    if any(byte < 0x20 or byte > 0x7E for byte in raw):  # reject non-printable
        return None
    return raw.decode("ascii").strip() or None


def point_at(elm, request_id: int, response_id: int | None) -> bool:
    """Set the receive filter, then the header. True only if both were accepted.

    A filter left over from another module hides every reply from this one, so it
    is always re-set. A refused filter is cleared rather than kept. Front ends use
    :func:`pacifica_obd.adapter.address_module`, which knows the response address.
    """
    filter_command = "ATAR" if response_id is None else "ATCRA %03X" % response_id
    filter_ok = acknowledged(elm.cmd(filter_command))
    if not filter_ok and response_id is not None:
        elm.cmd("ATAR")
    header_ok = acknowledged(elm.cmd("ATSH %03X" % request_id))
    return filter_ok and header_ok


def _reply_kind(service: int, uds: str) -> str:
    if uds.startswith("%02X" % (service + 0x40)):
        return "positive"
    return "negative" if uds.startswith("7F") else "other"


def probe_ids_multi(elm, start: int, end: int, probes=DEFAULT_PROBES, wait: float = 0.25,
                    receive_id=None, cancel=None, progress=None, extra=()):
    """Probe each ID with several services; yield one dict per responding module.

    ``extra`` are single IDs outside the range that are tried as well, first.

    `receive_id(request)` returns the address to accept replies from (the ELM
    otherwise expects `request+8` and silently drops `-0x280` and CAN-IHS
    answers). `cancel` is an optional ``threading.Event``; when it is set the scan
    stops and the caller must report the result as partial.

    Adapter errors are *not* caught: a scan that stopped because the adapter was
    unplugged must never look like a scan that found nothing.
    """
    if isinstance(probes, str):
        probes = [probes]
    known: set[int] = set()
    accepted = rejected = 0
    for probe in dict.fromkeys(probes):
        service = int(probe[:2], 16)
        for rid in (*extra, *range(start, end + 1)):
            if cancel is not None and cancel.is_set():
                return
            if rid in known or rid in NEVER_PROBED:
                continue
            if progress is not None:
                progress({"kind": "probe", "request_id": "%03X" % rid, "service": probe})
            expected = None
            if receive_id is not None:
                try:
                    expected = receive_id(rid)
                except ValueError:  # no known mapping: accept any reply
                    expected = None
                if not acknowledged(elm.cmd("ATAR" if expected is None
                                            else "ATCRA %03X" % expected)):
                    elm.cmd("ATAR")  # never probe through a stale filter
            if not acknowledged(elm.cmd("ATSH %03X" % rid)):
                rejected += 1
                if not accepted and rejected >= 8:
                    from pacifica_obd.elm import Elm327Error

                    raise Elm327Error("the adapter rejected every module address; "
                                      "it is not answering commands correctly")
                known.add(rid)  # the previous module would still be addressed
                continue
            accepted += 1
            want = None if expected is None else "%03X" % expected
            header, uds = parse_uds_frame(elm.cmd(probe, wait=wait), prefer_header=want)
            if header is None or (want is not None and header != want):
                continue  # silence, or some other ECU answered
            known.add(rid)
            yield {
                "request_id": "%03X" % rid,
                "response_id": header,
                "kind": _reply_kind(service, uds),
                "probe": probe,
                "session_response": uds,
            }


def probe_ids(elm, start: int, end: int, probe: str, wait: float):
    """Single-service form of :func:`probe_ids_multi` (no receive filter)."""
    yield from probe_ids_multi(elm, start, end, (probe,), wait)


# --------------------------------------------------------------------------- #
# DTCs (UDS 0x19 0x02)
# --------------------------------------------------------------------------- #
DTC_STATUS_BITS = [
    (0x01, "testFailed"),
    (0x02, "testFailedThisCycle"),
    (0x04, "pending"),
    (0x08, "confirmed"),
    (0x10, "testNotCompletedSinceClear"),
    (0x20, "testFailedSinceClear"),
    (0x40, "testNotCompletedThisCycle"),
    (0x80, "warningLamp"),
]


#: States worth counting as a trouble code. ``history`` (failed at some point since
#: the last clear, fine now) and ``not_tested`` records are kept but shown apart.
COUNTED_STATES = frozenset({"active", "stored", "pending"})


def dtc_state(status) -> str:
    """active | stored | pending | history | not_tested, from the DTC status byte.

    ``1902FF`` also matches the "test not completed" bits, so after a clear a
    module may list every code it supports without any of them having failed.
    A record without a status byte (generic OBD-II) counts as stored.
    """
    if status is None or status == "":
        return "stored"
    try:
        bits = int(status, 16) if isinstance(status, str) else int(status)
    except ValueError:
        return "stored"
    if bits & 0x01:
        return "active"
    if bits & 0x88:  # confirmed, or it is holding a warning lamp on
        return "stored"
    if bits & 0x06:
        return "pending"
    if bits & 0x20:
        return "history"
    return "not_tested" if bits & 0x50 else "history"


def is_counted(dtc: dict) -> bool:
    """True if this record is a real trouble code rather than history/untested."""
    state = dtc.get("state") or dtc_state(dtc.get("status"))
    return state in COUNTED_STATES or state == "permanent"


def count_dtcs(dtcs) -> int:
    return sum(1 for dtc in dtcs or [] if is_counted(dtc))


def decode_dtc(b0: int, b1: int, b2: int) -> tuple[str, int]:
    """Decode a 3-byte UDS DTC into (e.g. 'P0300', failure_type_byte)."""
    letter = "PCBU"[(b0 >> 6) & 0x03]
    number = ((b0 & 0x3F) << 8) | b1
    return f"{letter}{number:04X}", b2


def classify_dtc_response(uds_hex: str) -> str:
    """ok | negative | unsupported | pending | unexpected | malformed, for a 0x19 0x02 reply."""
    if uds_hex.startswith("7F"):
        return {"78": "pending", "11": "unsupported", "12": "unsupported"}.get(
            negative_code(uds_hex) or "", "negative")
    if not uds_hex.startswith("5902"):
        return "unexpected"
    body = uds_hex[4:]
    if len(body) % 2:
        return "malformed"
    nbytes = len(body) // 2
    if nbytes == 0 or (nbytes - 1) % 4 != 0:  # mask byte + N*4-byte records
        return "malformed"
    return "ok"


def parse_dtcs(uds_hex: str) -> list[dict]:
    """Parse a well-formed 0x59 0x02 response: 59 02 <mask> (<dtc3><status>)*."""
    if classify_dtc_response(uds_hex) != "ok":
        return []
    records = bytes.fromhex(uds_hex[4:])[1:]  # skip the status-availability mask
    dtcs: list[dict] = []
    for i in range(0, len(records), 4):
        b0, b1, b2, status = records[i:i + 4]
        code, failure_type = decode_dtc(b0, b1, b2)
        dtcs.append(
            {
                "code": code,
                "failure_type": "%02X" % failure_type,
                "status": "%02X" % status,
                "state": dtc_state(status),
                "flags": [name for bit, name in DTC_STATUS_BITS if status & bit],
            }
        )
    return dtcs


_DTC_READ_STATUS = {
    # reply classification -> (status shown to the user, what happened)
    "ok": ("ok", None),
    "negative": ("negative", "the module refused the request"),
    "unsupported": ("not_supported", "the module does not support reading trouble codes"),
    "pending": ("no_response", "the module was still working and never sent the codes"),
    "malformed": ("no_response", "the reply was damaged"),
    "unexpected": ("no_response", "the reply was not a trouble-code list"),
}


def dtc_read_status(uds_hex: str | None) -> str:
    """ok | negative | not_supported | no_response for a stored 0x19 reply (None = no reply)."""
    if not uds_hex:
        return "no_response"
    return _DTC_READ_STATUS[classify_dtc_response(uds_hex)][0]


def read_dtcs(elm, wait: float = 0.5, expect_header: str | None = None) -> dict:
    """Read DTCs (0x19 02 FF) from the currently addressed module.

    Returns ``{response_id, status, detail, raw, dtcs}``. ``dtcs`` is only
    meaningful when ``status`` is ``ok``: a failed read is not "no codes".
    """
    header, uds = parse_uds_frame(elm.cmd("1902FF", wait=wait), prefer_header=expect_header)
    if header is None or (expect_header and header != expect_header):
        return {"response_id": None, "status": "no_response",
                "detail": "the module did not answer", "raw": None, "dtcs": []}
    kind = classify_dtc_response(uds)
    status, detail = _DTC_READ_STATUS[kind]
    if kind in ("negative", "unsupported"):
        detail = f"{detail} ({nrc_text(negative_code(uds))})"
    return {"response_id": header, "status": status, "detail": detail, "raw": uds,
            "dtcs": parse_dtcs(uds)}


# --------------------------------------------------------------------------- #
# Data identifiers (UDS 0x22)
# --------------------------------------------------------------------------- #
DID_NAMES = {
    0xF100: "Supplier identifier",
    0xF186: "Active diagnostic session",
    0xF187: "Spare part number",
    0xF188: "ECU software number",
    0xF189: "ECU software version",
    0xF18A: "System supplier identifier",
    0xF18C: "ECU serial number",
    0xF190: "VIN",
    0xF191: "ECU hardware number",
}
INFO_DIDS = list(DID_NAMES)

DID_STATUS_TEXT = {
    "no_response": "no response",
    "can_error": "CAN error",
    "negative": "negative response",
    "pending": "pending (no final response)",
    "unexpected": "unexpected response",
    "wrong_responder": "wrong responder",
    "malformed": "malformed data",
}


def enter_session(elm, rid: str | None = None, wait: float = 0.5) -> str | None:
    """Send 0x10 0x03; return the ECU's response header.

    Does NOT set a persistent RX filter: doing so hides every *other* ECU and
    breaks multi-module scans. Reply correlation is done in the parser via
    `prefer_header` instead.
    """
    lines = elm.cmd("1003", wait=wait)
    header, _ = parse_uds_frame(lines)
    return header


def read_did(elm, did: int, wait: float, expect_header: str | None = None) -> dict:
    """Read one DID (0x22) from the currently addressed module."""
    request = "22%04X" % did
    lines = elm.cmd(request, wait=wait)
    header, uds = parse_uds_frame(lines, prefer_header=expect_header)
    record = {
        "did": "%04X" % did,
        "name": DID_NAMES.get(did),
        "response_id": header,
        "raw": uds,
    }
    if header is None:
        record["status"] = "can_error" if any(
            "CAN ERROR" in line.upper() or "BUFFER FULL" in line.upper() for line in lines
        ) else "no_response"
        record["raw_lines"] = lines
        return record
    if expect_header and header != expect_header:
        record["status"] = "wrong_responder"
        return record
    if uds.startswith("7F"):
        if len(uds) >= 6 and uds[2:4] == "22":
            record["status"] = "pending" if uds[4:6] == "78" else "negative"
        else:
            record["status"] = "malformed"
        return record
    prefix = "62%04X" % did
    if not uds.startswith(prefix):
        record["status"] = "unexpected"
        return record
    data_hex = uds[len(prefix):]
    if not data_hex:
        record["status"] = "malformed"
        return record
    record["status"] = "ok"
    record["hex"] = data_hex
    record["ascii"] = ascii_payload(uds, prefix)
    return record


def did_value(record: dict) -> str:
    if record["status"] != "ok":
        return DID_STATUS_TEXT.get(record["status"], record["status"])
    return record.get("hex", "")


def did_ascii(record: dict) -> str:
    return (record.get("ascii") or "") if record["status"] == "ok" else ""


# --------------------------------------------------------------------------- #
# write / control services (0x27 security, 0x2E write, 0x31 routine)
# --------------------------------------------------------------------------- #
#: What a front end should say after a write whose final answer never came.
PENDING_TEXT = ("The module accepted the request and was still working when we stopped "
                "listening. The outcome is unknown: do not repeat it, re-read to check.")
#: The same, when the adapter went away between the request and its answer.
LOST_TEXT = ("The module may have received the request, so the outcome is unknown: do not repeat "
             "it. Reconnect, then re-read to check.")


def _guarded_request(elm, request: str, expect: str, wait: float,
                     expect_header: str | None, *, exact: bool = False, **extra) -> dict:
    """Send one state-changing request **once** and describe the outcome.

    ``status``: ``ok`` | ``negative`` (refused, see ``nrc``) | ``pending``
    (accepted, outcome unknown) | ``not_sent`` (the adapter rejected the command,
    nothing reached the bus) | ``no_response`` | ``wrong_responder`` |
    ``unexpected``. It is never retried here: a lost reply does not mean the
    module did not act. Losing the adapter meanwhile raises :class:`elm.OutcomeUnknown`.
    """
    from pacifica_obd.elm import Elm327Error, OutcomeUnknown

    if len(request) // 2 > MAX_PAYLOAD_BYTES:
        raise ValueError(f"the request is longer than {MAX_PAYLOAD_BYTES} bytes")
    try:
        lines = elm.cmd(request, wait=wait)
    except Elm327Error as exc:
        # Not the request itself in the text: it may hold a security key.
        raise OutcomeUnknown(f"the adapter was lost during the request ({exc}). "
                             f"{LOST_TEXT}") from exc
    header, uds = parse_uds_frame(lines, prefer_header=expect_header)
    result = {"response_id": header, "raw": uds, "request": request, "nrc": None,
              "nrc_text": None, **extra, "status": "ok"}
    if header is None:
        rejected = any(line.strip() == "?" for line in lines)
        result["status"] = "not_sent" if rejected else "no_response"
    elif expect_header and header != expect_header:
        result["status"] = "wrong_responder"
    elif uds.startswith("7F"):
        result["nrc"] = negative_code(uds)
        result["nrc_text"] = nrc_text(result["nrc"])
        result["status"] = "pending" if result["nrc"] == "78" else "negative"
    elif uds != expect if exact else not uds.startswith(expect):
        result["status"] = "unexpected"
    if result["status"] == "pending":
        result["reason"] = PENDING_TEXT
    return result


def _seed_ctx(func, level: int, width: int | None) -> dict:
    """Keyword context to hand a seed->key provider, filtered by its signature.

    A provider may accept ``**kwargs``, a plain ``width``/``level`` keyword, or
    neither (e.g. a narrow test stub); never pass it an argument it cannot take.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {"level": level, "width": width}
    ctx: dict = {}
    for name, value in (("level", level), ("width", width)):
        if name in params:
            ctx[name] = value
    return ctx


# Public alias: a front end (the TUI) that computes a preview key itself must
# build the provider context the same way this module does.
provider_context = _seed_ctx


def _check_level(level) -> int:
    level = int(level)
    if level % 2 == 0 or not 0x01 <= level <= 0x7D:
        raise ValueError("security level must be an odd value in 0x01..0x7D")
    return level


def compute_key(seedkey, level: int, seed_hex: str) -> dict:
    """Run a seed->key provider: ``{status, key_hex, error}``. Sends nothing.

    ``status`` is ``ok`` or why no key exists: ``no_key_provider`` (no provider,
    or it declined), ``key_error`` (it raised) or ``key_overflow`` (not an
    unsigned integer of the right width).
    """
    if seedkey is None:
        return {"status": "no_key_provider", "key_hex": None, "error": None}
    ctx = _seed_ctx(seedkey, level, len(seed_hex) // 2)
    try:
        key = seedkey(int(seed_hex, 16), **ctx)
    except Exception as exc:  # noqa: BLE001 - a broken provider must never send a key
        return {"status": "key_error", "key_hex": None, "error": str(exc)}
    if key is None:
        return {"status": "no_key_provider", "key_hex": None, "error": None}
    # A provider may expose the key's length (e.g. an 8-byte seed with a 4-byte
    # key); otherwise fall back to the seed length, as UDS classically assumes.
    key_bytes = getattr(seedkey, "key_width", 0) or len(seed_hex) // 2
    if type(key) is not int or not 0 <= key < (1 << (8 * key_bytes)):
        return {"status": "key_overflow", "key_hex": None,
                "error": "the provider returned a key of the wrong width"}
    return {"status": "ok", "key_hex": "%0*X" % (key_bytes * 2, key), "error": None}


def request_seed(elm, level: int, wait: float = 0.5, expect_header: str | None = None) -> dict:
    """UDS 0x27 (odd level): ask for **one** seed. No key is computed or sent.

    ``status`` is ``ok`` with ``seed`` set, ``already_unlocked`` for an all-zero
    seed, or a :func:`_guarded_request` failure status.
    """
    level = _check_level(level)
    prefix = "67%02X" % level
    result = _guarded_request(elm, "27%02X" % level, prefix, wait, expect_header,
                              level=level, seed=None, unlocked=False)
    if result["status"] != "ok":
        return result
    seed_hex = result["raw"][len(prefix):]
    result["seed"] = seed_hex
    if not seed_hex:
        result["status"] = "malformed"
    elif set(seed_hex) <= {"0"}:
        result["status"] = "already_unlocked"
        result["unlocked"] = True
    return result


def security_access(elm, level: int, seedkey=None, wait: float = 0.5,
                    expect_header: str | None = None) -> dict:
    """UDS 0x27: request a seed (odd level) and, if a provider allows, send a key.

    `seedkey` is an optional callable ``key_int = seedkey(seed_int, **ctx)``.
    ``ctx`` carries ``level`` and ``width`` (the seed's byte length) so a
    provider can rebuild leading-zero seeds exactly. Without it (or if it
    returns None) we stop after the seed and report ``no_key_provider``.
    Responses are correlated to `expect_header` when given.
    """
    result = request_seed(elm, level, wait=wait, expect_header=expect_header)
    if result["status"] != "ok":
        return result
    computed = compute_key(seedkey, result["level"], result["seed"])
    if computed["status"] != "ok":
        result["status"] = computed["status"]
        if computed["error"]:
            result["error"] = computed["error"]
        return result
    sent = send_security_key(elm, level, computed["key_hex"], wait=wait,
                             expect_header=expect_header)
    return {**result, **{key: sent[key] for key in
                         ("raw", "response_id", "status", "unlocked", "nrc", "nrc_text")},
            **({"reason": sent["reason"]} if "reason" in sent else {})}


def send_security_key(elm, level: int, key_hex: str, wait: float = 0.5,
                      expect_header: str | None = None) -> dict:
    """Send an already-computed key (``27 <level+1> <key>``) and read the ACK.

    Split out from :func:`security_access` for the held-seed policy: a front end
    reads one seed at preview time, holds it under a lease, and sends the key
    here **without** asking the ECU for a second seed (a second request can
    advance some modules' bad-attempt counter). No key computation happens here.
    """
    level = _check_level(level)
    key_hex = (key_hex or "").upper().removeprefix("0X")
    if not key_hex or len(key_hex) % 2 or not re.fullmatch(r"[0-9A-F]+", key_hex):
        raise ValueError("key must be non-empty even-length hex")
    request = "27%02X%s" % (level + 1, key_hex)
    result = _guarded_request(elm, request, "67%02X" % (level + 1), wait, expect_header,
                              level=level, key_hex=key_hex, unlocked=False)
    if result["status"] == "ok":
        result["status"] = "unlocked"
        result["unlocked"] = True
    elif result["status"] == "negative":
        result["status"] = "rejected"  # the ECU refused the key; it is not unlocked
    return result


def write_did(elm, did: int, data_hex: str, wait: float = 0.5,
              expect_header: str | None = None) -> dict:
    """UDS 0x2E WriteDataByIdentifier (see :func:`_guarded_request` for statuses)."""
    if not 0 <= did <= 0xFFFF:
        raise ValueError("DID must be 0..0xFFFF")
    data_hex = data_hex.upper()
    if not data_hex or len(data_hex) % 2 or not re.fullmatch(r"[0-9A-F]+", data_hex):
        raise ValueError("data must be non-empty even-length hex")
    # the acknowledgement is exactly 6E + DID
    return _guarded_request(elm, "2E%04X%s" % (did, data_hex), "6E%04X" % did, wait,
                            expect_header, exact=True, did="%04X" % did)


def routine_control(elm, rid: int, sub: int = 0x01, data_hex: str = "", wait: float = 0.5,
                    expect_header: str | None = None) -> dict:
    """UDS 0x31 RoutineControl (sub: 1 start, 2 stop, 3 request results)."""
    if not 0 <= rid <= 0xFFFF:
        raise ValueError("routine id must be 0..0xFFFF")
    if sub not in (1, 2, 3):
        raise ValueError("routine subfunction must be 1, 2 or 3")
    data_hex = (data_hex or "").upper()
    if len(data_hex) % 2 or (data_hex and not re.fullmatch(r"[0-9A-F]+", data_hex)):
        raise ValueError("routine data must be even-length hex")
    return _guarded_request(elm, "31%02X%04X%s" % (sub, rid, data_hex),
                            "71%02X%04X" % (sub, rid), wait, expect_header,
                            rid="%04X" % rid, sub=sub)
