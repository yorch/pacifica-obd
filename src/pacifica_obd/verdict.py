"""The pre-trip verdict: one pure function behind every front end.

``DO_NOT_DRIVE``  a fault that is active now in the airbag, brake or steering
                  system, or an active engine misfire
``ATTENTION``     any other trouble code or a lit warning lamp
``INCOMPLETE``    nothing bad was found, but part of the check could not be read
``READY``         everything was read and it is clean. A comfort module that has no
                  trouble-code service at all does not prevent it, but is named

Missing data never lowers a fault that was found, and is always listed. This is a
reading of trouble codes, not an inspection: it cannot see tyres or worn brakes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pacifica_obd import pacifica_data
from pacifica_obd.profiles import SCAN_END, SCAN_START
from pacifica_obd.uds import dtc_state

READY, ATTENTION, DO_NOT_DRIVE, INCOMPLETE = "READY", "ATTENTION", "DO_NOT_DRIVE", "INCOMPLETE"

#: Each level in the words every front end shows.
LEVEL_TEXT = {READY: "Ready to drive", ATTENTION: "Needs attention",
              DO_NOT_DRIVE: "Do not drive", INCOMPLETE: "Not fully checked"}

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
#: Comfort equipment. If one of these says it has no trouble-code service, no check can
#: ever read it, and it cannot make the car unsafe: it is named, but is not a gap. A list
#: of what may be left out, so a module that is unknown or new here stays a gap.
COMFORT_ECUS = frozenset({
    "RADIO_PN", "ICS_PN", "AMP_PN", "ANC_PN", "DCSD_PN", "VRM_PN", "EOMR_PN", "EDM_PN",  # media
    "HVAC_PN", "HVACR_PN",                                                             # climate
    "MSM_PN", "MSMP_PN", "HSM_PN", "FSM_PN",                                           # seats
    "DDM_PN", "PDM_PN", "DMRL_PN", "DMRR_PN", "PSDML_PN", "PSDMR_PN", "PLGM_PN",       # doors
})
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


def module_name(module) -> str:
    name = _NAMES.get(module) or (pacifica_data.module_row(module) or {}).get("name")
    return f"{name} ({module})" if name else f"module {module}"


def _code_text(dtc: dict) -> str:
    text = dtc.get("description") or pacifica_data.dtc_text(dtc.get("code"))
    return f"{dtc.get('code')} ({text})" if text else str(dtc.get("code"))


def _never_reports(record: dict) -> bool:
    """True for comfort equipment that says it has no trouble-code service.

    Only the reply ``7F 19 11`` says so. NRC 12 is not enough: that module has the
    service, but not this way of asking. Nor is a status without the reply it came from,
    or an answer on another network than the module is known on: that is some other module.
    """
    row = pacifica_data.module_row(record.get("request_id") or "") or {}
    return (record.get("status") == "not_supported"
            and record.get("raw") == "7F1911" and not record.get("dtcs")
            and row.get("ecu") in COMFORT_ECUS and record.get("bus") == row.get("bus"))


def assess(discovery: dict | None = None, dtcs: dict | None = None,
           generic: dict | None = None, readiness: dict | None = None) -> dict:
    """``{"level", "reasons", "missing", "next_steps"}`` (lists of text) for one check.

    ``unchecked`` lists the request IDs of the comfort modules that cannot report codes;
    ``reasons`` names them in words.

    ``discovery``  ``{"modules": [{"request_id"}], "cancelled"}``, optionally with the
                   ``buses`` and ``range`` it covered
    ``dtcs``       ``{"modules": [{"bus", "request_id", "status", "raw", "dtcs"}],
                   "cancelled"}``; ``failed`` if an error cut the scan short
    ``generic``    :func:`obd_generic.read_codes`
    ``readiness``  :func:`obd_generic.read_readiness`

    Pass None for a part that failed or was skipped; it is then reported missing.
    """
    danger: list[str] = []
    attention: list[str] = []
    notes: list[str] = []
    missing: list[str] = []
    todo = _Todo()

    read = _assess_modules(dtcs, danger, attention, notes, missing, todo)
    _check_coverage(discovery, dtcs, read, missing, todo)
    _assess_generic(generic, dtcs, danger, attention, missing, todo)
    _assess_readiness(readiness, generic, attention, notes, missing, todo)

    unchecked = list(dict.fromkeys(str(record["request_id"]).upper()
                                   for record in (dtcs or {}).get("modules") or []
                                   if _never_reports(record)))
    if unchecked:
        names = [module_name(module) for module in unchecked]
        clean = not (danger or attention or missing)
        notes.append(("Every other module that answered was read and has no trouble code. "
                      if clean else "")
                     + "Not checked, because this comfort equipment cannot report trouble codes: "
                     + _listed(names, len(names)))

    if danger:
        level = DO_NOT_DRIVE
    elif attention:
        level = ATTENTION
    else:
        level = INCOMPLETE if missing else READY
    unique = dict.fromkeys
    return {"level": level, "reasons": list(unique(danger + attention + notes)),
            "missing": list(unique(missing)), "unchecked": unchecked,
            "next_steps": _next_steps(level, bool(missing), todo)}


def modules_with_codes(dtcs: dict | None) -> set[str]:
    """The modules of a scan that listed a fault, now or in the past."""
    return {str(record.get("request_id") or "").upper()
            for record in (dtcs or {}).get("modules") or [] for dtc in record.get("dtcs") or []
            if (dtc.get("state") or dtc_state(dtc.get("status"))) != "not_tested"}


#: The levels that say something was found, by how bad it is.
_FOUND = {ATTENTION: 1, DO_NOT_DRIVE: 2}


def settles(result: dict, modules: set[str]) -> bool:
    """Whether ``result`` can say what became of the faults of an earlier check.

    ``modules`` are those that had codes then (:func:`modules_with_codes`). A check with a
    gap cannot, nor one in which such a module can no longer report codes.
    """
    return not result["missing"] and not modules & set(result["unchecked"])


def still_stands(result: dict, level: str, modules: set[str]) -> bool:
    """Whether an earlier, worse check of the same car still counts after ``result``.

    The web app does the same in ``scans.js``.
    """
    return not settles(result, modules) and _FOUND.get(level, 0) > _FOUND.get(result["level"], 0)


@dataclass
class _Todo:
    """What the findings ask of the owner; :func:`_next_steps` puts it into words."""

    danger: list[str] = field(default_factory=list)  # airbag | brake | steering | misfire
    soon: bool = False     # a fault that is there now or was confirmed
    later: bool = False    # only past, unconfirmed or already repaired
    silent: bool = False   # no module answered at all
    stopped: bool = False
    narrow: bool = False   # one network, or part of the addresses
    retry: list[str] = field(default_factory=list)     # modules another try may read
    no_service: list[str] = field(default_factory=list)  # modules that never will

    def note(self, system: str | None) -> None:
        """A past or unconfirmed fault: it can wait, unless it is in a safety system."""
        if system:
            self.soon = True
        else:
            self.later = True


_DANGER_STEP = {
    "airbag": "The airbags may not work in a crash. Have the airbag system repaired first.",
    "brake": "The brakes, ABS or stability control may not work as they should. Have them "
             "repaired first.",
    "steering": "The power steering may fail. Have it repaired first.",
    "misfire": "A misfire can cost power on the road and damage the exhaust. Have the engine "
               "repaired first.",
}


def _next_steps(level: str, gaps: bool, todo: _Todo) -> list[str]:
    """One plain line per thing to do, the most urgent first. Never says it is safe to drive."""
    steps = []
    if level == DO_NOT_DRIVE:
        steps.append("Leave the car parked. Have it looked at where it stands, or have it towed "
                     "to a workshop.")
        steps += [_DANGER_STEP[kind] for kind in dict.fromkeys(todo.danger)]
    elif todo.soon:
        steps.append("Have the fault checked soon, before a long trip. If the car drives, brakes "
                     "or sounds different, or a warning light flashes, stop and get help.")
    elif todo.later:
        steps.append("This can usually wait for the next workshop visit. Check the car again in "
                     "a few days; if the code is back, have it checked soon.")
    if todo.silent:
        steps.append("Turn the ignition on, make sure the adapter is pushed in fully, then check "
                     "the car again.")
    elif todo.stopped:
        steps.append("Check the car again and let the check run to the end.")
    elif todo.narrow:
        steps.append("Check the whole car, on both networks.")
    elif todo.retry:
        steps.append(f"Turn the ignition on and check the car again: {_listed(todo.retry)} "
                     "could not be read. If that stays so, have a workshop read it.")
    elif gaps and not todo.no_service:
        steps.append("Turn the ignition on and check the car again: part of it could not be read.")
    if todo.no_service:
        steps.append(f"This tool cannot read the codes of {_listed(todo.no_service)}. A workshop "
                     "can.")
    return steps or ["No trouble codes to act on. This check cannot see tyres, brake wear, lights "
                     "or fluids, so look at those yourself."]


def _listed(names: list[str], limit: int = 4) -> str:
    names = list(dict.fromkeys(names))
    more = len(names) - limit
    if more > 0:
        return f"{', '.join(names[:limit])} and {more} more"
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def _assess_modules(dtcs, danger, attention, notes, missing, todo) -> set[str]:
    """Sort every module's codes; returns the modules that were really read."""
    read: set[str] = set()
    for record in (dtcs or {}).get("modules") or []:
        module = str(record.get("request_id") or "").upper()
        name = module_name(module)
        status = record.get("status") or "not_read"
        if _never_reports(record):
            continue
        if status != "ok":
            missing.append(f"{name} {_STATUS_TEXT.get(status, 'could not be read')}")
            (todo.no_service if status == "not_supported" else todo.retry).append(name)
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
                todo.danger.append(system)
            elif state == "active" and is_misfire(dtc.get("code")):
                danger.append(f"Active engine misfire: {what}")
                todo.danger.append("misfire")
            elif state == "history":
                attention.append(f"Past fault, not active now: {what}")
                todo.note(system)
            elif state == "pending":
                attention.append(f"Possible fault, not confirmed yet: {what}")
                todo.note(system)
            else:
                attention.append(f"{'Active' if state == 'active' else 'Stored'} fault: {what}")
                todo.soon = True
    return read


def _check_coverage(discovery, dtcs, read: set[str], missing, todo) -> None:
    if discovery is None:
        missing.append("The search for control modules was not completed")
    if dtcs is None:
        missing.append("Module trouble codes were not read")
    stopped = todo.stopped = bool((discovery or {}).get("cancelled")
                                  or (dtcs or {}).get("cancelled"))
    if stopped:
        missing.append("The check was stopped before it finished")
    elif (dtcs or {}).get("failed"):
        missing.append("The search for control modules was not completed")
    cut = stopped or bool((dtcs or {}).get("failed"))
    found = {str(m.get("request_id") or "").upper()
             for m in (discovery or {}).get("modules") or []}
    if discovery is not None and not found and not read:
        if not cut:  # a check cut short at once asked nobody
            missing.append("No control module answered")
            todo.silent = True
        return
    if dtcs is None:
        todo.silent = not found and not stopped
        return
    asked = {str(m.get("request_id") or "").upper() for m in dtcs.get("modules") or []}
    for module in sorted(found - asked):
        missing.append(f"{module_name(module)} was not read")
        todo.retry.append(module_name(module))
    for module, name in REQUIRED.items():
        if module not in found | asked:
            missing.append(f"The {name} ({module}) "
                           + ("was not read" if cut else "did not answer"))
            todo.retry.append(f"the {name} ({module})")
    _check_scope(dtcs if discovery is None else discovery, missing, todo)


def _check_scope(scan: dict, missing, todo) -> None:
    """Name what a scan left out, if it says which buses and addresses it covered."""
    before = len(missing)
    buses = scan.get("buses")
    if buses:
        missing += [f"The {name} network ({bus}) was not checked"
                    for bus, name in (("can-c", "main"), ("can-ihs", "comfort"))
                    if bus not in buses]
    span = scan.get("range")
    if span and span != ["%03X" % SCAN_START, "%03X" % SCAN_END]:
        missing.append(f"Only module addresses {span[0]} to {span[1]} were checked")
    todo.narrow = len(missing) > before


def _assess_generic(generic, dtcs, danger, attention, missing, todo) -> None:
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
            todo.danger.append("misfire")
        elif now and system:
            danger.append(f"Stored {system} fault: {_code_text(dtc)}")
            todo.danger.append(system)
        else:
            attention.append(f"Stored engine code: {_code_text(dtc)}")
            todo.soon = True
    stored = {dtc.get("code") for dtc in generic.get("stored") or []}
    for kind, text in (("pending", "Possible fault, not confirmed yet"),
                       ("permanent", "Permanent code, clears itself after a repair")):
        for dtc in generic.get(kind) or []:
            if dtc.get("code") not in stored:
                attention.append(f"{text}: {_code_text(dtc)}")
                todo.note(safety_system(dtc.get("code")))


def _assess_readiness(readiness, generic, attention, notes, missing, todo) -> None:
    if not readiness or readiness.get("available") is False:
        missing.append("Emissions readiness could not be read")
        return
    if readiness.get("mil"):
        attention.append("The check-engine light is on")
        todo.soon = True
    count, stored = readiness.get("dtc_count") or 0, (generic or {}).get("stored")
    if stored is not None and count > len({dtc.get("code") for dtc in stored}):
        missing.append(f"The car reports {count} stored code(s), but not all of them "
                       "could be listed")
    waiting = sum(1 for m in readiness.get("monitors") or [] if not m.get("complete"))
    if waiting:
        notes.append(f"{waiting} emissions self-test(s) not finished yet. This affects an "
                     "emissions inspection, not safety")
