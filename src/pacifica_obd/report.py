"""Vehicle dump export: JSON, XML, and a self-contained HTML report.

`build_dump` layers produce a plain dict; the renderers here turn that dict into
the three formats. Nothing here touches hardware, and the HTML is fully
self-contained (embedded CSS, no external assets) and HTML-escaped so arbitrary
string content from a vehicle cannot inject markup.
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from pacifica_obd import private_files
from pacifica_obd.uds import is_counted

_TAG_SAFE = re.compile(r"[^A-Za-z0-9_.-]")
_XML_BAD = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd]")


def dump_to_json(dump: dict) -> str:
    return json.dumps(dump, indent=2, default=str)


# --------------------------------------------------------------------------- #
# XML
# --------------------------------------------------------------------------- #
def _tag(name: str) -> str:
    tag = _TAG_SAFE.sub("_", str(name)) or "item"
    if not re.match(r"[A-Za-z_]", tag):  # XML names cannot start with - . or a digit
        tag = "_" + tag
    return tag


def _xml_add(parent: ET.Element, name: str, value) -> None:
    element = ET.SubElement(parent, _tag(name))
    if isinstance(value, dict):
        for key, item in value.items():
            _xml_add(element, str(key), item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _xml_add(element, "item", item)
    elif value is not None:
        element.text = _XML_BAD.sub("", str(value))


def dump_to_xml(dump: dict) -> str:
    root = ET.Element("vehicle-dump")
    for key, value in dump.items():
        _xml_add(root, str(key), value)
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


# --------------------------------------------------------------------------- #
# HTML (self-contained, attractive)
# --------------------------------------------------------------------------- #
_CSS = """
:root{--bg:#0f1420;--panel:#171d2b;--ink:#e7ecf5;--mut:#9aa7bd;--line:#26304a;
--acc:#5b8cff;--ok:#37c98a;--warn:#ffb454;--bad:#ff6b6b;--chip:#212b40}
*{box-sizing:border-box}
body{margin:0;background:linear-gradient(180deg,#0c1120,#0f1420 320px);color:var(--ink);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
a{color:var(--acc)}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 80px}
header.hero{background:radial-gradient(1200px 300px at 10% -40%,#1d2b52,transparent),var(--panel);
border:1px solid var(--line);border-radius:16px;padding:26px 24px}
h1{margin:0 0 6px;font-size:26px;letter-spacing:.2px}
h2{margin:34px 0 12px;font-size:20px;border-bottom:1px solid var(--line);padding-bottom:8px}
h3{margin:18px 0 8px;font-size:16px;color:var(--mut)}
.sub{color:var(--mut);font-size:13px}
.vin{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:16px;color:#fff}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin-top:18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;
  min-width:150px;flex:1}
.card .k{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.08em}
.card .v{font-size:22px;font-weight:600;margin-top:4px}
table{width:100%;border-collapse:collapse;margin:10px 0 6px;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.06em}
tr:hover td{background:#141b2a}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.chip{display:inline-block;padding:1px 8px;border-radius:999px;background:var(--chip);
  color:var(--mut);font-size:12px;margin:0 4px 4px 0}
.chip.ok{color:#bff5dc;background:#153226}.chip.bad{color:#ffd9d9;background:#3a1a1a}
.chip.warn{color:#ffe6bf;background:#3a2c12}
.dtc{font-family:ui-monospace,Menlo,monospace;font-weight:600;color:#fff}
details{background:var(--panel);border:1px solid var(--line);border-radius:12px;
  margin:10px 0;padding:6px 14px}
summary{cursor:pointer;padding:8px 0;font-weight:600}
summary .mut{color:var(--mut);font-weight:400}
.empty{color:var(--mut);font-style:italic}
footer{margin-top:40px;color:var(--mut);font-size:12px;text-align:center}
.none{color:var(--ok)}
.unread{color:var(--warn);font-weight:600}
.banner{border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:8px;
  background:var(--panel);padding:10px 14px;margin:14px 0}
"""


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


_READ_FAILED = {
    "no_response": "no answer", "negative": "request refused",
    "not_supported": "this car does not support it", "not_read": "not asked for",
}


def _not_read(status=None, detail=None) -> str:
    """Never styled or worded like a clean result."""
    why = detail or _READ_FAILED.get(status, status)
    return f'<p class="unread">Not read{f" ({_esc(why)})" if why else ""}.</p>'


def _module_codes(module: dict) -> str:
    status = module.get("dtc_status", "ok")  # absent in dumps from older versions
    if status != "ok":
        return _not_read(status, module.get("dtc_detail"))
    dtcs = [d for d in module.get("dtcs") or [] if isinstance(d, dict)]
    html_text = _dtc_table([d for d in dtcs if is_counted(d)])
    history = [d for d in dtcs if d.get("state") == "history"]
    if history:
        html_text += "<h3>Past codes, not active now (not counted)</h3>" + _dtc_table(history)
    untested = sum(1 for d in dtcs if d.get("state") == "not_tested")
    if untested:
        html_text += (f'<p class="sub">{untested} more code(s) are listed by the module only '
                      "because it has not finished testing for them.</p>")
    return html_text


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def past_codes(dump: dict) -> int:
    """Codes of faults that happened before and are not there now, in all modules read."""
    return sum(1 for module in dump.get("modules") or [] if isinstance(module, dict)
               and module.get("dtc_status", "ok") == "ok"
               for dtc in module.get("dtcs") or [] if _is_past(dtc))


def _is_past(dtc) -> bool:
    return isinstance(dtc, dict) and dtc.get("state") == "history"


def module_label(module: dict) -> str:
    """``1 code, 2 past codes``: a module that only has a past code is not "0 codes"."""
    if module.get("dtc_status", "ok") != "ok":
        return "codes not read"
    dtcs = [dtc for dtc in module.get("dtcs") or [] if isinstance(dtc, dict)]
    count, past = sum(map(is_counted, dtcs)), sum(map(_is_past, dtcs))
    return ", ".join([*([_count(count, "code")] if count or not past else []),
                      *([_count(past, "past code")] if past else [])])


#: The same words as on the Dashboard.
_LEVEL_TEXT = {"READY": "Ready to drive", "ATTENTION": "Needs attention",
               "DO_NOT_DRIVE": "Do not drive", "INCOMPLETE": "Not fully checked"}


def demo_html(dump: dict) -> str:
    """The mark on a report about the made-up car; it repeats on every printed page."""
    if not dump.get("demo"):
        return ""
    return ('<style>@page{@top-center{content:"DEMO: a made-up car"}}</style>'
            '<div class="banner"><strong>DEMO.</strong> This report is about a made-up car. '
            "Nothing in it was read from a real vehicle.</div>")


def verdict_html(dump: dict) -> str:
    """The pre-trip verdict with its reasons and what to do; empty if there is none."""
    verdict = dump.get("verdict")
    if not isinstance(verdict, dict):
        return ""
    level = verdict.get("level")

    def listed(title: str, key: str) -> str:
        lines = "".join(f"<li>{_esc(line)}</li>" for line in verdict.get(key) or [])
        return f"<h3>{title}</h3><ul>{lines}</ul>" if lines else ""

    return (f"<h2>Check result: {_esc(_LEVEL_TEXT.get(level, level))}</h2>"
            '<p class="sub">Worked out from the trouble codes that were read. It cannot see '
            "tyres, brake wear or leaks.</p>"
            + listed("What to do next", "next_steps") + listed("Why", "reasons")
            + listed("Could not be checked", "missing"))


def words(name: str) -> str:
    """``FUEL_SYSTEM`` as a person reads it."""
    return str(name or "").replace("_", " ").lower()


def self_tests_text(readiness: dict) -> str:
    """About an emissions inspection only, so it must not read like a drive verdict."""
    done = "all finished" if readiness.get("ready") else "not all finished"
    return f"{done} (this matters for an emissions inspection, not for driving)"


def _generic_codes(codes: dict, kind: str) -> str:
    """``None`` means the read failed; only an empty list means no codes."""
    if codes.get(kind) is None:
        read = codes.get("read")
        return _not_read((read if isinstance(read, dict) else {}).get(kind))
    table = _simple_dtc_table([d for d in codes[kind] if isinstance(d, dict)])
    read = codes.get("read")
    if isinstance(read, dict) and read.get(kind, "ok") != "ok":
        table += ('<p class="unread">Not complete: another module did not give its list, so there '
                  "may be more codes.</p>")
    return table


def _dtc_table(dtcs: list[dict]) -> str:
    if not dtcs:
        return '<p class="empty none">No trouble codes.</p>'
    rows = []
    for dtc in dtcs:
        if not isinstance(dtc, dict):
            continue
        flags = dtc.get("flags") or []
        if not isinstance(flags, list):
            flags = [flags]
        chips = "".join(
            f'<span class="chip {"bad" if f in _BAD_FLAGS else ""}">{_esc(f)}</span>'
            for f in flags)
        ftb = f"-{_esc(dtc['failure_type'])}" if dtc.get("failure_type") else ""
        rows.append(
            f"<tr><td class='dtc'>{_esc(dtc.get('code'))}{ftb}</td>"
            f"<td>{_esc(dtc.get('description'))}</td>"
            f"<td class='mono'>{_esc(dtc.get('status'))}</td><td>{chips}</td></tr>"
        )
    return (
        "<table><thead><tr><th>Code</th><th>Description</th><th>Status</th><th>Flags</th></tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )


_BAD_FLAGS = ("testFailed", "confirmed", "warningLamp")


def _simple_dtc_table(dtcs: list[dict]) -> str:
    if not dtcs:
        return '<p class="empty none">None.</p>'
    rows = "".join(
        f"<tr><td class='dtc'>{_esc(d.get('code'))}</td><td>{_esc(d.get('description'))}</td></tr>"
        for d in dtcs
    )
    return ("<table><thead><tr><th>Code</th><th>Description</th></tr></thead><tbody>"
            + rows + "</tbody></table>")


def dump_to_html(dump: dict) -> str:
    dump = dump if isinstance(dump, dict) else {}
    adapter = dump.get("adapter") if isinstance(dump.get("adapter"), dict) else {}
    vehicle = dump.get("vehicle") if isinstance(dump.get("vehicle"), dict) else {}
    generic = dump.get("generic") if isinstance(dump.get("generic"), dict) else {}
    modules = dump.get("modules") if isinstance(dump.get("modules"), list) else []
    readings = dump.get("readings") if isinstance(dump.get("readings"), list) else []
    totals = dump.get("totals") if isinstance(dump.get("totals"), dict) else {}
    tool = dump.get("tool") if isinstance(dump.get("tool"), dict) else {}

    vin = vehicle.get("vin")
    dtc_total = totals.get("dtcs", 0)
    dtc_total = "not read" if dtc_total is None else dtc_total
    unread = totals.get("unread_modules") or 0

    aborted = dump.get("aborted")
    aborted_html = (
        f'<div class="banner" style="border:1px solid #b45309;background:#fff7ed;'
        f'color:#7c2d12;padding:.7rem 1rem;border-radius:.5rem;margin:1rem 0">'
        f'<strong>Partial capture.</strong> The adapter stopped before the scan finished: '
        f'{_esc(aborted)}</div>'
        if aborted else ""
    )

    cards = "".join(
        f'<div class="card"><div class="k">{_esc(k)}</div><div class="v">{_esc(v)}</div></div>'
        for k, v in (
            ("Modules", totals.get("modules", len(modules))),
            ("Trouble codes", dtc_total),
            *((("Past codes", past_codes(dump)),) if past_codes(dump) else ()),
            *((("Modules not read", unread),) if unread else ()),
            ("Readings", totals.get("readings", len(readings))),
        )
    )

    def kv_table(data: dict) -> str:
        rows = "".join(
            f"<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>"
            for k, v in data.items() if v not in (None, "")
        )
        return "<table>" + rows + "</table>" if rows else '<p class="empty">n/a</p>'

    module_blocks = []
    for module in modules:
        if not isinstance(module, dict):
            continue
        bus = _esc(module.get("bus") or "?")
        req = _esc(module.get("request_id"))
        resp = _esc(module.get("response_id"))
        name = f"{_esc(module['name'])} · " if module.get("name") else ""
        ident = module.get("identification") or {}
        ident_rows = "".join(
            f"<tr><th>{_esc(v.get('name') or did)}<br>"
            f"<span class='sub mono'>{_esc(did)}</span></th>"
            f"<td class='mono'>{_esc(v.get('hex'))}</td><td>{_esc(v.get('ascii'))}</td>"
            f"<td>{_esc(v.get('status'))}</td></tr>"
            for did, v in ident.items()
        )
        ident_table = (
            "<table><thead><tr><th>Identifier</th><th>Hex</th><th>ASCII</th><th>Status</th></tr></thead>"
            f"<tbody>{ident_rows}</tbody></table>"
            if ident_rows
            else '<p class="empty">No identifiers read.</p>'
        )
        module_blocks.append(
            f"<details><summary>{name}{bus} · {req} → {resp} "
            f"<span class='mut'>({module_label(module)})</span></summary>"
            f"<h3>Trouble codes</h3>{_module_codes(module)}"
            f"<h3>Identification</h3>{ident_table}</details>"
        )

    readiness = generic.get("readiness")
    readiness = readiness if isinstance(readiness, dict) else {}
    monitors = readiness.get("monitors")
    monitors = monitors if isinstance(monitors, list) else []
    monitor_rows = "".join(
        f"<tr><td>{_esc(m.get('name'))}</td><td>"
        f"<span class='chip {'ok' if m.get('complete') else 'warn'}'>"
        f"{'complete' if m.get('complete') else 'incomplete'}</span></td></tr>"
        for m in monitors
    )
    readiness_html = (
        f"<p>Ignition: <b>{_esc(readiness.get('ignition_type'))}</b> · "
        f"Check-engine light: <b>{'ON' if readiness.get('mil') else 'off'}</b> · "
        f"Emissions self-tests: <b>{_esc(self_tests_text(readiness))}</b></p>"
        f"<table><thead><tr><th>Monitor</th><th>Status</th></tr></thead><tbody>{monitor_rows}</tbody></table>"
        if readiness and readiness.get("available", True) else _not_read(readiness.get("status"))
    )

    live = generic.get("live")
    live = live if isinstance(live, dict) else {}
    live_rows = "".join(f"<tr><th>{_esc(k)}</th><td class='mono'>{_esc(v)}</td></tr>"
                        for k, v in live.items())

    g_dtcs = generic.get("dtcs")
    g_dtcs = g_dtcs if isinstance(g_dtcs, dict) else {}
    title_vin = _esc(vin) if vin else "VIN not available"

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{"DEMO " if dump.get("demo") else ""}Vehicle report — {title_vin}</title>
<style>{_CSS}</style></head>
<body><div class="wrap">
<header class="hero">
  <h1>Vehicle diagnostic report</h1>
  <div class="vin">{title_vin}</div>
  <div class="sub">{_esc(vehicle.get('year')) or ''} {_esc(vehicle.get('make')) or ''}
    {_esc(vehicle.get('model')) or ''}
    · profile {_esc(vehicle.get('profile_id')) or 'n/a'}
    · generated {_esc(dump.get('generated_at'))}</div>
  <div class="cards">{cards}</div>
</header>
{demo_html(dump)}{aborted_html}
{verdict_html(dump)}

<h2>Adapter</h2>{kv_table(adapter)}
<h2>Vehicle</h2>{kv_table(vehicle)}

<h2>Generic OBD-II</h2>
<h3>Trouble codes</h3>
<h3 style="margin:0">Stored (mode 03)</h3>{_generic_codes(g_dtcs, "stored")}
<h3 style="margin:0">Pending (mode 07)</h3>{_generic_codes(g_dtcs, "pending")}
<h3 style="margin:0">Permanent (mode 0A)</h3>{_generic_codes(g_dtcs, "permanent")}
<h3>Emissions self-tests (readiness)</h3>{readiness_html}
<h3>Live data (snapshot)</h3>
{"<table>" + live_rows + "</table>" if live_rows else _not_read()}

<h2>Modules ({len(modules)})</h2>
{"".join(module_blocks) if module_blocks else '<p class="empty">No UDS modules responded.</p>'}

<footer>Generated by pacifica-obd · {_esc(tool.get('version') or '')}</footer>
</div></body></html>
"""


_FORMATS = {"json": dump_to_json, "xml": dump_to_xml, "html": dump_to_html}
_EXT = {"json": ".json", "xml": ".xml", "html": ".html"}


def check_formats(formats) -> list[str]:
    """Normalised format names (a list or ``"json,html"``); raises ValueError.

    Call it before touching the car: a typo should not cost a full scan.
    """
    if isinstance(formats, str):
        formats = formats.split(",")
    names = list(dict.fromkeys(str(f).strip().lower() for f in formats if str(f).strip()))
    unknown = [name for name in names if name not in _FORMATS]
    if unknown:
        raise ValueError(f"unknown format: {', '.join(unknown)} "
                         f"(choose from {', '.join(_FORMATS)})")
    if not names:
        raise ValueError("no formats requested")
    return names


def write_dump(dump: dict, out_dir: Path | str, formats=("json", "xml", "html"),
               stem: str = "vehicle") -> list[Path]:
    """Write the dump in each requested format; returns the paths.

    Files are 0600: a report holds the VIN and the car's fault history. A folder
    created here is private too; an existing one is left as it is.
    """
    names = check_formats(formats)
    directory = Path(out_dir).expanduser()
    if not directory.is_dir():
        private_files.make_dir(directory)
    safe_stem = _TAG_SAFE.sub("_", str(stem)) or "vehicle"
    written: list[Path] = []
    for name in names:
        path = directory / (safe_stem + _EXT[name])
        private_files.write_text(path, _FORMATS[name](dump))
        written.append(path)
    return written
