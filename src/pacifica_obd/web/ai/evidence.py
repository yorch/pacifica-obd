"""What the assistant is told about the car: stored facts, chosen and laid out in code.

Everything comes from **one** stored session, so that an old scan or another car can
never pass for the one in question, and every number says whether it was read: a count
is null when nothing answered, never 0.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pacifica_obd import verdict
from pacifica_obd.capture import dump_from_session
from pacifica_obd.uds import count_dtcs, is_counted
from pacifica_obd.web import errors
from pacifica_obd.web.ai import prompts

__all__ = ["Evidence", "NEEDS_VEHICLE", "code_report", "compare", "default_session",
           "gather", "last_two_sessions", "pretrip_verdict", "scope_of"]

#: Characters per item. Together they stay below what one pack may hold.
CODES_LIMIT, SESSION_LIMIT, ITEM_LIMIT = 16_000, 24_000, 6_000
#: The most serious first, so that shortening a long list drops the least important.
_STATE_ORDER = ("active", "permanent", "stored", "pending", "history", "not_tested")
#: How far back to look for a session that can be compared.
_COMPARE_DEPTH = 40

NEEDS_VEHICLE = ("diagnose", "report", "compare", "pretrip", "explain")


@dataclass
class Evidence:
    items: list[dict] = field(default_factory=list)
    session: dict | None = None
    flags: list[str] = field(default_factory=list)
    verdict: dict | None = None

    def add(self, eid: str, label: str, tool: str, data, *, source: str = "local-db",
            limit: int = ITEM_LIMIT) -> None:
        self.items.append({"id": eid, "label": label, "tool": tool, "data": data,
                           "source": source, "limit": limit})

    @property
    def scope(self) -> dict | None:
        """``{session_id, started_at}``, for the screen to name what was used."""
        if self.session is None:
            return None
        return {"session_id": self.session["id"], "started_at": self.session["started_at"]}


def default_session(store) -> dict | None:
    """The newest session that really read codes, else the newest of any kind.

    Opening the live screen also makes a session; it must not hide the last scan.
    """
    return store.latest_session_with_codes() or next(iter(store.sessions(1)), None)


def scope_of(store, session_id: int | None) -> dict | None:
    if session_id is None:
        return default_session(store)
    session = store.session(int(session_id))
    if session is None:
        raise errors.not_found(f"no session {session_id}", code="session_not_found")
    return session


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
    """The newest session with codes and the one before it that it can be compared to."""
    newest = store.latest_session_with_codes()
    if newest is None:
        return None
    for session in store.sessions(_COMPARE_DEPTH):
        if session["id"] < newest["id"] and session["read_codes"] \
                and session["vin"] == newest["vin"] \
                and compare(store, session["id"], newest["id"])["comparable"]:
            return session["id"], newest["id"]
    return None


# --------------------------------------------------------------------------- #
# the pre-trip verdict
# --------------------------------------------------------------------------- #
def pretrip_verdict(dump: dict | None, checks: dict | None = None) -> dict:
    """:func:`pacifica_obd.verdict.assess` for a check, or for a stored session.

    ``checks`` holds results that were just read (the arguments of ``assess``). A
    stored session has no readiness, so on its own it can never be READY.
    """
    if checks is None:
        modules = (dump or {}).get("modules") or []
        stopped = bool((dump or {}).get("aborted"))
        checks = {
            "discovery": {"modules": modules, "cancelled": stopped} if modules else None,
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


def _codes_of(dump: dict | None, checks: dict | None) -> list[dict]:
    """Every current code with its module, for the safety flags."""
    if checks is not None:
        modules = (checks.get("dtcs") or {}).get("modules") or []
        generic = checks.get("generic") or {}
    else:
        modules = (dump or {}).get("modules") or []
        generic = ((dump or {}).get("generic") or {}).get("dtcs") or {}
    rows = [{**dtc, "module": module.get("request_id")}
            for module in modules for dtc in module.get("dtcs") or [] if is_counted(dtc)]
    return rows + [{**dtc, "module": None} for dtc in generic.get("stored") or []]


# --------------------------------------------------------------------------- #
# the pack
# --------------------------------------------------------------------------- #
def gather(backend, store, task: str | None, *, session_id: int | None = None, selection=None,
           a: int | None = None, b: int | None = None, checks: dict | None = None) -> Evidence:
    """Collect the evidence for one question. ``backend`` answers the cached tool reads."""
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
        session_id = pair[1]
    pack.session = scope_of(store, session_id)
    scope_id = pack.session["id"] if pack.session else None
    backend.session_id = scope_id
    dump = dump_from_session(store, scope_id) if scope_id is not None else None

    pack.add("E1", "Adapter/connection status", "get_adapter_status",
             backend.call("get_adapter_status", {}))
    pack.add("E2", "Vehicle", "get_vehicle_context", backend.call("get_vehicle_context", {}))
    if pack.session is None:
        pack.add("E3", "Where the evidence comes from", "list_sessions",
                 {"note": "nothing has been read from a car yet"})
    else:
        pack.add("E3", "Where the evidence comes from (one stored session)", "list_sessions", {
            "session_id": scope_id, "started_at": pack.session["started_at"],
            "what": pack.session["command"], "status": pack.session["status"],
            "note": "everything below was read then, not now; say so if it matters"})
    if selection:
        pack.add("E4", "What the user selected", "explain_selection", selection)
    if dump is not None:
        pack.add("E5", "Trouble codes", "read_module_dtcs", code_report(dump), limit=CODES_LIMIT)
    if task == "compare":
        pack.add("E6", "What changed between two sessions", "compare_sessions",
                 compare(store, *pair), limit=CODES_LIMIT)
    if task == "report" and dump is not None:
        pack.add("E8", "Everything read in this session", "get_session", _session_report(dump),
                 limit=SESSION_LIMIT)
    if task == "pretrip":
        pack.verdict = pretrip_verdict(dump, checks)
        pack.add("E9", "Pre-trip verdict (computed, final)", "pretrip_verdict", pack.verdict)
    pack.flags = prompts.safety_flags(_codes_of(dump, checks))
    if pack.flags:
        pack.add("E10", "Safety flags (computed, final)", "safety_flags", {"flags": pack.flags})
    return pack
