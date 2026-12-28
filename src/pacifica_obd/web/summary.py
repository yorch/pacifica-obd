"""One page for a mechanic: what is wrong now, what was not read, what a repair changed.

Pure: a dump, and optionally a repair around it, become one self-contained HTML page
without scripts. Room is limited, so the worst codes come first, and codes that do not
fit are named below the table, or at least counted. What could not be read is always
said: a short page must not look like a clean car.
"""

from __future__ import annotations

from datetime import datetime

from pacifica_obd import report as report_mod
from pacifica_obd import verdict
from pacifica_obd.profiles import SCAN_END, SCAN_START
from pacifica_obd.web import repairs
from pacifica_obd.web.reports import escape

#: Rows that fit on one Letter or A4 page together with everything else.
MAX_ROWS = 7
#: Codes of one kind named below the table, before the rest is only counted.
MAX_NAMED = 10
MAX_LISTED = 5

STATE_TEXT = {"active": "Active now", "stored": "Stored", "permanent": "Permanent",
              "pending": "Not confirmed", "history": "Past fault"}
CHANGE_TEXT = {"still_there": "Still there", "new": "New", "cant_tell": "Cannot tell",
               "not_active": "Not active now", "gone": "Gone"}

MISSING_TEXT = {"not_reported": "Not reported", "not_read": "Not read",
                "not_tested": "Not tested yet"}

_CSS = """
@page{margin:9mm}
*{box-sizing:border-box}
body{margin:0;background:#fff;color:#111827;font:13px/1.4 -apple-system,BlinkMacSystemFont,
 "Segoe UI",Roboto,Helvetica,Arial,sans-serif;overflow-wrap:anywhere}
.page{max-width:800px;margin:0 auto;padding:20px}
h1{margin:0;font-size:20px}
h2{margin:12px 0 4px;font-size:14px;border-bottom:1px solid #9aa1ad;padding-bottom:2px}
p{margin:3px 0}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.vin{font-size:16px;font-weight:600}
.sub{color:#4b5563;font-size:12px}
.banner{border:1px solid #111827;padding:4px 8px;margin:6px 0}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:3px 6px 3px 0;border-bottom:1px solid #d5d9e0;vertical-align:top}
th{color:#4b5563}
td.mono{white-space:nowrap}
tr{break-inside:avoid}
ul{margin:2px 0;padding-left:18px}
footer{margin-top:12px;color:#4b5563;font-size:11px}
@media print{body{font-size:9pt;line-height:1.3}
 .page{max-width:none;padding:0}table{font-size:8.5pt}
 h2{font-size:10pt;margin-top:8px}.sub{font-size:8.5pt}footer{font-size:8pt;margin-top:8px}}
"""


def when(stamp) -> str:
    """A stored time in the time of this computer, as a person writes it."""
    try:
        return datetime.fromisoformat(str(stamp)).astimezone().strftime("%d %b %Y, %H:%M")
    except ValueError:
        return str(stamp or "at an unknown time")


def _module(row: dict) -> str:
    return "Engine (OBD-II)" if row["bus"] == "obd" else verdict.module_name(row["module"])


def _code(row: dict) -> str:
    return "-".join(filter(None, (row["code"], row.get("failure_type"))))


def _listed(names: list[str], limit: int = MAX_LISTED) -> str:
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _side(row: dict, side: str) -> str:
    return STATE_TEXT.get(row[side]) or MISSING_TEXT[row[f"{side}_missing"]]


def _outcome(row: dict) -> str:
    """The last column: what a repair changed, or how the code stands."""
    if "category" not in row:
        return STATE_TEXT[row["state"]]
    return ("Not tested again yet" if row["note"] == repairs.UNTESTED
            else CHANGE_TEXT[row["category"]])


def _table(rows: list[dict], *, compared: bool) -> str:
    """The first rows as a table, and the others by name, with what became of them."""
    head = "<th>Before</th><th>Now</th><th>Result</th>" if compared else "<th>State</th>"
    body = ""
    for row in rows[:MAX_ROWS]:
        cells = ([_side(row, "before"), _side(row, "after")] if compared else []) + [_outcome(row)]
        body += (f'<tr><td class="mono"><b>{escape(_code(row))}</b></td>'
                 f'<td>{escape(row["description"] or "No description for this code")}</td>'
                 f"<td>{escape(_module(row))}</td>"
                 + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr>")
    rest = rows[MAX_ROWS:]
    groups: dict[str, list[str]] = {}
    for row in rest:
        groups.setdefault(_outcome(row), []).append(f"{_code(row)} ({row['module']})")
    also = " ".join(f"{text}: {_listed(names, MAX_NAMED)}." for text, names in groups.items())
    return (f"<table><thead><tr><th>Code</th><th>Meaning</th><th>Module</th>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table>"
            + (f"<p><b>{_count(len(rest), 'more code')}.</b> {escape(also)} "
               "See the full report.</p>" if rest else ""))


def _urgency(row: dict) -> tuple:
    """An active fault of brakes, airbags or steering first; then by result and by state."""
    module = None if row["bus"] == "obd" else row["module"]
    safety = verdict.safety_system(row["code"], module) is not None
    now = row["state"] if "state" in row else row["after"]
    state = now or row["before"]
    return (not (safety and now == "active"),
            repairs.CATEGORIES.index(row["category"]) if "category" in row else 0,
            list(STATE_TEXT).index(state), not safety, row["bus"], row["module"], row["code"])


def _scope(dump: dict) -> list[str]:
    """What the scan never asked. Without modules, the other lines say enough."""
    if not dump.get("modules"):
        return []
    scope = dump.get("scope")
    if not scope:
        return ["It is not known which networks and addresses this scan asked, so other modules "
                "may have codes."]
    out = []
    if scope["bus"] != "both":
        out.append("The comfort network (CAN-IHS) was not scanned." if scope["bus"] == "can-c"
                   else "The main network (CAN-C) was not scanned.")
    if (scope["start"], scope["end"]) != ("%03X" % SCAN_START, "%03X" % SCAN_END):
        out.append(f"Only module addresses {scope['start']} to {scope['end']} were asked.")
    return out


def _unread(dump: dict) -> list[str]:
    """What the page cannot speak about, in sentences."""
    modules = dump.get("modules") or []
    out = _scope(dump)
    silent = [verdict.module_name(module["request_id"]) for module in modules
              if module.get("dtc_status") != "ok"]
    if silent:
        out.append(f"Codes could not be read from: {_listed(silent)}.")
    found = {module["request_id"] for module in modules}
    absent = [name for request_id, name in verdict.REQUIRED.items() if request_id not in found]
    if absent:
        out.append(f"Did not answer, or was not asked: {_listed(absent)}.")
    codes = (dump.get("generic") or {}).get("dtcs") or {}
    lists = [kind for kind in ("stored", "pending", "permanent")
             if (codes.get("read") or {}).get(kind) != "ok"]
    if lists:
        out.append(f"Not read, or not completely: the engine's list of {' and '.join(lists)} "
                   "codes.")
    untested = sum(dtc.get("state") == "not_tested" for module in modules
                   if module.get("dtc_status") == "ok" for dtc in module["dtcs"])
    if untested:
        out.append(f"{_count(untested, 'code')} listed by a module only because its test has not "
                   "finished; the fault may or may not be there.")
    if dump.get("aborted"):
        out.append("The scan did not finish, so there may be more.")
    return out


def _codes(dump: dict) -> str:
    rows = sorted(repairs.current_codes(dump), key=_urgency)
    read = sum(module.get("dtc_status") == "ok" for module in dump.get("modules") or [])
    where = f"{_count(read, 'module')} read"
    if rows:
        now = sum(row["state"] != "history" for row in rows)
        past = len(rows) - now
        text = ", ".join([_count(now, "code"), *([_count(past, "past code")] if past else [])])
        return f"<p>{text}; {where}.</p>" + _table(rows, compared=False)
    codes = (dump.get("generic") or {}).get("dtcs") or {}
    if not read and codes.get("stored") is None:
        return "<p><b>No trouble codes were read.</b> This says nothing about the car.</p>"
    return f"<p><b>No trouble codes</b> in what was read ({where}).</p>"


def _engine(dump: dict, freeze: dict | None, freeze_from: str) -> str:
    """The warning lamp, the self-tests and the moment the fault was set."""
    out = []
    readiness = (dump.get("generic") or {}).get("readiness") or {}
    if readiness.get("monitors") is None or readiness.get("available") is False:
        out.append("<p>Check-engine light and emissions self-tests: not known for this scan.</p>")
    else:
        waiting = [report_mod.words(monitor["name"]) for monitor in readiness["monitors"]
                   if not monitor.get("complete")]
        out.append(f'<p>Check-engine light: <b>{"on" if readiness.get("mil") else "off"}</b>. '
                   "Emissions self-tests: " + (f"not finished: {escape(_listed(waiting, 12))}."
                                               if waiting else "all finished.") + "</p>")
    if (freeze or {}).get("dtc"):
        values = "; ".join(f"{row['name']} {_number(row['value'])} {row['unit']}".strip()
                           for row in freeze.get("params") or [])
        out.append(f'<p>Freeze frame of <b class="mono">{escape(freeze["dtc"])}</b>'
                   f"{escape(freeze_from)}: {escape(values or 'no values')}.</p>")
    return "".join(out)


def _number(value) -> str:
    return f"{value:.4g}" if isinstance(value, float) else str(value)


def _repair(repair: dict) -> str:
    """What was compared with what, and every reason not to trust the comparison."""
    result, notes = repair.get("result"), list(repair.get("notes") or [])
    text = f"<h2>Repair: {escape(repair['title'])}</h2>"
    if result:
        text += (f"<p><b>{escape(result['headline'])}.</b> First scan "
                 f"{escape(when(repair['before_at']))}, compared with the scan of "
                 f"{escape(when(repair['after_at']))}.</p>")
        notes += result["warnings"]
        if result["not_compared"]:
            names = [verdict.module_name(row["module"]) for row in result["not_compared"]]
            notes.append(f"Not compared, because it was not read both times: {_listed(names)}.")
        if result["counts"].get("gone"):
            notes.append("A code that is gone is not proof of a repair: it may have been cleared, "
                         "or its test may not have run again.")
    else:
        text += "<p>Scanned before the work. The result has not been checked yet.</p>"
    return text + (f"<p>{escape(' '.join(dict.fromkeys(notes)))}</p>" if notes else "")


def render(dump: dict, *, notes: dict | None = None, repair: dict | None = None) -> str:
    """The page. ``notes`` is what the owner typed: ``{"complaint", "odometer"}``.

    ``repair``: ``{"title", "before_at", "after_at", "result", "notes", "freeze",
    "freeze_from"}``; its ``dump`` is then the newest scan of that repair.
    """
    notes, vehicle, demo = notes or {}, dump.get("vehicle") or {}, bool(dump.get("demo"))
    vin = vehicle.get("vin")
    car = " ".join(str(vehicle[key]) for key in ("year", "make", "model") if vehicle.get(key))
    result = (repair or {}).get("result")
    compared = bool(result and result["comparable"] and result["rows"])
    freeze = (repair or {}).get("freeze") or (dump.get("generic") or {}).get("freeze")
    unread = "".join(f"<li>{escape(line)}</li>" for line in _unread(dump))
    odometer = f" · Odometer: <b>{escape(notes['odometer'])}</b>" if notes.get("odometer") else ""
    complaint = (f"<h2>What the owner notices</h2><p>{escape(notes['complaint'])}</p>"
                 if notes.get("complaint") else "")
    codes = (_table(sorted(result["rows"], key=_urgency), compared=True) if compared
             else _codes(dump))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{"DEMO " if demo else ""}Summary for the mechanic — {escape(vin or "VIN not read")}</title>
<style>{_CSS}</style></head>
<body><div class="page">
{report_mod.demo_html(dump)}<h1>{escape(car or "Vehicle")}: diagnostic summary</h1>
<p>VIN <span class="mono vin">{escape(vin or "not read")}</span>{odometer}</p>
<p class="sub">Scanned {escape(when(dump.get("generated_at")))}</p>
{complaint}{_repair(repair) if repair else ""}
<h2>Trouble codes</h2>{codes}
<h2>Engine</h2>{_engine(dump, freeze, (repair or {}).get("freeze_from") or "")}
{f"<h2>Not checked</h2><ul>{unread}</ul>" if unread else ""}
<footer>Read through the OBD-II port with pacifica-obd, not with a dealer tool. A trouble code
says what a module noticed, not which part to replace.</footer>
</div></body></html>
"""


__all__ = ["render", "MAX_ROWS"]
