"""What the assistant is told about the car: stored facts, chosen and laid out in code.

The codes come from the newest scan of the control modules and the newest read of the
engine codes, never from two different cars, and each says when it was read and what it
left out. Every number says whether it was read: a count is null when nothing answered,
never 0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from pacifica_obd import verdict
from pacifica_obd.capture import dump_from_session
from pacifica_obd.obd_generic import found_codes
from pacifica_obd.profiles import SCAN_END, SCAN_START
from pacifica_obd.uds import count_dtcs, is_counted
from pacifica_obd.web import errors
from pacifica_obd.web.ai import prompts

__all__ = ["Evidence", "NEEDS_VEHICLE", "Sources", "code_report", "combined_dump", "compare",
           "gather", "last_two_sessions", "pretrip_verdict", "select", "settle"]

#: Characters per item. Together they stay below what one pack may hold.
CODES_LIMIT, SESSION_LIMIT, ITEM_LIMIT = 16_000, 24_000, 6_000
#: The most serious first, so that shortening a long list drops the least important.
_STATE_ORDER = ("active", "permanent", "stored", "pending", "history", "not_tested")
#: How far back to look for another scan of the same car.
_DEPTH = 40
#: From this age on, a scan is called old.
_FRESH = timedelta(days=1)
#: An engine read this much older than a scan of the engine computer is outdated by it.
_SAME_VISIT = timedelta(hours=1)
#: What starts a scan of the modules, also when nothing came of it.
_SCAN_COMMANDS = ("check", "dtc-all", "capture", "dump")
_NETWORKS = {"can-c": "main", "can-ihs": "comfort"}
_WHOLE_CAR = ["%03X" % SCAN_START, "%03X" % SCAN_END]
_SEVERITY = (verdict.READY, verdict.INCOMPLETE, verdict.ATTENTION, verdict.DO_NOT_DRIVE)

NEEDS_VEHICLE = ("diagnose", "report", "compare", "pretrip", "explain")


@dataclass
class Sources:
    """The stored sessions one question is answered from; both can be the same one."""

    modules: dict | None = None
    engine: dict | None = None
    #: What to know about them: a newer scan that failed, another car, their age.
    notes: list[str] = field(default_factory=list)
    #: True when the user named the session: then nothing else is added to it.
    chosen: bool = False

    @property
    def main(self) -> dict | None:
        return self.modules or self.engine

    @property
    def main_id(self) -> int | None:
        return self.main["id"] if self.main else None

    @property
    def engine_id(self) -> int | None:
        return self.engine["id"] if self.engine else None


@dataclass
class Evidence:
    items: list[dict] = field(default_factory=list)
    sources: Sources = field(default_factory=Sources)
    #: What was used, for the screen and the model: ``{what, session_id, started_at, …}``.
    used: list[dict] = field(default_factory=list)
    compared: dict | None = None
    flags: list[str] = field(default_factory=list)
    verdict: dict | None = None

    def add(self, eid: str, label: str, tool: str, data, *, source: str = "local-db",
            limit: int = ITEM_LIMIT) -> None:
        self.items.append({"id": eid, "label": label, "tool": tool, "data": data,
                           "source": source, "limit": limit})

    @property
    def scope(self) -> dict | None:
        """For the screen to name what was used, and when that was read."""
        main = self.sources.main
        if main is None:
            return None
        return {"session_id": main["id"], "started_at": main["started_at"],
                "sources": self.used, "notes": self.sources.notes, "compared": self.compared}


# --------------------------------------------------------------------------- #
# which stored reads
# --------------------------------------------------------------------------- #
def _time(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _age(value) -> str:
    moment = _time(value)
    if moment is None:
        return "age unknown"
    hours = int((datetime.now(timezone.utc) - moment).total_seconds() // 3600)
    if hours < 1:
        return "less than an hour ago"
    number, unit = (hours, "hour") if hours < 24 else (hours // 24, "day")
    return f"{number} {unit}{'' if number == 1 else 's'} ago"


def _when(value) -> str:
    moment = _time(value)
    return f"{moment.astimezone():%d %b %Y %H:%M} ({_age(value)})" if moment else "unknown date"


def without_ages(value):
    """``value`` without the "(2 hours ago)" that :func:`_when` puts after a date, for what
    is kept: read again later it would be wrong. The date itself stays."""
    if isinstance(value, str):
        return _DATED_AGE.sub(r"\1", value)
    if isinstance(value, dict):
        return {key: without_ages(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [without_ages(item) for item in value]
    return value


_DATED_AGE = re.compile(r"(\d{2} \S+ \d{4} \d{2}:\d{2}) \([^()]*\)")
#: How the note on old reads ends; it is about the moment of the answer only.
AGE_NOTE = ". Scan again to see how the car is now."


def _agree(vins: set[str]) -> bool:
    """True if these can all be one car: an older version could store part of a VIN."""
    whole = max(vins, key=len, default="")
    return all(vin in whole for vin in vins)


def _cars(store, session: dict) -> set[str]:
    """The VINs a session can belong to: its own, else those seen right around it."""
    if session["vin"]:
        return {session["vin"]}
    return {vin for vin in store.neighbour_vins(session["id"]) if vin}


def _one_car(store, *sessions: dict) -> bool:
    """False when these sessions are, or could be, from different cars."""
    if len({session["id"] for session in sessions}) == 1:
        return True
    return _agree(set().union(*(_cars(store, session) for session in sessions)))


def select(store, session_id: int | None = None) -> Sources:
    """The session the user named, else the newest reads of the car read last.

    Reading only the engine codes makes a session too, and so does the live screen;
    neither may hide the last scan of the modules.
    """
    if session_id is not None:
        session = store.session(int(session_id))
        if session is None:
            raise errors.not_found(f"no session {session_id}", code="session_not_found")
        found = Sources(session, session, chosen=True)
        newer = next((row for row in store.sessions_with_codes("modules", _DEPTH)
                      if row["id"] > session["id"] and _one_car(store, row, session)), None)
        if newer:
            found.notes.append("This is not the newest scan. A newer one was made on "
                               f"{_when(newer['started_at'])}.")
        return found
    newest = store.latest_session_with_codes()
    if newest is None:
        # Nothing was read, but a scan that failed still says what did not answer.
        newest = next(iter(store.sessions(1)), None)
        return Sources(newest, newest)
    scans = store.sessions_with_codes("modules", _DEPTH)
    found = Sources(*(next((row for row in rows if _one_car(store, row, newest)), None)
                      for rows in (scans, store.sessions_with_codes("engine", _DEPTH))))
    after = found.modules["id"] if found.modules else 0
    if found.modules and found.engine and not found.modules["vin"]:
        apart = [_time(row["started_at"]) for row in (found.modules, found.engine)]
        if None in apart or abs(apart[0] - apart[1]) > _FRESH:
            found.notes.append("The module scan did not record which car it was; it is taken to "
                               "be the same car as the engine codes.")
    unclear = next((row for row in scans
                    if row["id"] > after and not _agree(_cars(store, row))), None)
    if unclear:
        found.notes.append(f"The module scan of {_when(unclear['started_at'])} was left out: it "
                           "is not known which car it was. Scan this car again.")
    failed = next((row for row in store.sessions(_DEPTH)
                   if row["id"] > after and row["command"] in _SCAN_COMMANDS and row["ended_at"]
                   and not row["read_module_codes"]), None)
    if failed:
        found.notes.append(f"The scan of {_when(failed['started_at'])} could not read any "
                           "module.")
    connected = store.neighbour_vins(newest["id"])[1]
    if not _agree(_cars(store, newest) | ({connected} if connected else set())):
        found.notes.append("Another car was connected after this was read.")
    return found


def combined_dump(store, sources: Sources) -> dict | None:
    """One dump: the modules of one session with the engine codes of the other."""
    if sources.main is None:
        return None
    dump = dump_from_session(store, sources.main["id"])
    if dump and sources.engine and sources.engine_id != sources.main["id"]:
        engine = dump_from_session(store, sources.engine_id)
        dump["generic"] = {**dump["generic"], "dtcs": engine["generic"]["dtcs"]}
        read = [module for module in dump["modules"] if module["dtc_status"] == "ok"]
        listed = {dtc["code"] for module in read for dtc in module["dtcs"] if is_counted(dtc)}
        dump["totals"] = {**dump["totals"], "dtcs": sum(count_dtcs(m["dtcs"]) for m in read)
                          + len(found_codes(dump["generic"]["dtcs"]) - listed)}
    return dump


def _asked(session: dict) -> dict:
    """The networks and addresses a scan was asked for, as far as that was recorded."""
    try:
        args = json.loads(session.get("args") or "{}")
        ids = [args.get("module"), args.get("module")] if args.get("module") is not None \
            else [args.get("start"), args.get("end")]
        span = ["%03X" % (one if isinstance(one, int) else int(str(one), 16))
                for one in ids if one is not None]
    except (AttributeError, TypeError, ValueError):
        return {}
    out: dict = {}
    if args.get("bus") == "both" or args.get("bus") in _NETWORKS:
        out["buses"] = list(_NETWORKS) if args["bus"] == "both" else [args["bus"]]
    if len(span) == 2:
        out["range"] = span
    return out


def _unfinished(session: dict, dump: dict) -> bool:
    return bool(dump.get("aborted")) or not session.get("ended_at")


def _gaps(session: dict, dump: dict) -> list[str]:
    """What a scan of the modules left out, in plain words."""
    asked = _asked(session)
    span, buses = asked.get("range") or _WHOLE_CAR, asked.get("buses") or list(_NETWORKS)
    failed = sum(1 for module in dump["modules"] if module["dtc_status"] != "ok")
    return [text for text, true in (
        ("it did not finish, or some reads failed", _unfinished(session, dump)),
        (f"only the {_NETWORKS.get(buses[0])} network ({buses[0]}) was scanned", len(buses) == 1),
        (f"only module {span[0]} was read" if span[0] == span[1] else
         f"only module addresses {span[0]} to {span[1]} were scanned", span != _WHOLE_CAR),
        (f"{failed} module{'' if failed == 1 else 's'} could not be read", failed)) if true]


def _is_full(modules: list[dict], *, unfinished: bool, buses=None, span=None) -> bool:
    """True for a finished scan of the whole car in which the vital modules answered."""
    read = {str(m.get("request_id")).upper() for m in modules
            if (m.get("dtc_status") or m.get("status")) == "ok"}
    return (not unfinished and set(_NETWORKS) <= set(buses or (m.get("bus") for m in modules))
            and (span or _WHOLE_CAR) == _WHOLE_CAR and set(verdict.REQUIRED) <= read)


def _scan_is_full(session: dict, dump: dict) -> bool:
    asked = _asked(session)
    return _is_full(dump["modules"], unfinished=_unfinished(session, dump),
                    buses=asked.get("buses"), span=asked.get("range"))


def _older_findings(store, session: dict, read: set[tuple], *, before: int | None = None,
                    unchecked: list[str] = ()) -> list[tuple[dict, list[dict]]]:
    """``[(session, modules)]``: modules with codes that were not read again since.

    ``read`` holds the ``(bus, module)`` pairs of the newest scan. A scan of the whole
    car replaces everything before it, so the search ends there, except for the
    ``unchecked`` modules: no scan could read those since.
    """
    seen, out, whole = set(read), [], False
    for row in store.sessions_with_codes("modules", _DEPTH):
        if (before is not None and row["id"] >= before) or not _one_car(store, row, session):
            continue
        dump = dump_from_session(store, row["id"])
        modules = [m for m in dump["modules"] if m["dtc_status"] == "ok"
                   and not {(m["bus"], m["request_id"]), (None, m["request_id"])} & seen
                   and (not whole or m["request_id"] in unchecked)]
        seen |= {(m["bus"], m["request_id"]) for m in modules}
        faulty = [m for m in modules if any(d.get("state") != "not_tested" for d in m["dtcs"])]
        if faulty:
            out.append((row, faulty))
        whole = whole or _scan_is_full(row, dump)
        if whole and set(unchecked) <= {module for _bus, module in seen}:
            break
    return out


def _state_rank(row: dict) -> int:
    state = row.get("state")
    return _STATE_ORDER.index(state) if state in _STATE_ORDER else len(_STATE_ORDER)


def _generic_rows(generic: dict) -> list[dict]:
    """One row per code of the generic read; it may be stored and permanent at once."""
    rows: dict[str, dict] = {}
    for kind in ("stored", "permanent", "pending"):
        for dtc in generic.get(kind) or []:
            rows.setdefault(dtc["code"], {"code": dtc["code"], "state": kind,
                                          "meaning": dtc.get("description")})
    return list(rows.values())


def code_report(dump: dict) -> dict:
    """The trouble codes of one session: totals first, then one short row per code."""
    generic = (dump.get("generic") or {}).get("dtcs") or {}
    modules = dump.get("modules") or []
    read = [module for module in modules if module["dtc_status"] == "ok"]
    rows = [{"module": module["request_id"], "name": module.get("name"), "code": dtc["code"],
             "state": dtc.get("state"), "meaning": dtc.get("description")}
            for module in read for dtc in module["dtcs"] if dtc.get("state") != "not_tested"]
    return {
        "codes_total": (dump.get("totals") or {}).get("dtcs"),
        "modules_read": len(read),
        "modules_without_codes": [module["request_id"] for module in read
                                  if not count_dtcs(module["dtcs"])],
        "modules_not_read": [{"module": module["request_id"], "name": module.get("name"),
                              "why": module["dtc_status"]}
                             for module in modules if module["dtc_status"] != "ok"],
        "generic_obd_read": generic.get("read"),
        "generic_obd_codes": _generic_rows(generic),
        "note": "a total of null, or a module under modules_not_read, means unknown, not clean;"
                " a generic_obd_read status other than ok means that list may be incomplete",
        "module_codes": sorted(rows, key=_state_rank),
    }


def _session_report(dump: dict) -> dict:
    """What was read besides the codes: the control modules and their part numbers."""
    return {
        "read_at": dump.get("generated_at"),
        "stopped_early": dump.get("aborted"),
        "totals": dump.get("totals"),
        "modules": [{
            "module": module["request_id"], "bus": module["bus"], "name": module.get("name"),
            "codes": count_dtcs(module["dtcs"]) if module["dtc_status"] == "ok" else None,
            "identification": {
                (value.get("name") or did): value.get("ascii") or value.get("hex")
                for did, value in module["identification"].items()
                if did != "F190" and value.get("status") == "ok"},
        } for module in dump.get("modules") or []],
    }


# --------------------------------------------------------------------------- #
# comparing two sessions
# --------------------------------------------------------------------------- #
def compare(store, a: int, b: int) -> dict:
    """What changed from session ``a`` to ``b``, only where both of them looked.

    Without the difference in totals: it also counts what only one of them read.
    """
    from pacifica_obd.web.reports import compare_sessions

    dumps = []
    for session_id in (a, b):
        dump = dump_from_session(store, int(session_id))
        if dump is None:
            raise errors.not_found(f"no session {session_id}", code="session_not_found")
        dumps.append(dump)
    result = compare_sessions(*dumps)
    return {"before": {"session_id": int(a), "started_at": dumps[0]["generated_at"]},
            "after": {"session_id": int(b), "started_at": dumps[1]["generated_at"]},
            **{key: value for key, value in result.items()
               if key not in ("a", "b", "totals_delta")}}


def last_two_sessions(store) -> tuple[int, int] | None:
    """The newest module scan of the car read last, and the one before it that it can be
    compared to. A read of the engine codes alone is not a scan."""
    newest = select(store).modules
    if newest is None or not newest["read_module_codes"]:
        return None
    for session in store.sessions_with_codes("modules", _DEPTH):
        if session["id"] < newest["id"] and _one_car(store, session, newest) \
                and compare(store, session["id"], newest["id"])["comparable"]:
            return session["id"], newest["id"]
    return None


# --------------------------------------------------------------------------- #
# the pre-trip verdict
# --------------------------------------------------------------------------- #
def pretrip_verdict(dump: dict | None, checks: dict | None = None, asked: dict | None = None
                    ) -> dict:
    """:func:`pacifica_obd.verdict.assess` for a check, or for stored reads.

    ``checks`` holds results that were just read (the arguments of ``assess``). A
    stored session has no readiness, so on its own it can never be READY. ``asked`` is
    the scope of the stored scan, so that what it left out is named.
    """
    if checks is None:
        modules = (dump or {}).get("modules") or []
        stopped = bool((dump or {}).get("aborted"))
        checks = {
            "discovery": {"modules": modules, "cancelled": stopped, **(asked or {})}
            if modules else None,
            "dtcs": {"modules": [{**module, "status": module["dtc_status"]}
                                 for module in modules], "cancelled": stopped}
            if modules else None,
            "generic": dump["generic"]["dtcs"] if dump else None,
        }
    try:
        return verdict.assess(checks.get("discovery"), checks.get("dtcs"),
                              checks.get("generic"), checks.get("readiness"))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise errors.validation("checks does not hold the results of a pre-trip check") from exc


def _rank(result: dict) -> int:
    return _SEVERITY.index(result["level"])


def _add_faults(result: dict, other: dict, source: str) -> dict:
    """``result`` with the faults of an earlier read added, each with where it is from."""
    if _rank(other) < _SEVERITY.index(verdict.ATTENTION):
        return result
    worse = _rank(other) > _rank(result)
    reasons = [f"{source}: {reason}" for reason in other["reasons"]]
    return {**result, **(other if worse else {}), "missing": result["missing"],
            "unchecked": result["unchecked"],
            "reasons": reasons + result["reasons"] if worse else result["reasons"] + reasons}


def _other_car(store, earlier: dict | None, session: dict | None) -> bool:
    """True if the earlier verdict is known to be about another car than ``session``."""
    known = earlier and earlier.get("session_id")
    before = store.session(known) if known else None
    if not before or not session:
        return False
    cars = _cars(store, before), _cars(store, session)
    return all(cars) and not any(_agree({one, two}) for one in cars[0] for two in cars[1])


def settle(earlier: dict | None, current: dict | None) -> dict | None:
    """The verdict that holds in a conversation that already had one.

    The worse of the two, unless the later one is from a scan of the whole car: a
    narrower look cannot take back a fault that was found.
    """
    earlier = without_ages(earlier)
    if not earlier or not current or earlier["level"] == current["level"]:
        return current or earlier
    before, now = _time(earlier.get("at")), _time(current.get("at"))
    if current.get("full") and now and (before is None or now > before):
        return current
    # Nothing was read since a whole check, which also knows what is not stored.
    stands = (before and earlier.get("full") and (now is None or now <= before)
              and datetime.now(timezone.utc) - before < _FRESH)
    if not stands and _rank(current) > _rank(earlier):
        return current
    note = "It is from earlier in this conversation; a new check of the whole car can change it"
    return {**earlier, "based_on": list(dict.fromkeys([*earlier.get("based_on", []), note]))}


def _codes_of(modules: list[dict], generic: dict | None) -> list[dict]:
    """Every current code with its module, for the safety flags."""
    rows = [{**dtc, "module": module.get("request_id")}
            for module in modules for dtc in module.get("dtcs") or [] if is_counted(dtc)]
    return rows + [{**dtc, "module": None} for dtc in (generic or {}).get("stored") or []]


def _judge(store, pack: Evidence, dump: dict | None, checks: dict | None,
           checks_at: datetime | None) -> dict:
    """The verdict on everything known, dated; also sets the safety flags.

    ``at`` and ``full`` say how new it is and whether the whole car was scanned, for
    :func:`settle`; ``based_on`` says the same to the user.
    """
    sources = pack.sources
    scan, engine = sources.modules, sources.engine
    scan_at = _time(scan["started_at"]) if scan and scan["read_module_codes"] else None
    engine_at = _time(engine["started_at"]) if engine and engine["read_codes"] else None
    generic = dump["generic"]["dtcs"] if dump else None
    if checks is not None and checks_at and scan_at and scan_at > checks_at:
        checks = None
        sources.notes.append("The modules were scanned again after the check on the Dashboard, "
                             "so the newer scan is used.")
    if checks is not None:
        if checks_at and engine_at and engine_at > checks_at:
            checks = {**checks, "generic": generic}
        result = pretrip_verdict(None, checks)
        scanned = checks.get("dtcs") or {}
        modules, generic = scanned.get("modules") or [], checks.get("generic")
        full = _is_full(modules, unfinished=bool(scanned.get("cancelled")),
                        buses=scanned.get("buses"), span=scanned.get("range"))
        at = checks_at
        based_on = ["The check run on the Dashboard"
                    + (f" on {_when(checks_at.isoformat())}" if checks_at else "")]
        if checks_at is None and dump:
            # It is not known which is newer, so neither may hide a fault of the other.
            stored = pretrip_verdict(dump)
            if _rank(stored) > _rank(result):
                result = _add_faults(result, stored,
                                     f"Stored scan of {_when(sources.main['started_at'])}")
    else:
        modules = dump["modules"] if dump else []
        engine_read = any(m["request_id"] == "7E0" and m["dtc_status"] == "ok" for m in modules)
        outdated = bool(scan_at and engine_at and engine_read
                        and scan_at - engine_at > _SAME_VISIT)
        if outdated:
            dump = {**dump, "generic": {**dump["generic"], "dtcs": None}}
            generic = None
        result = pretrip_verdict(dump, asked=_asked(scan) if scan else None)
        if outdated:
            result["missing"].append("The engine codes were last read on "
                                     f"{_when(engine['started_at'])}, before the module scan")
        full = bool(scan_at) and _scan_is_full(scan, dump)
        at = max((moment for moment in (scan_at, engine_at) if moment), default=None)
        based_on = [f"{row['what']} read on {_when(row['started_at'])}"
                    + (f"; {', '.join(row['gaps'])}" if row["gaps"] else "")
                    for row in pack.used]
    older = []
    # READY can leave out a module that cannot report codes; an older scan may have had some.
    if sources.main and not sources.chosen and (result["level"] != verdict.READY
                                                or result["unchecked"]):
        read = {(m.get("bus"), str(m.get("request_id") or "").upper()) for m in modules
                if (m.get("dtc_status") or m.get("status")) == "ok"}
        older = _older_findings(store, sources.main, read,
                                before=None if checks is not None else sources.main_id,
                                unchecked=result["unchecked"])
    for session, found in older:
        # The vital modules are filled in, so that only what was found is judged here.
        judged = [{**m, "status": "ok"} for m in found] + [
            {"request_id": rid, "status": "ok", "dtcs": []}
            for rid in verdict.REQUIRED if rid not in {m["request_id"] for m in found}]
        result = _add_faults(
            result, verdict.assess(None, {"modules": judged}),
            f"Not read again since {_when(session['started_at'])}")
    if older:
        pack.add("E7", "Codes of an older scan, in modules that were not read since",
                 "read_module_dtcs", [{
                     "session_id": session["id"], "read_at": session["started_at"],
                     "age": _age(session["started_at"]),
                     "module_codes": [{"module": m["request_id"], "name": m.get("name"),
                                       "code": dtc["code"], "state": dtc.get("state"),
                                       "meaning": dtc.get("description")}
                                      for m in found for dtc in m["dtcs"]
                                      if dtc.get("state") != "not_tested"],
                 } for session, found in older], limit=CODES_LIMIT)
    pack.flags = prompts.safety_flags(_codes_of(
        [*modules, *(module for _session, found in older for module in found)], generic))
    return {**result, "at": at.isoformat() if at else None, "full": full, "based_on": based_on}


# --------------------------------------------------------------------------- #
# the pack
# --------------------------------------------------------------------------- #
def _used(sources: Sources, dump: dict | None) -> list[dict]:
    """What the codes are from: one entry, or one for each of the two reads."""
    def entry(what: str, session: dict, gaps: list[str]) -> dict:
        return {"what": what, "session_id": session["id"], "started_at": session["started_at"],
                "age": _age(session["started_at"]), "gaps": gaps}

    scan, engine = sources.modules, sources.engine
    out = []
    if scan and scan["read_module_codes"]:
        out.append(entry("Module codes", scan, _gaps(scan, dump)))
    if engine and engine["read_codes"] \
            and any(status == "ok" for status in dump["generic"]["dtcs"]["read"].values()):
        out.append(entry("Engine codes", engine, []))
    return out


def gather(backend, store, task: str | None, *, session_id: int | None = None, selection=None,
           a: int | None = None, b: int | None = None, checks: dict | None = None,
           checks_at: str | None = None, earlier: dict | None = None) -> Evidence:
    """Collect the evidence for one question. ``backend`` answers the cached tool reads.

    ``checks_at`` says when ``checks`` was read. ``earlier`` is the verdict this
    conversation already had.
    """
    pack = Evidence()
    if task == "compare":
        if (a is None) != (b is None):
            raise errors.validation("choose two sessions to compare, or none for the last two")
        pair = (int(a), int(b)) if a is not None else last_two_sessions(store)
        if pair is None:
            raise errors.ApiError(
                "nothing_to_compare", "validation",
                "there are no two scans of this car that can be compared yet; scan it again first",
                http_status=400)
        session_id = pair[1] if a is not None else None
    sources = pack.sources = select(store, session_id)
    main = sources.main
    backend.sources = sources
    dump = combined_dump(store, sources)
    pack.used = _used(sources, dump) if dump else []
    old = [row for row in pack.used if (moment := _time(row["started_at"]))
           and datetime.now(timezone.utc) - moment > _FRESH]
    if old:
        sources.notes.append("The " + " and the ".join(
            f"{row['what'].lower()} were read {row['age']}" for row in old)
            + AGE_NOTE)

    pack.add("E1", "Adapter/connection status", "get_adapter_status",
             backend.call("get_adapter_status", {}))
    pack.add("E2", "Vehicle", "get_vehicle_context", backend.call("get_vehicle_context", {}))
    # Before E3: it may add a note about which of the reads is the newest.
    judged = _judge(store, pack, dump, checks, _checked_at(checks_at)) \
        if main is not None or checks is not None or task == "pretrip" else None
    if main is None:
        pack.add("E3", "Where the evidence comes from", "list_sessions",
                 {"note": "nothing has been read from a car yet"})
    else:
        pack.add("E3", "Where the evidence comes from (stored reads)", "list_sessions", {
            "session_id": main["id"], "started_at": main["started_at"],
            "what": main["command"], "status": main["status"], "reads": pack.used,
            "notes": sources.notes
            + ([] if main["vin"] else ["this session has no VIN; it is taken to be the car that "
                                       "was connected around that time"]),
            "note": "everything below was read then, not now; say so if it matters, and say "
                    "what the gaps of a scan are"})
    if selection:
        pack.add("E4", "What the user selected", "explain_selection", selection)
    if dump is not None:
        pack.add("E5", "Trouble codes", "read_module_dtcs", code_report(dump), limit=CODES_LIMIT)
    if task == "compare":
        difference = compare(store, *pair)
        pack.compared = {key: difference[key] for key in ("before", "after")}
        pack.add("E6", "What changed between two sessions", "compare_sessions", difference,
                 limit=CODES_LIMIT)
    if task == "report" and dump is not None:
        pack.add("E8", "Everything read in this session", "get_session", _session_report(dump),
                 limit=SESSION_LIMIT)
    if judged:
        judged["session_id"] = sources.main_id
    # A verdict is about one car. A session the user picked is judged on its own.
    if judged and (sources.chosen or _other_car(store, earlier, main)):
        earlier = None
    pack.verdict = settle(earlier, judged)
    if pack.verdict:
        pack.add("E9", "Pre-trip verdict (computed, final)", "pretrip_verdict", pack.verdict)
    if pack.flags:
        pack.add("E10", "Safety flags (computed, final)", "safety_flags", {"flags": pack.flags})
    return pack


def _checked_at(value: str | None) -> datetime | None:
    """When the browser says a check was made; never in the future."""
    moment = _time(value) if value else None
    return min(moment, datetime.now(timezone.utc)) if moment else None
