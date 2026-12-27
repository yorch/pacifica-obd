"""The pre-trip verdict: one pure function behind every front end.

``DO_NOT_DRIVE``  a fault that is active now in the airbag, brake or steering
                  system, or an active engine misfire
``ATTENTION``     any other trouble code or a lit warning lamp
``INCOMPLETE``    nothing bad was found, but part of the check could not be read
``READY``         everything was read and it is clean

Missing data never lowers a fault that was found, and is always listed. This is a
reading of trouble codes, not an inspection: it cannot see tyres or worn brakes.
"""

from __future__ import annotations

import re

from pacifica_obd import pacifica_data
from pacifica_obd.profiles import SCAN_END, SCAN_START
from pacifica_obd.uds import dtc_state

READY, ATTENTION, DO_NOT_DRIVE, INCOMPLETE = "READY", "ATTENTION", "DO_NOT_DRIVE", "INCOMPLETE"

#: Dataset ECU names of the modules a fault in which makes the car unsafe.
SAFETY_ECUS = {
    "airbag": frozenset({"ORC_PN", "OCM_PN"}),
    "brake": frozenset({"ABS_PN", "ABSO_PN", "EBCM_PN"}),
    "steering": frozenset({"EPS_PN"}),
}

#: Used only when the module is unknown, or the code came from the generic read:
#: SAE J2012 code ranges that belong to those systems.
_SAFETY_RANGES = {
    "airbag": ((0xB0000, 0xB00FF),),
    "brake": ((0xC0000, 0xC0050), (0xC0060, 0xC0076), (0xC0079, 0xC0130),
              (0xC1000, 0xC1249)),
    "steering": ((0xC0051, 0xC005F), (0xC0131, 0xC05FF), (0xC060B, 0xC0614)),
}
#: Every one of these cars has these four, so silence from one is a gap in the check.
#: A related module (occupant classification, brake booster) does not stand in for it.
REQUIRED = {"744": "airbag controller", "747": "brake controller (ABS)",
            "75A": "power steering controller", "7E0": "engine computer"}
#: Plain names where the dataset's own is long: it lists every engine family for 7E0.
_NAMES = {"7E0": "Engine computer"}
_CODE = re.compile(r"[PCBU][0-9A-F]{4}")

_STATUS_TEXT = {
    "no_response": "did not answer", "negative": "refused the request",
    "not_supported": "does not support reading trouble codes, so it cannot be checked",
    "not_read": "was not read",
}
_KIND_TEXT = {"stored": "stored engine codes", "pending": "pending engine codes",
              "permanent": "permanent engine codes"}


def is_misfire(code) -> bool:
    """P0300 (random misfire) to P0314 (single cylinder, not specified)."""
    text = str(code or "").upper()
    return bool(_CODE.fullmatch(text)) and "P0300" <= text <= "P0314" and text[1:].isdigit()


def safety_system(code, module=None) -> str | None:
    """``airbag`` | ``brake`` | ``steering`` if this code is about one of them.

    A known module decides by itself. The code's own range is only used when it is
    not known who reported it.
    """
    ecu = pacifica_data.ecu_for_request(module) if module else None
    if ecu:
        return next((name for name, ecus in SAFETY_ECUS.items() if ecu in ecus), None)
    text = str(code or "").upper()
    if not _CODE.fullmatch(text) or text[0] not in "BC":
        return None
    number = int(text, 16)
    return next((name for name, spans in _SAFETY_RANGES.items()
                 if any(low <= number <= high for low, high in spans)), None)


def _module_name(module) -> str:
    name = _NAMES.get(module) or (pacifica_data.module_row(module) or {}).get("name")
    return f"{name} ({module})" if name else f"module {module}"


def _code_text(dtc: dict) -> str:
    text = dtc.get("description") or pacifica_data.dtc_text(dtc.get("code"))
    return f"{dtc.get('code')} ({text})" if text else str(dtc.get("code"))


def assess(discovery: dict | None = None, dtcs: dict | None = None,
           generic: dict | None = None, readiness: dict | None = None) -> dict:
    """``{"level", "reasons": [str], "missing": [str]}`` for one pre-trip check.

    ``discovery``  ``{"modules": [{"request_id"}], "cancelled"}``, optionally with the
                   ``buses`` and ``range`` it covered
    ``dtcs``       ``{"modules": [{"request_id", "status", "dtcs"}], "cancelled"}``
    ``generic``    :func:`obd_generic.read_codes`
    ``readiness``  :func:`obd_generic.read_readiness`

    Pass None for a part that failed or was skipped; it is then reported missing.
    """
    danger: list[str] = []
    attention: list[str] = []
    notes: list[str] = []
    missing: list[str] = []

    read = _assess_modules(dtcs, danger, attention, notes, missing)
    _check_coverage(discovery, dtcs, read, missing)
    _assess_generic(generic, dtcs, danger, attention, missing)
    _assess_readiness(readiness, generic, attention, notes, missing)

    if danger:
        level = DO_NOT_DRIVE
    elif attention:
        level = ATTENTION
    else:
        level = INCOMPLETE if missing else READY
    unique = dict.fromkeys
    return {"level": level, "reasons": list(unique(danger + attention + notes)),
            "missing": list(unique(missing))}


def _assess_modules(dtcs, danger, attention, notes, missing) -> set[str]:
    """Sort every module's codes; returns the modules that were really read."""
    read: set[str] = set()
    for record in (dtcs or {}).get("modules") or []:
        module = str(record.get("request_id") or "").upper()
        name = _module_name(module)
        status = record.get("status") or "not_read"
        if status != "ok":
            missing.append(f"{name} {_STATUS_TEXT.get(status, 'could not be read')}")
            continue
        read.add(module)
        for dtc in record.get("dtcs") or []:
            state = dtc.get("state") or dtc_state(dtc.get("status"))
            system = safety_system(dtc.get("code"), module)
            what = f"{_code_text(dtc)} in {name}"
            if state == "not_tested":
                continue
            if state == "active" and system:
                danger.append(f"Active {system} fault: {what}")
            elif state == "active" and is_misfire(dtc.get("code")):
                danger.append(f"Active engine misfire: {what}")
            elif state == "history":
                attention.append(f"Past fault, not active now: {what}")
            elif state == "pending":
                attention.append(f"Possible fault, not confirmed yet: {what}")
            else:
                attention.append(f"{'Active' if state == 'active' else 'Stored'} fault: {what}")
    return read


def _check_coverage(discovery, dtcs, read: set[str], missing) -> None:
    if discovery is None:
        missing.append("The search for control modules was not completed")
    if dtcs is None:
        missing.append("Module trouble codes were not read")
    if (discovery or {}).get("cancelled") or (dtcs or {}).get("cancelled"):
        missing.append("The check was stopped before it finished")
    found = {str(m.get("request_id") or "").upper()
             for m in (discovery or {}).get("modules") or []}
    if discovery is not None and not found and not read:
        missing.append("No control module answered")
        return
    if dtcs is None:
        return
    asked = {str(m.get("request_id") or "").upper() for m in dtcs.get("modules") or []}
    missing += [f"{_module_name(module)} was not read" for module in sorted(found - asked)]
    missing += [f"The {name} ({module}) did not answer"
                for module, name in REQUIRED.items() if module not in found | asked]
    _check_scope(dtcs if discovery is None else discovery, missing)


def _check_scope(scan: dict, missing) -> None:
    """Name what a scan left out, if it says which buses and addresses it covered."""
    buses = scan.get("buses")
    if buses:
        missing += [f"The {name} network ({bus}) was not checked"
                    for bus, name in (("can-c", "main"), ("can-ihs", "comfort"))
                    if bus not in buses]
    span = scan.get("range")
    if span and span != ["%03X" % SCAN_START, "%03X" % SCAN_END]:
        missing.append(f"Only module addresses {span[0]} to {span[1]} were checked")


def _assess_generic(generic, dtcs, danger, attention, missing) -> None:
    if generic is None:
        missing.append("Engine trouble codes were not read")
        return
    read = generic.get("read") or {}
    for kind, text in _KIND_TEXT.items():
        status = read.get(kind) or ("ok" if generic.get(kind) is not None else "not_read")
        if status == "ok" or (status == "not_supported" and kind != "stored"):
            continue
        missing.append(f"The {text} could not be read"
                       + (" completely" if generic.get(kind) else ""))
    # Mode 03 has no "active now" bit. If a module reported the same code with one,
    # trust that; otherwise assume the worst.
    inactive, active, reported = set(), set(), set()
    for record in (dtcs or {}).get("modules") or []:
        for dtc in record.get("dtcs") or []:
            state = dtc.get("state") or dtc_state(dtc.get("status"))
            (active if state == "active" else inactive).add(dtc.get("code"))
            if state != "not_tested" and (record.get("status") or "not_read") == "ok":
                reported.add(dtc.get("code"))
    for dtc in generic.get("stored") or []:
        code = dtc.get("code")
        if code in reported:
            continue  # already listed with the module that owns it
        now = code in active or code not in inactive
        system = safety_system(code)
        if now and is_misfire(code):
            danger.append(f"Engine misfire: {_code_text(dtc)}")
        elif now and system:
            danger.append(f"Stored {system} fault: {_code_text(dtc)}")
        else:
            attention.append(f"Stored engine code: {_code_text(dtc)}")
    stored = {dtc.get("code") for dtc in generic.get("stored") or []}
    for kind, text in (("pending", "Possible fault, not confirmed yet"),
                       ("permanent", "Permanent code, clears itself after a repair")):
        attention += [f"{text}: {_code_text(dtc)}" for dtc in generic.get(kind) or []
                      if dtc.get("code") not in stored]


def _assess_readiness(readiness, generic, attention, notes, missing) -> None:
    if not readiness or readiness.get("available") is False:
        missing.append("Emissions readiness could not be read")
        return
    if readiness.get("mil"):
        attention.append("The check-engine light is on")
    count, stored = readiness.get("dtc_count") or 0, (generic or {}).get("stored")
    if stored is not None and count > len({dtc.get("code") for dtc in stored}):
        missing.append(f"The car reports {count} stored code(s), but not all of them "
                       "could be listed")
    waiting = sum(1 for m in readiness.get("monitors") or [] if not m.get("complete"))
    if waiting:
        notes.append(f"{waiting} emissions self-test(s) not finished yet. This affects an "
                     "emissions inspection, not safety")
