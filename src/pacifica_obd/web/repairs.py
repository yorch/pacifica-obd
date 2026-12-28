"""Before/after repair comparison: which codes a repair changed, in words that hold up.

Pure: works on two stored dumps. The words matter as much as the diff. A code that is
no longer reported may have been cleared, or its test may not have run again yet, so
nothing here ever says "fixed".
"""

from __future__ import annotations

from pacifica_obd.uds import is_counted
from pacifica_obd.web.reports import codes_by_module

#: Strongest first: how one side is described when several lists report the same code.
_RANK = ("active", "stored", "permanent", "pending", "history")

STILL, NEW, UNKNOWN, INACTIVE, GONE = "still_there", "new", "cant_tell", "not_active", "gone"
CATEGORIES = (STILL, NEW, UNKNOWN, INACTIVE, GONE)

UNTESTED = ("Not reported now, but the car has not tested that part again yet, so it cannot be "
            "said whether the fault is gone.")
_PERMANENT = ("The car keeps this one by itself. It goes away only after the car has tested "
              "that part again and found it good.")


def _present(records: dict) -> dict[tuple, dict]:
    """Records that say something happened; "its test has not run" is not a fault."""
    return {key: record for key, record in records.items()
            if is_counted(record) or record["state"] == "history"}


def _answers_obd(source: tuple[str, str]) -> bool:
    try:
        return source[0] == "can-c" and 0x7E0 <= int(source[1], 16) <= 0x7E7
    except ValueError:
        return False


def _strongest(states) -> str | None:
    known = [state for state in _RANK if state in states]
    return known[0] if known else None


def _items(before: dict, after: dict) -> list[dict]:
    """One item per code and module, with what every list said about it on each side.

    The engine computer reports the same fault as a module and in the generic lists.
    Those are one fault, so a generic code joins the module that names it too. The list
    does not say which module it means: it joins one, never several, or it would hide that
    one of them lost or gained the code.
    """
    items: dict[tuple, dict] = {}

    def add(key, side, source, record):
        item = items.setdefault(key, {
            "bus": key[0], "module": key[1], "code": key[2], "failure_type": key[3] or None,
            "description": None, "before": {}, "after": {}})
        item["description"] = item["description"] or record.get("description")
        item[side][source] = record["state"]

    sides = (("before", before), ("after", after))
    for side, modules in sides:
        for source, records in modules.items():
            if source[0] != "obd":
                for (code, failure), record in _present(records).items():
                    add((*source, code, failure), side, source, record)
    owners: dict[str, list[tuple]] = {}
    for key in items:
        if _answers_obd(key[:2]):
            owners.setdefault(key[2], []).append(key)
    own = {key: {side: set(item[side].values()) for side, _modules in sides}
           for key, item in items.items()}

    def owner(code: str, side: str) -> tuple:
        named = sorted(owners.get(code) or [])
        counted = [key for key in named if own[key][side] - {"history"}]
        return (counted or named or [("obd", "PCM", code, "")])[0]

    for side, modules in sides:
        for source, records in modules.items():
            if source[0] == "obd":
                for (code, _failure), record in _present(records).items():
                    add(owner(code, side), side, source, record)
    return list(items.values())


def current_codes(dump: dict) -> list[dict]:
    """The codes of one scan, an engine fault once, each with its strongest ``state``."""
    codes = codes_by_module(dump, partial=True)
    return [{**{key: item[key] for key in ("bus", "module", "code", "failure_type",
                                           "description")},
             "state": _strongest(item["after"].values())} for item in _items({}, codes)]


def _untested(item: dict, modules: dict) -> bool:
    """The module lists the code only because its test has not run since the last reset."""
    record = modules.get((item["bus"], item["module"]), {}).get(
        (item["code"], item["failure_type"] or ""))
    return bool(record) and record["state"] == "not_tested"


def _missing(item: dict, side: str, modules: dict) -> str | None:
    """Why a side has no state: ``not_tested``, ``not_read``, or ``not_reported`` (read)."""
    if item[side]:
        return None
    if _untested(item, modules):
        return "not_tested"
    other = item["after" if side == "before" else "before"]
    return "not_reported" if all(source in modules for source in other) else "not_read"


def _judge(item: dict, before: dict, after: dict) -> tuple[str, str | None]:
    old, new = _strongest(item["before"].values()), _strongest(item["after"].values())
    if new is None and _untested(item, after):
        return UNKNOWN, UNTESTED
    if new is None:
        # Every list that named the code must have been read again before it is "gone".
        if all(source in after for source in item["before"]):
            return GONE, None
        return UNKNOWN, "The module could not be read in the second scan."
    if new == "history":
        return INACTIVE, None
    note = _PERMANENT if set(item["after"].values()) == {"permanent"} else None
    if old == "history":
        return NEW, "It was only a past fault before."
    if old is not None:
        return STILL, note
    if _untested(item, before):
        return UNKNOWN, "Its test had not run in the first scan, so it may not be new."
    if any(source in before for source in item["after"]):
        return NEW, note
    return UNKNOWN, "The module could not be read in the first scan, so it may not be new."


def _count(number: int, noun: str = "code") -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _headline(counts: dict[str, int], unread: int, untested: int,
              before_total: int) -> tuple[str, str]:
    """``(tone, words)``; the worst thing first."""
    if counts[STILL]:
        text = f"{_count(counts[STILL])} still there"
        return "crit" if counts[NEW] else "warn", (
            f"{text}, and {counts[NEW]} new" if counts[NEW] else text)
    if counts[NEW]:
        return "warn", f"{_count(counts[NEW])} new since the repair started"
    if untested and untested == counts[UNKNOWN] and not unread:
        return "info", f"Too early to tell: {_count(untested)} not tested again yet"
    if counts[UNKNOWN] or unread:
        return "warn", "Not everything could be compared"
    if counts[INACTIVE]:
        return "info", "Not active now, but the car remembers past faults"
    if counts[GONE]:
        return "info", "The codes are gone. That is not proof of a repair yet"
    return "info", "No codes before and none now" if not before_total else "Nothing changed"


def assess(before: dict, after: dict, *, readiness: dict | None = None,
           cleared: bool = False, same_car: bool | None = True) -> dict:
    """Compare the scan before a repair with the newest one after it.

    ``same_car`` None means that one side did not name its car. ``cleared`` says that
    this app cleared codes between the two.
    """
    old, new = codes_by_module(before), codes_by_module(after)
    # A half-read list can show that a code is there; only a whole one that it is not.
    seen_old, seen_new = (codes_by_module(dump, partial=True) for dump in (before, after))
    if not set(old) & set(new):
        return {"comparable": False, "tone": "warn", "rows": [], "counts": {},
                "headline": "These two scans cannot be compared", "not_compared": [],
                "warnings": ["No module had its trouble codes read in both scans."],
                "next_steps": ["Turn the ignition on and scan again."], "unfinished": []}
    rows = []
    for item in _items(seen_old, seen_new):
        category, note = _judge(item, old, new)
        rows.append({**{key: item[key] for key in (
            "bus", "module", "code", "failure_type", "description")},
            "category": category, "note": note,
            "before_missing": _missing(item, "before", old),
            "after_missing": _missing(item, "after", new),
            "before": _strongest(item["before"].values()),
            "after": _strongest(item["after"].values())})
    rows.sort(key=lambda row: (CATEGORIES.index(row["category"]), row["bus"], row["module"],
                               row["code"]))
    counts = {name: sum(row["category"] == name for row in rows) for name in CATEGORIES}
    # Generic lists are named "PCM stored" and so on; only modules mean something here.
    modules = {(m["bus"], m["request_id"]) for d in (before, after) for m in d["modules"]}
    skipped = sorted(key for key in modules if not (key in old and key in new))
    engine_skipped = any(key[0] == "obd" and not (key in old and key in new)
                         for key in set(seen_old) | set(seen_new))

    warnings = []
    if same_car is None:
        warnings.append("One of the scans did not say which car it is from, so make sure that "
                        "both are of the same car.")
    if engine_skipped:
        warnings.append("Some of the engine's own code lists were read in only one of the scans.")
    for name, dump in (("before", before), ("after", after)):
        if dump.get("aborted"):
            warnings.append(f"The \"{name}\" scan did not finish.")
    untested = sum(row["note"] == UNTESTED for row in rows)
    tone, headline = _headline(counts, len(skipped) + engine_skipped, untested,
                               sum(row["before"] is not None for row in rows))
    unfinished = [monitor["name"] for monitor in (readiness or {}).get("monitors") or []
                  if not monitor["complete"]]
    return {"comparable": True, "tone": tone, "headline": headline, "rows": rows,
            "counts": counts, "warnings": warnings, "unfinished": unfinished,
            "not_compared": [{"bus": bus, "module": module} for bus, module in skipped],
            "next_steps": _next_steps(counts, unfinished, bool(skipped), untested, cleared)}


def _next_steps(counts, unfinished, skipped, untested, cleared) -> list[str]:
    steps = []
    if counts[STILL] or counts[NEW]:
        steps.append("Look at the codes that are still there or new before you close the repair.")
    if counts[UNKNOWN] > untested or skipped:
        steps.append("Turn the ignition on and check again, so that every module answers.")
    if counts[GONE] or untested:
        steps.append(
            ("The codes were cleared, so a fault can come back. " if cleared else
             "A code also disappears when it is cleared, or until its test runs again. ")
            + "Drive the car the way that used to bring the fault back, then check again.")
    elif unfinished:
        steps.append("Drive the car for a few days, then check again.")
    if unfinished:
        steps.append("The engine has not finished all of its self-tests since they were last "
                     "reset. Until it has, an engine code can still come back.")
    return steps


__all__ = ["assess", "current_codes", "CATEGORIES"]
