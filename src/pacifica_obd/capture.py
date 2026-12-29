"""Whole-vehicle reads over UDS, shared by the CLI, the TUI and the web app.

Discovery, trouble codes per module, the identification block, the VIN, a full
snapshot, and the one place a dump/report dict is put together. Three rules hold
throughout:

* a module is always addressed through :func:`adapter.address_module`;
* adapter failures raise (or set ``aborted``), and never look like "found nothing";
* a result says when it is partial (``cancelled``) and which ``bus`` each row is
  from, because a request ID alone does not name a module.

``cancel`` is a ``threading.Event`` or None; ``progress`` a callable taking one dict.
No printing and no argparse here.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from typing import Iterable, Iterator

from pacifica_obd import pacifica_data
from pacifica_obd.adapter import AdapterError, address_module, configure_bus
from pacifica_obd.elm import Elm327Error
from pacifica_obd.obd_generic import found_codes, unread_codes
from pacifica_obd.profiles import (
    SCAN_END,
    SCAN_START,
    detect_powertrain,
    looks_like_vin,
    normalize_vin,
    resolve,
    response_id,
    year_from_vin,
)
from pacifica_obd.uds import (
    BUS_PROTOCOL,
    DEFAULT_PROBES,
    INFO_DIDS,
    count_dtcs,
    enter_session,
    is_counted,
    probe_ids_multi,
    read_did,
    read_dtcs,
    read_wait,
)

def bus_list(bus: str | Iterable[str]) -> list[str]:
    """``"both"`` / one bus / several, checked, as a list."""
    buses = list(BUS_PROTOCOL) if bus == "both" else [bus] if isinstance(bus, str) else list(bus)
    for one in buses:
        if one not in BUS_PROTOCOL:
            raise ValueError(f"unknown bus: {one!r}")
    return buses


def _stopped(cancel) -> bool:
    return cancel is not None and cancel.is_set()


def _note(progress, **event) -> None:
    if progress is not None:
        progress(event)


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #
def known_outside(bus: str) -> tuple[int, ...]:
    """Known modules on a bus that the default range misses, such as the body computer."""
    ids = {int(row["request"], 16) for row in pacifica_data.modules() if row.get("bus") == bus}
    return tuple(sorted(rid for rid in ids if not SCAN_START <= rid <= SCAN_END))


def probe_modules(elm, bus: str, *, start: int = SCAN_START, end: int = SCAN_END,
                  wait: float = 0.25, probes=DEFAULT_PROBES, cancel=None,
                  progress=None) -> Iterator[dict]:
    """Modules answering on ``bus`` (already selected), as they are found.

    The default range means "the whole car", so it includes :func:`known_outside`.
    """
    if end < start:
        raise ValueError("end must be >= start")
    extra = known_outside(bus) if (start, end) == (SCAN_START, SCAN_END) else ()
    return probe_ids_multi(elm, start, end, probes, wait, receive_id=response_id,
                           cancel=cancel, progress=progress, extra=extra)


def discover(elm, *, bus="can-c", start: int = SCAN_START, end: int = SCAN_END,
             timeout_ms: int = 100, probes=DEFAULT_PROBES, cancel=None,
             progress=None) -> dict:
    """``{buses, modules: [{bus, request_id, …}], powertrain, cancelled}``."""
    buses = bus_list(bus)
    modules: list[dict] = []
    for one in buses:
        if _stopped(cancel):
            break
        configure_bus(elm, one, timeout_ms)
        _note(progress, kind="bus", bus=one)
        for target in probe_modules(elm, one, start=start, end=end,
                                    wait=read_wait(timeout_ms), probes=probes, cancel=cancel,
                                    progress=progress):
            modules.append({"bus": one, **target})
            _note(progress, kind="found", bus=one, request_id=target["request_id"],
                  count=len(modules))
    return {"buses": buses, "modules": modules, "cancelled": _stopped(cancel),
            "powertrain": detect_powertrain({m["request_id"] for m in modules})}


def identify_modules(elm, modules: list[dict], *, timeout_ms: int = 100, cancel=None) -> None:
    """Add ``vin`` and ``part_number`` to :func:`discover` rows that report them.

    F190 can hold anything ("UNPROGRAMMED"), so only a real VIN is taken from it.
    """
    wait, selected = read_wait(timeout_ms), None
    for entry in modules:
        if _stopped(cancel):
            return
        if entry["bus"] != selected:
            selected = entry["bus"]
            configure_bus(elm, selected, timeout_ms)
        expected = open_module(elm, entry["request_id"], wait=wait)
        vin = vin_of([read_did(elm, 0xF190, wait, expect_header=expected)])
        part = read_did(elm, 0xF187, wait, expect_header=expected).get("ascii")
        entry.update({key: text for key, text in (("vin", vin), ("part_number", part)) if text})


# --------------------------------------------------------------------------- #
# one module (the bus is already selected)
# --------------------------------------------------------------------------- #
def open_module(elm, module, *, wait: float = 0.25) -> str | None:
    """Address a module and start an extended session; returns who should answer.

    For reads: a module that rejects the session usually still answers them.
    Writes go through :class:`diag_session.SessionKeeper` instead.
    """
    expected = address_module(elm, module)
    answered = enter_session(elm, None, wait)
    return expected or answered


def read_module_codes(elm, bus: str, module: str, *, wait: float = 0.25) -> dict:
    """``{bus, request_id, response_id, status, detail, raw, dtcs}`` for one module.

    ``status`` is ``ok`` | ``no_response`` | ``negative`` | ``not_supported`` |
    ``not_read`` (the adapter would not address it). ``dtcs`` means nothing unless it is ``ok``.
    """
    try:
        expected = open_module(elm, module, wait=wait)
    except AdapterError as exc:
        return {"bus": bus, "request_id": module, "response_id": None, "status": "not_read",
                "detail": str(exc), "raw": None, "dtcs": []}
    record = read_dtcs(elm, wait, expected)
    pacifica_data.enrich_dtcs(record["dtcs"])
    return {"bus": bus, "request_id": module, **record}


def read_identification(elm, bus: str, module: str, expected: str | None, *,
                        wait: float = 0.25, cancel=None) -> Iterator[dict]:
    """The identification block of the module already addressed, DID by DID."""
    for did in INFO_DIDS:
        if _stopped(cancel):
            return
        yield {**read_did(elm, did, wait, expect_header=expected), "module": module, "bus": bus}


# --------------------------------------------------------------------------- #
# all modules
# --------------------------------------------------------------------------- #
def _targets(elm, bus: str, module, start, end, timeout_ms, cancel, progress) -> list[str]:
    configure_bus(elm, bus, timeout_ms)
    if module is not None:
        return ["%03X" % (module if isinstance(module, int) else int(str(module), 16))]
    return [t["request_id"] for t in probe_modules(
        elm, bus, start=start, end=end, wait=read_wait(timeout_ms), cancel=cancel,
        progress=progress)]


def scan_codes(elm, *, bus="can-c", module=None, start: int = SCAN_START, end: int = SCAN_END,
               timeout_ms: int = 100, cancel=None, progress=None, results=None) -> dict:
    """Trouble codes of one module, or of every module that answers.

    ``{buses, modules: [read_module_codes…], total_dtcs, incomplete, cancelled}``.
    ``total_dtcs`` leaves out history and never-tested records, and is None when no
    module could be read. ``incomplete`` is True when any module failed or no
    module answered. Pass a list as ``results`` to keep what was read if the adapter is
    lost on the way.
    """
    buses = bus_list(bus)
    results = [] if results is None else results
    for one in buses:
        if _stopped(cancel):
            break
        for rid in _targets(elm, one, module, start, end, timeout_ms, cancel, progress):
            if _stopped(cancel):
                break
            record = read_module_codes(elm, one, rid, wait=read_wait(timeout_ms))
            results.append(record)
            _note(progress, kind="module", request_id=rid, bus=one, status=record["status"],
                  count=count_dtcs(record["dtcs"]) if record["status"] == "ok" else None)
    read = [record for record in results if record["status"] == "ok"]
    return {"buses": buses, "modules": results, "cancelled": _stopped(cancel),
            "incomplete": len(read) < len(results) or not results or _stopped(cancel),
            "total_dtcs": sum(count_dtcs(r["dtcs"]) for r in read) if read else None}


def scan_identification(elm, *, bus="can-c", module=None, start: int = SCAN_START,
                        end: int = SCAN_END, timeout_ms: int = 100, cancel=None,
                        progress=None) -> dict:
    """``{buses, modules: [DID records], vin, cancelled}`` (the F1xx block)."""
    buses, wait = bus_list(bus), read_wait(timeout_ms)
    records: list[dict] = []
    for one in buses:
        if _stopped(cancel):
            break
        for rid in _targets(elm, one, module, start, end, timeout_ms, cancel, progress):
            if _stopped(cancel):
                break
            expected = open_module(elm, rid, wait=wait)
            records += read_identification(elm, one, rid, expected, wait=wait, cancel=cancel)
            _note(progress, kind="module", request_id=rid, bus=one)
    return {"buses": buses, "modules": records, "vin": vin_of(records),
            "cancelled": _stopped(cancel)}


def vin_of(records: Iterable[dict]) -> str | None:
    """The first plausible VIN among DID records."""
    for record in records:
        if record.get("did") == "F190" and record.get("status") == "ok" \
                and looks_like_vin(record.get("ascii")):
            return record["ascii"].upper()
    return None


def agreed_vin(elm, modules: Iterable[tuple[str, str]], *, agree: int = 1,
               timeout_ms: int = 100, cancel=None) -> str | None:
    """The VIN that ``agree`` of these ``(bus, module)`` pairs report (``22 F190``).

    A used part can carry the VIN of the car it came from, so one module other than the
    engine computer does not prove which car this is.
    """
    votes: dict[str, int] = {}
    wait = read_wait(timeout_ms)
    for bus, module in modules:
        if _stopped(cancel):
            break
        configure_bus(elm, bus, timeout_ms)
        expected = open_module(elm, module, wait=wait)
        vin = vin_of([read_did(elm, 0xF190, wait, expect_header=expected)])
        if vin:
            votes[vin] = votes.get(vin, 0) + 1
            if votes[vin] >= agree:
                return vin
    return None


def read_uds_vin(elm, *, bus="both", timeout_ms: int = 100, cancel=None) -> str | None:
    """VIN from DID F190, asking each known module until one answers.

    The fallback when mode 09 is not served, as on many Pacifica Hybrids.
    """
    wait = read_wait(timeout_ms)
    for one in bus_list(bus):
        configure_bus(elm, one, timeout_ms)
        for row in pacifica_data.modules():
            if _stopped(cancel):
                return None
            if row.get("bus") != one:
                continue
            try:
                expected = address_module(elm, row["request"])
            except AdapterError:
                continue  # this ID was refused; the next may not be
            record = read_did(elm, 0xF190, wait, expect_header=expected)
            if record["status"] == "no_response":
                continue
            if record["status"] != "ok":  # some modules want a session first
                enter_session(elm, None, wait)
                record = read_did(elm, 0xF190, wait, expect_header=expected)
            vin = vin_of([record])
            if vin:
                return vin
    return None


# --------------------------------------------------------------------------- #
# full snapshot
# --------------------------------------------------------------------------- #
def capture_snapshot(elm, *, bus="can-c", start: int = SCAN_START, end: int = SCAN_END,
                     timeout_ms: int = 100, vin: str | None = None,
                     assumed_vin: str | None = None, allow_vin_mismatch: bool = False,
                     store=None, session_id: int | None = None, cancel=None,
                     progress=None) -> dict:
    """Modules, trouble codes and identification blocks, stored as they are read.

    ``vin`` is what the user typed; ``assumed_vin`` is one the app filled in (the last
    vehicle), which any VIN the car reports replaces. If the car contradicts ``vin``
    the scan stops with ``vin_mismatch`` set, unless ``allow_vin_mismatch``: storing
    one car's codes under another's VIN corrupts both histories.

    An adapter failure is returned as ``aborted``, with everything read so far kept.
    """
    buses, wait = bus_list(bus), read_wait(timeout_ms)
    typed = normalize_vin(vin)
    snapshot: dict = {"vin": typed, "buses": buses, "modules": [], "dtcs": [], "readings": [],
                      "aborted": None, "cancelled": False, "vin_mismatch": None,
                      "powertrain": None}
    reported: str | None = None
    try:
        for one in buses:
            if _stopped(cancel):
                break
            configure_bus(elm, one, timeout_ms)
            _note(progress, kind="bus", bus=one)
            for target in probe_modules(elm, one, start=start, end=end, wait=wait,
                                        cancel=cancel, progress=progress):
                module = {"bus": one, "request_id": target["request_id"],
                          "response_id": target.get("response_id"),
                          "kind": target.get("kind"), "vin": None, "part_number": None}
                # Listed before it is read, so a failure half way still shows it.
                snapshot["modules"].append(module)
                _capture_module(elm, snapshot, module, wait, store, session_id, cancel)
                _note(progress, kind="module", request_id=module["request_id"], bus=one,
                      modules=len(snapshot["modules"]))
                if module["vin"] and reported is None:
                    reported = module["vin"]
                    if typed and reported != typed:
                        snapshot["vin_mismatch"] = {"entered": typed, "reported": reported,
                                                    "module": module["request_id"], "bus": one}
                        if not allow_vin_mismatch:
                            raise AdapterError(
                                f"module {module['request_id']} reports a different VIN than "
                                "the one entered; stopped so two cars are not mixed up")
    except (AdapterError, Elm327Error) as exc:
        snapshot["aborted"] = str(exc)
    snapshot["cancelled"] = _stopped(cancel)
    if snapshot["cancelled"] and not snapshot["aborted"]:
        snapshot["aborted"] = "cancelled"
    snapshot["powertrain"] = detect_powertrain({m["request_id"] for m in snapshot["modules"]})
    if snapshot["vin_mismatch"] and not allow_vin_mismatch:
        snapshot["vin"] = None  # which car this is, is the open question
    else:
        snapshot["vin"] = typed or reported or normalize_vin(assumed_vin)
    if store is not None and snapshot["vin"]:
        store.upsert_vehicle(snapshot["vin"], powertrain=snapshot["powertrain"],
                             year=year_from_vin(snapshot["vin"]))
        # Rows were stored without a VIN until it was settled.
        store.backfill_vin(session_id, snapshot["vin"])
    return snapshot


def _capture_module(elm, snapshot, module, wait, store, session_id, cancel) -> None:
    bus, rid = module["bus"], module["request_id"]
    codes = read_module_codes(elm, bus, rid, wait=wait)
    snapshot["dtcs"].append(codes)
    if store is not None:
        store.add_dtcs(session_id, None, bus, rid, codes["dtcs"], codes["raw"],
                       read_status=codes["status"])
    if codes["status"] != "not_read":
        expected = address_module(elm, rid) or codes["response_id"]
        for record in read_identification(elm, bus, rid, expected, wait=wait, cancel=cancel):
            snapshot["readings"].append(record)
            if record["did"] == "F187" and record["status"] == "ok":
                module["part_number"] = record.get("ascii") or record.get("hex")
            module["vin"] = module["vin"] or vin_of([record])
            if store is not None:
                store.add_reading(session_id, None, bus, rid, record["did"], record.get("name"),
                                  record.get("hex"), record.get("ascii"), record["status"],
                                  record.get("raw"), category="module-info")
    if store is not None:
        store.add_module(session_id, None, bus, module)


# --------------------------------------------------------------------------- #
# the dump dict that report.py renders
# --------------------------------------------------------------------------- #
def tool_version() -> str:
    try:
        return version("pacifica-obd")
    except PackageNotFoundError:
        return "0"


def vehicle_section(vin: str | None, *, powertrain: str | None = None,
                    known: dict | None = None) -> dict:
    """``{vin, year, make, model, profile_id, powertrain}``; ``known`` is a stored row.

    The VIN alone cannot tell gas from hybrid, so ``powertrain`` stays None unless a
    hybrid module answered.
    """
    known = known or {}
    vin = normalize_vin(vin)
    powertrain = powertrain or known.get("powertrain")
    year = known.get("year") or year_from_vin(vin)
    profile = resolve(year=year, powertrain=powertrain) if vin or powertrain else None
    return {
        "vin": vin, "year": year,
        "make": known.get("make") or (profile.make if profile else None),
        "model": known.get("model") or (profile.model if profile else None),
        "profile_id": known.get("profile_id") or (profile.id if profile else None),
        "powertrain": powertrain,
    }


def assemble_dump(*, snapshot: dict | None = None, generic: dict | None = None,
                  adapter: dict | None = None, vin: str | None = None,
                  aborted: str | None = None, vehicle: dict | None = None,
                  generated_at: str | None = None) -> dict:
    """The one dump/report shape, from a :func:`capture_snapshot` result.

    Rows are joined on **(bus, request ID)**: the same ID can exist on both buses.
    Each module carries ``dtc_status``; ``generic["dtcs"]`` lists are None when not
    read. ``totals.dtcs`` counts a code that a module and the generic read both
    report once; it is None when nothing was read at all, and
    ``totals.unread_modules`` counts modules whose codes are unknown.
    """
    snapshot = snapshot or {}
    generic = dict(generic or {})
    generic["dtcs"] = generic.get("dtcs") or unread_codes()
    vin = normalize_vin(vin) or snapshot.get("vin")
    codes = {(r["bus"], r["request_id"]): r for r in snapshot.get("dtcs") or []}
    modules, readings = [], []
    identification: dict[tuple, dict] = {}
    for row in snapshot.get("readings") or []:
        value = {key: row.get(key) for key in ("name", "hex", "ascii", "status")}
        identification.setdefault((row["bus"], row["module"]), {})[row["did"]] = value
        readings.append({"bus": row["bus"], "module": row["module"], "did": row["did"], **value})
    for module in snapshot.get("modules") or []:
        key = (module["bus"], module["request_id"])
        record = codes.get(key) or {}
        entry = pacifica_data.module_row(module["request_id"]) or {}
        modules.append({
            "bus": module["bus"], "request_id": module["request_id"],
            "response_id": module.get("response_id"), "kind": module.get("kind"),
            "name": entry.get("name"),
            "dtc_status": record.get("status") or "not_read",
            "dtc_detail": record.get("detail"),
            "dtcs": record.get("dtcs") or [],
            "identification": identification.get(key, {}),
        })
    read = [module for module in modules if module["dtc_status"] == "ok"]
    # The engine computer answers both ways, so its codes are in both lists.
    listed = {dtc["code"] for module in read for dtc in module["dtcs"] if is_counted(dtc)}
    engine = found_codes(generic["dtcs"])
    nothing = not read and not engine and generic["dtcs"].get("total") is None
    return {
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": {"name": "pacifica-obd", "version": tool_version()},
        "adapter": adapter or {},
        "vehicle": vehicle or vehicle_section(vin, powertrain=snapshot.get("powertrain")),
        "generic": generic,
        "modules": modules,
        "readings": readings,
        "totals": {
            "modules": len(modules),
            "dtcs": None if nothing
            else len(engine - listed) + sum(count_dtcs(m["dtcs"]) for m in read),
            "readings": sum(1 for row in readings if row["status"] == "ok"),
            "unread_modules": len(modules) - len(read),
        },
        "aborted": aborted or snapshot.get("aborted"),
    }


def dump_from_session(store, session_id: int) -> dict | None:
    """Rebuild the dump of a stored session, or None if there is no such session.

    Only the newest read of each module counts when a session read it repeatedly.
    Live values and readiness are not stored, so those sections say "not read".
    """
    session = store.session(session_id)
    if session is None:
        return None
    newest: dict[tuple, dict] = {}
    for row in store.session_rows(session_id, "dtc_reads"):
        newest[(row["bus"], row["module"], row["kind"])] = row
    codes: dict[tuple, list[dict]] = {}
    for row in store.session_rows(session_id, "dtcs"):
        generic_row = row["bus"] == "obd"
        kind = (row["state"] if row["state"] in ("pending", "permanent") else "stored") \
            if generic_row else "uds"
        key = (row["bus"], row["module"], kind)
        if key in newest and row["ts"] < newest[key]["ts"]:
            continue  # from an earlier read of the same module
        record = {name: row.get(name) for name in ("code", "failure_type", "status", "state")}
        record["flags"] = _json_list(row.get("flags"))
        codes.setdefault(key, []).append(record)
    for rows in codes.values():
        pacifica_data.enrich_dtcs(rows)

    generic = unread_codes()
    for kind in generic["read"]:
        key = ("obd", "PCM", kind)
        status = newest[key]["status"] if key in newest else "ok" if key in codes else None
        if status:
            generic["read"][kind] = status
            generic[kind] = codes.get(key, [] if status == "ok" else None)
    if generic["read"]["stored"] == "ok":
        generic["total"] = len(found_codes(generic))

    modules = {(r["bus"], r["request_id"]): {
        "bus": r["bus"], "request_id": r["request_id"], "response_id": r.get("response_id"),
        "kind": r.get("kind")} for r in store.session_rows(session_id, "modules")}
    readings = {(r["bus"], r["module"], r["did"]): {
        "bus": r["bus"], "module": r["module"], "did": r["did"], "name": r.get("name"),
        "hex": r.get("value_hex"), "ascii": r.get("value_ascii"), "status": r.get("status")}
        for r in store.session_rows(session_id, "readings") if r.get("bus") != "obd"}
    for bus, module, *_rest in [*newest, *codes, *readings]:
        if bus != "obd":
            modules.setdefault((bus, module), {"bus": bus, "request_id": module})
    records = []
    for bus, module in modules:
        key = (bus, module, "uds")
        if key in newest:
            status, detail = newest[key]["status"], None
        elif key in codes:
            status, detail = "ok", None
        else:
            status, detail = "not_read", "no trouble-code read is recorded for this module"
        records.append({"bus": bus, "request_id": module, "status": status, "detail": detail,
                        "dtcs": codes.get(key, []) if status == "ok" else []})
    vin = session.get("vin")
    powertrain = _powertrain_of(modules)
    return assemble_dump(
        snapshot={"vin": vin, "modules": list(modules.values()), "dtcs": records,
                  "readings": list(readings.values()), "powertrain": powertrain},
        generic={"dtcs": generic}, generated_at=session.get("started_at"),
        vehicle=vehicle_section(vin, powertrain=powertrain,
                                known=store.vehicle(vin) if vin else None),
        aborted=_unfinished(session.get("status")))


def _unfinished(status: str | None) -> str | None:
    """Why a stored session may be missing results; None if it ran to the end."""
    if status in (None, "ok", "exit 0"):
        return None
    if status in ("interrupted", "cancelled"):
        return "the session was stopped before it finished"
    return "the session did not finish, or some reads failed"


def _powertrain_of(modules: Iterable[tuple[str, str]]) -> str | None:
    ids = []
    for _bus, module in modules:
        try:
            ids.append(int(module, 16))
        except (TypeError, ValueError):
            continue
    return detect_powertrain(ids)


def _json_list(text) -> list:
    try:
        value = json.loads(text) if text else []
    except ValueError:
        return []
    return value if isinstance(value, list) else [value]
