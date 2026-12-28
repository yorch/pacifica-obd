"""Report building, storage registry, and the print-ready review template.

Three jobs live here (all read-only, all dependency-free):

* :func:`build_web_dump` — run a generic and a UDS pass on the worker's connections
  and hand both to :func:`pacifica_obd.capture.assemble_dump`, the shape every front
  end writes. What was read is stored too, so the session can be reported again.
* :class:`ReportRegistry` — an in-process registry of generated reports and the
  files written under the data dir. Nothing is written outside that dir.
* :func:`render_review_report` — the "review report": a self-contained, JS-free,
  print-first HTML document (the richer template; the built-in
  :func:`pacifica_obd.report.dump_to_html` remains available as the raw report).
"""

from __future__ import annotations

import html
import io
import json
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pacifica_obd import capture, private_files, verdict
from pacifica_obd import report as report_mod
from pacifica_obd.adapter import AdapterError
from pacifica_obd.elm import Elm327Error
from pacifica_obd.obd_generic import connection_info, read_freeze, read_generic
from pacifica_obd.profiles import normalize_vin
from pacifica_obd.store import data_dir
from pacifica_obd.uds import dtc_state, is_counted
from pacifica_obd.web.errors import ApiError, validation

DEFAULT_LIVE_PIDS = ["RPM", "SPEED", "COOLANT_TEMP", "ENGINE_LOAD", "CONTROL_MODULE_VOLTAGE"]


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- #
# building a dump
# --------------------------------------------------------------------------- #
def build_web_dump(ctx, record, *, bus: str = "both", start: int = capture.SCAN_START,
                   end: int = capture.SCAN_END, timeout_ms: int = 100, generic: bool = True,
                   uds: bool = True, vin: str | None = None, assumed_vin: str | None = None,
                   allow_vin_mismatch: bool = False) -> dict:
    """Collect everything readable into the shared dump shape, and store it.

    ``record`` is the job's stored session. A failing adapter makes a *partial* dump
    (``aborted`` says why), like the CLI's; if it failed before anything was read,
    the error is raised instead: an empty report would look like a healthy car.
    """
    typed, problems, failure = normalize_vin(vin), [], None
    info: dict = {}
    engine = snapshot = None

    if generic:
        ctx.progress(kind="generic")
        try:
            conn = ctx.obd()
            info = connection_info(conn)
            engine = read_generic(conn, DEFAULT_LIVE_PIDS)
            engine["freeze"] = read_freeze(conn)
        except (AdapterError, Elm327Error) as exc:
            failure = exc
            problems.append(f"generic pass: {exc}")
    reported = normalize_vin(info.get("vin"))
    if typed and reported and typed != reported and not allow_vin_mismatch:
        raise ApiError("vin_mismatch", "validation",
                       f"the car reports VIN {reported}, not the one entered; nothing was saved",
                       http_status=409, detail={"entered": typed, "reported": reported})
    if uds and not ctx.cancelled():
        try:
            snapshot = capture.capture_snapshot(
                ctx.uds(), bus=bus, start=start, end=end, timeout_ms=timeout_ms, vin=typed,
                assumed_vin=reported or assumed_vin, allow_vin_mismatch=allow_vin_mismatch,
                store=ctx.store, session_id=record.id, cancel=ctx.cancel,
                progress=lambda event: ctx.progress(**event))
            if snapshot["aborted"]:
                problems.append(f"uds pass: {snapshot['aborted']}")
        except (AdapterError, Elm327Error) as exc:
            failure = exc
            problems.append(f"uds pass: {exc}")
    if engine is None and snapshot is None and failure is not None:
        raise failure

    record.vin = (snapshot or {}).get("vin") or typed or reported
    if snapshot and snapshot["vin_mismatch"] and not allow_vin_mismatch:
        record.vin = None
    if problems and not ctx.cancelled():
        record.status = "error"
    if ctx.store is not None:
        if record.vin:
            ctx.store.upsert_vehicle(record.vin)
        if engine is not None:
            ctx.store.add_generic_codes(record.id, record.vin, engine["dtcs"])
    dump = capture.assemble_dump(snapshot=snapshot, generic=engine, adapter=info,
                                 vin=record.vin, aborted="; ".join(problems) or None)
    dump["verdict"] = _verdict(snapshot, engine, start, end)
    dump["scope"] = {"bus": bus, "start": "%03X" % start, "end": "%03X" % end} if uds else None
    return dump


def _verdict(snapshot: dict | None, engine: dict | None, start: int, end: int) -> dict:
    """The pre-trip verdict for what this report read; a part left out counts as missing."""
    discovery = dtcs = None
    if snapshot is not None:
        cut_short = bool(snapshot["aborted"])
        discovery = {"modules": snapshot["modules"], "buses": snapshot["buses"],
                     "range": ["%03X" % start, "%03X" % end], "cancelled": cut_short}
        dtcs = {"modules": snapshot["dtcs"], "cancelled": cut_short}
    engine = engine or {}
    return verdict.assess(discovery, dtcs, engine.get("dtcs"), engine.get("readiness"))


def mark_demo(dump: dict) -> dict:
    """Say in the document itself that it is about the made-up car, whatever its format."""
    return {"demo": True, "notice": "DEMO: a made-up car. Nothing here was read from a real "
            "vehicle.", **dump}


def dump_from_session(store, session_id: int) -> dict:
    """A stored session as a dump (no adapter involved); 404 if there is none."""
    dump = capture.dump_from_session(store, session_id)
    session = store.session(session_id)
    if dump is None or session is None:
        raise ApiError("session_not_found", "not_found", f"no session {session_id}")
    dump["session"] = {"id": session_id, **{key: session.get(key) for key in (
        "command", "started_at", "ended_at", "status")}}
    args = _session_args(session)
    dump["scope"] = _stored_scope(args)
    return mark_demo(dump) if args.get("demo") is True else dump


def _session_args(session: dict) -> dict:
    try:
        args = json.loads(session.get("args") or "{}")
    except (TypeError, ValueError):
        return {}
    return args if isinstance(args, dict) else {}


def _stored_scope(args: dict) -> dict | None:
    """Which network and addresses a stored scan asked; None if it does not say."""
    if args.get("bus") not in ("both", "can-c", "can-ihs"):
        return None
    module = args.get("module")
    ends = [args.get(key) if module is None else module for key in ("start", "end")]
    if None in ends:
        return None
    # The command line stores numbers, the web app hex text.
    start, end = ("%03X" % value if isinstance(value, int) else str(value).upper()
                  for value in ends)
    return {"bus": args["bus"], "start": start, "end": end}


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
@dataclass
class StoredReport:
    id: str
    created: str
    source: str
    formats: list[str]
    out_dir: str
    paths: dict[str, str]
    totals: dict
    aborted: str | None
    dump: dict = field(repr=False, default_factory=dict)
    #: For the one-page summary only: what the owner typed, and the repair it is about.
    notes: dict = field(repr=False, default_factory=dict)
    repair: dict | None = field(repr=False, default=None)

    def meta(self) -> dict:
        return {
            "id": self.id, "created": self.created, "source": self.source,
            "formats": self.formats, "out_dir": self.out_dir,
            "paths": self.paths, "totals": self.totals, "aborted": self.aborted,
            "vehicle": self.dump.get("vehicle", {}),
            "captured_at": self.dump.get("generated_at"),
            "demo": bool(self.dump.get("demo")),
            "past_codes": report_mod.past_codes(self.dump),
            "notes": self.notes, "repair": (self.repair or {}).get("title"),
        }


def check_formats(formats) -> list[str]:
    try:
        return report_mod.check_formats(formats)
    except ValueError as exc:
        raise validation(str(exc), code="bad_format") from exc


class ReportRegistry:
    """Reports generated this process. Files live under the data dir."""

    def __init__(self, limit: int = 50):
        self._lock = threading.Lock()
        self._reports: dict[str, StoredReport] = {}
        self._order: list[str] = []
        self._limit = limit

    def add(self, dump: dict, formats: list[str], *, source: str,
            repair: dict | None = None) -> StoredReport:
        formats = check_formats(formats)
        rid = uuid.uuid4().hex  # whole: the ID is what protects the document
        # The folder name is not the ID, which must not be readable from a listing.
        out_dir = private_files.make_dir(
            data_dir() / "dumps") / f"{_stamp()}-{uuid.uuid4().hex[:8]}"
        paths = report_mod.write_dump(dump, out_dir, formats)
        report = StoredReport(
            id=rid, created=datetime.now(timezone.utc).isoformat(timespec="seconds"), source=source,
            formats=formats, out_dir=str(out_dir),
            paths={path.suffix.lstrip("."): str(path) for path in paths},
            totals=dump.get("totals", {}), aborted=dump.get("aborted"), dump=dump,
            repair=repair,
        )
        with self._lock:
            self._reports[rid] = report
            self._order.append(rid)
            for stale in self._order[:-self._limit]:
                self._reports.pop(stale, None)
            self._order = self._order[-self._limit:]
        return report

    def for_repair(self, repair: dict) -> StoredReport | None:
        """The report already made of this scan of the repair, brought up to date."""
        with self._lock:
            for report in self._reports.values():
                if report.repair and all(report.repair[key] == repair[key]
                                         for key in ("id", "session_id")):
                    report.repair = repair
                    return report
        return None

    def get(self, report_id: str) -> StoredReport | None:
        with self._lock:
            return self._reports.get(report_id)

    def list(self) -> list[dict]:
        with self._lock:
            return [self._reports[rid].meta() for rid in reversed(self._order)
                    if rid in self._reports]

    def zip_bytes(self, report: StoredReport) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for fmt, path in report.paths.items():
                target = Path(path)
                if target.exists():
                    archive.write(target, arcname=f"vehicle.{fmt}")
            archive.writestr("README.txt",
                             "pacifica-obd report export. Generated locally; "
                             + ("DEMO: about a made-up car, not a real vehicle.\n"
                                if report.dump.get("demo") else
                                "contains only data read from this vehicle.\n"))
        return buffer.getvalue()


# --------------------------------------------------------------------------- #
# comparison (structural)
# --------------------------------------------------------------------------- #
def codes_by_module(dump: dict, *, partial: bool = False) -> dict[tuple, dict[tuple, dict]]:
    """``{(bus, module): {(code, failure type): record}}`` of what was really read.

    ``partial`` adds engine lists that one computer did not answer for. They prove that
    a code is there, but never that one is not.
    """
    out: dict[tuple, dict[tuple, dict]] = {}
    for module in dump.get("modules") or []:
        if module.get("dtc_status") == "ok":
            out[(module["bus"], module["request_id"])] = {
                (dtc["code"], dtc.get("failure_type") or ""): {
                    **dtc, "state": dtc.get("state") or dtc_state(dtc.get("status"))}
                for dtc in module["dtcs"]}
    codes = (dump.get("generic") or {}).get("dtcs") or {}
    for kind in ("stored", "pending", "permanent"):
        whole = (codes.get("read") or {}).get(kind, "ok") == "ok"
        if codes.get(kind) is not None and (whole or partial):
            out[("obd", f"PCM {kind}")] = {
                (dtc["code"], ""): {**dtc, "state": kind} for dtc in codes[kind]}
    return out


def _identity(dump: dict) -> dict[tuple, str]:
    return {(module["bus"], module["request_id"], did): value.get("ascii") or value.get("hex")
            for module in dump.get("modules") or []
            for did, value in (module.get("identification") or {}).items()
            if value.get("status") == "ok"}


def compare_sessions(a: dict, b: dict) -> dict:
    """What changed from dump ``a`` to dump ``b``.

    Only modules whose codes were read both times are compared: a module that did
    not answer the second time has not lost its codes. ``comparable`` is False when
    there is nothing to compare at all; otherwise ``reason``, if set, says what was
    left out.
    """
    def side(dump: dict) -> dict:
        session = dump.get("session") or {}
        return {"session": session or None,
                "vin": (dump.get("vehicle") or {}).get("vin"), "totals": dump.get("totals") or {},
                "generated_at": dump.get("generated_at"),
                "started_at": session.get("started_at") or dump.get("generated_at")}

    before, after = codes_by_module(a), codes_by_module(b)
    both = sorted(set(before) & set(after))
    skipped = sorted(({(m["bus"], m["request_id"]) for d in (a, b) for m in d.get("modules") or []}
                      | set(before) | set(after)) - set(both))
    appeared, cleared, changed, unchanged = [], [], [], 0
    for bus, module in both:
        old, new = before[(bus, module)], after[(bus, module)]
        for key in sorted(set(old) | set(new)):
            record = new.get(key) or old[key]
            row = {"bus": bus, "module": module, "code": key[0], "failure_type": key[1] or None,
                   "description": record.get("description"), "state": record["state"]}
            if key not in old:
                appeared.append(row)
            elif key not in new:
                cleared.append(row)
            elif old[key]["state"] != new[key]["state"]:
                changed.append({**row, "before": old[key]["state"], "after": new[key]["state"]})
            else:
                unchanged += 1

    first, second = side(a), side(b)
    reason = None
    if first["vin"] and second["vin"] and first["vin"] != second["vin"]:
        both, reason = [], "they are from two different cars"
    elif not both:
        reason = "no module had its trouble codes read in both sessions"
    elif skipped:
        reason = ("Not compared, because the codes were read in only one session: "
                  + ", ".join(module for _bus, module in skipped))
    if not both:
        appeared, cleared, changed, unchanged = [], [], [], 0
    old_id, new_id = _identity(a), _identity(b)
    return {
        "comparable": bool(both), "reason": reason, "a": first, "b": second,
        "demo": bool(a.get("demo") or b.get("demo")),
        "dtcs": {"appeared": appeared, "cleared": cleared, "changed": changed,
                 "unchanged": unchanged},
        "not_compared": [{"bus": bus, "module": module} for bus, module in skipped],
        "identification_changed": [
            {"bus": key[0], "module": key[1], "did": key[2], "before": old_id[key],
             "after": new_id[key]}
            for key in sorted(set(old_id) & set(new_id)) if old_id[key] != new_id[key]],
        "totals_delta": {
            key: second["totals"][key] - first["totals"][key]
            for key in sorted(set(first["totals"]) & set(second["totals"]))
            if None not in (first["totals"][key], second["totals"][key])},
    }


# --------------------------------------------------------------------------- #
# the review report (print-first, JS-free, self-contained)
# --------------------------------------------------------------------------- #
_REPORT_CSS = """
:root{--ink:#111827;--mut:#5b6474;--line:#e4e7ec;--panel:#fff;--soft:#f6f7f9;
--acc:#2451d6;--ok:#127a46;--warn:#9a5b00;--bad:#b42318;--pill:#eef1f5}
*{box-sizing:border-box}
body{margin:0;background:#fff;color:var(--ink);font:15px/1.55 -apple-system,
 BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:32px 24px 64px}
h1{margin:0 0 4px;font-size:24px}
h2{margin:32px 0 10px;font-size:18px;border-bottom:1px solid var(--line);padding-bottom:6px}
h3{margin:18px 0 6px;font-size:15px;color:var(--mut)}
.mono,.vin{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-variant-numeric:tabular-nums}
.sub{color:var(--mut);font-size:13px}
header.hero{border:1px solid var(--line);border-radius:14px;padding:20px 22px;
  background:var(--soft)}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin-top:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 16px;
  flex:1;min-width:140px}
.card .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.card .v{font-size:22px;font-weight:600;margin-top:4px}
table{width:100%;border-collapse:collapse;margin:8px 0;font-size:14px}
th,td{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.pill{display:inline-block;padding:1px 8px;border-radius:999px;background:var(--pill);
  font-size:12px}
.pill.ok{background:#e6f5ec;color:var(--ok)}.pill.warn{background:#fdf1df;color:var(--warn)}
.pill.bad{background:#fdeae8;color:var(--bad)}
details{border:1px solid var(--line);border-radius:10px;margin:8px 0;padding:4px 12px}
summary{cursor:pointer;padding:8px 0;font-weight:600}
.empty{color:var(--mut);font-style:italic}
.banner{border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:12px 0;
  background:var(--soft)}
footer{margin-top:36px;color:var(--mut);font-size:12px;text-align:center}
@media print{
 body{font-size:11pt}.wrap{max-width:none;padding:0}
 header.hero{background:#fff}.card{break-inside:avoid}
 details{break-inside:avoid} details[open]{border:0}
 table{break-inside:auto} tr{break-inside:avoid}
 a{color:inherit;text-decoration:none}
 .pill{border:1px solid #999;background:#fff!important;color:#000!important}
 .pill::before{content:"["}.pill::after{content:"]"}
}
"""


def escape(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _status_pill(status: str | None) -> str:
    text = escape(status or "—")
    cls = "ok" if status == "ok" else ("bad" if status in ("negative", "wrong_responder") else
                                       "warn" if status in ("no_response", "pending") else "")
    return f'<span class="pill {cls}">{text}</span>'


#: Never worded like a clean result.
_UNREAD_TEXT = {
    "no_response": "the module did not answer", "negative": "the module refused the request",
    "not_supported": "this car does not support it", "not_read": "it was not asked for",
}


def _unread(status: str | None, detail: str | None = None) -> str:
    why = detail or _UNREAD_TEXT.get(status or "not_read", status)
    return f'<p class="empty"><b>Not read:</b> {escape(why)}.</p>'


def _dtc_table(dtcs: list[dict]) -> str:
    rows = "".join(
        f'<tr><td class="mono"><b>{escape(dtc.get("code"))}'
        f'{"-" + escape(dtc["failure_type"]) if dtc.get("failure_type") else ""}</b></td>'
        f'<td>{escape(dtc.get("description"))}</td><td>{escape(dtc.get("state"))}</td>'
        f'<td class="mono">{escape(dtc.get("status"))}</td></tr>' for dtc in dtcs)
    return ('<table><thead><tr><th>Code</th><th>Description</th><th>State</th>'
            f'<th>Status byte</th></tr></thead><tbody>{rows}</tbody></table>')


def _module_codes(module: dict) -> str:
    if module.get("dtc_status", "ok") != "ok":  # absent in dumps of older versions
        return _unread(module["dtc_status"], module.get("dtc_detail"))
    dtcs = module.get("dtcs") or []
    counted = [dtc for dtc in dtcs if is_counted(dtc)]
    past = [dtc for dtc in dtcs if dtc.get("state") == "history"]
    untested = len(dtcs) - len(counted) - len(past)
    return "".join((
        _dtc_table(counted) if counted else "" if past else '<p class="empty">No codes.</p>',
        f"<h3>Past codes, not active now (not counted)</h3>{_dtc_table(past)}" if past else "",
        f'<p class="sub">{untested} more listed only because the module has not finished '
        "testing for them.</p>" if untested else ""))


def _generic_codes(codes: dict) -> str:
    out = []
    for kind, title in (("stored", "Stored"), ("pending", "Pending (seen once)"),
                        ("permanent", "Permanent")):
        found, status = codes.get(kind), (codes.get("read") or {}).get(kind)
        out.append(f"<h3>{title} trouble codes</h3>")
        if found is None:
            out.append(_unread(status))
        elif not found:
            out.append('<p class="empty">None.</p>')
        else:
            out.append('<table><thead><tr><th>Code</th><th>Description</th></tr></thead><tbody>'
                       + "".join(f'<tr><td class="mono"><b>{escape(dtc.get("code"))}</b></td>'
                                 f'<td>{escape(dtc.get("description"))}</td></tr>' for dtc in found)
                       + "</tbody></table>")
            if status not in (None, "ok"):
                out.append('<p class="empty"><b>Not complete:</b> another module did not give '
                           "its list, so there may be more codes.</p>")
    return "".join(out)


def _freeze_section(freeze: dict | None) -> str:
    """The values from the moment a fault was set; empty if the car keeps none."""
    if not (freeze or {}).get("dtc"):
        return ""
    rows = "".join(f'<tr><th>{escape(row["name"])}</th><td class="mono">{escape(row["value"])} '
                   f'{escape(row["unit"])}</td></tr>' for row in freeze.get("params") or [])
    return f'<h3>Freeze frame of {escape(freeze["dtc"])}</h3><table>{rows}</table>'


def render_review_report(dump: dict, *, report_id: str, ai_narrative: str | None = None) -> str:
    """Render the richer, print-ready report. All values are HTML-escaped."""
    dump = dump if isinstance(dump, dict) else {}
    vehicle = dump.get("vehicle") or {}
    generic = dump.get("generic") or {}
    modules = dump.get("modules") or []
    totals = dump.get("totals") or {}
    vin = vehicle.get("vin")
    title_vin = escape(vin) if vin else "VIN not available"
    past = report_mod.past_codes(dump)
    demo = bool(dump.get("demo"))

    cards = "".join(
        f'<div class="card"><div class="k">{escape(k)}</div><div class="v">{escape(v)}</div></div>'
        for k, v in (("Modules", totals.get("modules", len(modules))),
                     ("Trouble codes", "not read" if totals.get("dtcs") is None
                      else totals["dtcs"]),
                     *((("Past codes", past),) if past else ()),
                     *((("Modules not read", totals["unread_modules"]),)
                       if totals.get("unread_modules") else ()),
                     ("Readings", totals.get("readings", 0)))
    )
    banner = ""
    if dump.get("aborted"):
        banner = (f'<div class="banner"><b>Partial capture.</b> Something could '
                  f'not be read: {escape(dump["aborted"])}</div>')
    if ai_narrative:
        banner += (f'<div class="banner"><b>AI-generated summary</b> — verify against the '
                   f'raw rows below.<br>{escape(ai_narrative)}</div>')

    module_blocks = []
    for module in modules:
        ident = module.get("identification") or {}
        ident_rows = "".join(
            f'<tr><td>{escape(value.get("name") or did)}<br>'
            f'<span class="sub mono">{escape(did)}</span></td>'
            f'<td class="mono">{escape(value.get("hex"))}</td><td>{escape(value.get("ascii"))}</td>'
            f'<td>{_status_pill(value.get("status"))}</td></tr>'
            for did, value in ident.items()
        )
        ident_table = (f'<table><thead><tr><th>Identifier</th><th>Hex</th><th>ASCII</th>'
                       f'<th>Status</th></tr></thead><tbody>{ident_rows}</tbody></table>'
                       if ident_rows else '<p class="empty">No identifiers read.</p>')
        module_blocks.append(
            f'<details open><summary>{escape(module.get("name") or "Unknown module")} '
            f'<span class="sub">{escape(module.get("request_id"))} on {escape(module.get("bus"))} '
            f'· {report_mod.module_label(module)}</span></summary>'
            f'<h3>Trouble codes</h3>{_module_codes(module)}'
            f'<h3>Identification</h3>{ident_table}</details>'
        )

    readiness = generic.get("readiness") or {}
    monitors = readiness.get("monitors") or []
    monitor_rows = "".join(
        f'<tr><td>{escape(m.get("name"))}</td>'
        f'<td>{_status_pill("ok" if m.get("complete") else "pending")}</td></tr>'
        for m in monitors
    )
    readiness_html = (
        f'<p>Ignition: <b>{escape(readiness.get("ignition_type"))}</b> · '
        f'Check-engine light: <b>{"ON" if readiness.get("mil") else "off"}</b> · '
        f'Emissions self-tests: <b>{escape(report_mod.self_tests_text(readiness))}</b></p>'
        f'<table><thead><tr><th>Monitor</th><th>Status</th></tr></thead>'
        f'<tbody>{monitor_rows}</tbody></table>'
        if readiness and readiness.get("available", True) else '<p class="empty">Not read.</p>'
    )
    live = generic.get("live") or {}
    live_rows = "".join(
        f'<tr><th>{escape(k)}</th><td class="mono">{escape(v)}</td></tr>' for k, v in live.items()
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{"DEMO " if demo else ""}Vehicle report — {title_vin}</title>
<style>{_REPORT_CSS}</style></head>
<body><div class="wrap">
<header class="hero">
 <h1>Vehicle diagnostic report</h1>
 <div class="vin">{title_vin}</div>
 <div class="sub">{escape(vehicle.get("year")) or ""} {escape(vehicle.get("make")) or ""}
  {escape(vehicle.get("model")) or ""} · profile {escape(vehicle.get("profile_id")) or "n/a"}
  · {"made-up demo data," if demo else "read from the car"} {escape(dump.get("generated_at"))}
  · report {escape(report_id[:8])}</div>
 <div class="cards">{cards}</div>
</header>
{report_mod.demo_html(dump)}{banner}
{report_mod.verdict_html(dump)}
<h2>Generic OBD-II</h2>
{_generic_codes(generic.get("dtcs") or {})}
<h3>Emissions self-tests (readiness)</h3>{readiness_html}
{_freeze_section(generic.get("freeze"))}<h3>Live snapshot</h3>
{"<table>" + live_rows + "</table>" if live_rows else '<p class="empty">Not read.</p>'}
<h2>Modules ({len(modules)})</h2>
{"".join(module_blocks) if module_blocks else '<p class="empty">No UDS modules responded.</p>'}
<footer>Generated by pacifica-obd · read-only · print to PDF from your browser</footer>
</div></body></html>
"""
