"""Interactive terminal UI (Textual) for pacifica-obd.

A keyboard- and mouse-driven front end for the ``pacifica-obd`` commands: adapter and
engine reads, module scans, live values, the local database, and guarded writes.

It only renders and dispatches. Reads come from :mod:`capture` (modules, over UDS) and
:mod:`obd_generic` (the engine computer, through :mod:`obd_link`), what a raw command may
do from :mod:`raw_guard`, and unlocks and writes go through :mod:`diag_session`.

Design notes
------------
* The serial transport blocks, so every operation runs on a Textual **thread worker** and
  hands results to the UI thread with ``call_from_thread``.
* One lock means only one operation owns the adapter at a time; a second request is
  refused with a message instead of interleaving two conversations on one bus.
* The protocol is snapshotted when the port opens and restored before it closes. That uses
  the raw transport rather than :class:`adapter.ElmAdapter`, because the TUI must be able
  to close a port *without* commanding a bus another worker still owns.
* Nothing that changes the car or the adapter is sent without a dialog that shows the
  exact request, starts on Cancel, and wants the module's ID (or the exact raw command)
  typed. A dialog never opens over another one: it could catch keys meant for the first.
* A read that failed is always shown as failed, never as "none" or zero.

Launch with ``pacifica-obd tui`` (or ``python -c 'from pacifica_obd.tui import run; run()'``).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rich.table import Table
from rich.text import Text
from serial.tools import list_ports
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    RichLog,
    Select,
    Static,
    Switch,
)

from pacifica_obd import capture, guarded, obd_generic, raw_guard, verdict
from pacifica_obd.adapter import (
    AdapterError,
    address_module,
    configure_bus,
    current_protocol,
    find_port,
    reset_flow_control,
    restore_protocol,
)
from pacifica_obd.database import EcuDatabase, default_db
from pacifica_obd.diag_session import (
    HOLD_LIMIT_S,
    UNLOCK_NOTICE,
    SessionKeeper,
    confirm_unlock,
    prepare_unlock,
)
from pacifica_obd.elm import Elm327, Elm327Error, OutcomeUnknown
from pacifica_obd.fca_keys import resolve_builtin
from pacifica_obd.obd_link import ElmObd
from pacifica_obd.pacifica_data import module_row, modules as known_modules
from pacifica_obd.profiles import looks_like_vin, normalize_vin, year_from_vin
from pacifica_obd.security import SecurityLeaseStore
from pacifica_obd.seedkey import SeedKeyError, load_provider
from pacifica_obd.store import Store, logging_enabled
from pacifica_obd.uds import (
    MAX_DATA_BYTES,
    count_dtcs,
    did_ascii,
    did_value,
    dtc_state,
    is_counted,
    negative_code,
    nrc_text,
    parse_uds_frame,
    read_did,
    read_wait,
    request_seed,
)

__all__ = ["run", "PacificaTui"]


class _Refused(Exception):
    """An operation could not start: shutting down, no adapter, or adapter busy.

    Raised by ``PacificaTui._exclusive`` so a worker can never accidentally run
    its body without owning the adapter.
    """


@dataclass
class _Check:
    """What the last pre-trip check said, so that a later one cannot quietly drop it."""

    at: str
    level: str
    modules: set[str]
    vin: str | None


class _SearchAborted(Exception):
    """Raised by the seed/key search wrapper when cancelled or out of budget."""


# Bound on the (uncancellable, in-library) seed/key search so a slow plugin
# cannot hold the adapter lock forever; Stop also trips it via the cancel event.
BRUTE_BUDGET_SECONDS = 30.0
# A 4-byte seed/key secret is 2**32 candidates: minutes-to-hours of uncancellable
# Python in one thread. The TUI caps it (and says so); the CLI can still do it.
MAX_BRUTE_WIDTH = 3

DEFAULT_BAUD = 115200
DEFAULT_TIMEOUT_MS = 100
MAX_LOG_LINES = 4000
#: Rows of one kind shown at once; the rest are counted, never silently dropped.
MAX_ROWS = 200
#: How long an operation waits for the short keep-alive message to finish.
KEEPALIVE_GRACE_S = 1.5
SCAN_RANGE = "%03X-%03X" % (capture.SCAN_START, capture.SCAN_END)
DEFAULT_PIDS = ("RPM", "SPEED", "COOLANT_TEMP", "ENGINE_LOAD", "CONTROL_MODULE_VOLTAGE",
                "ELM_VOLTAGE")

_BUS_LABELS = {
    "can-c": "CAN-C (HS 500k)",
    "can-ihs": "CAN-IHS (MS 125k)",
    "both": "both buses",
}

#: What to say about a read that did not work (never a zero).
_READ_TEXT = {
    "no_response": "no answer",
    "negative": "refused by the module",
    "not_supported": "not supported",
    "not_read": "not read",
}
_CODE_KINDS = (("stored", "Stored"), ("pending", "Pending"), ("permanent", "Permanent"))
_STATE_TEXT = {"active": "active now", "stored": "stored", "pending": "pending",
               "history": "past, not active", "not_tested": "never tested",
               "permanent": "permanent"}

#: Outcome of one guarded request, in words, with a style. Only "ok" is good news.
_OUTCOME = {
    "ok": ("accepted by the module", "bold green"),
    "unlocked": ("unlocked", "bold green"),
    "already_unlocked": ("already unlocked (the module sent an all-zero seed)", "bold green"),
    "negative": ("refused by the module; nothing was changed", "bold yellow"),
    "rejected": ("the module rejected the key; it stays locked", "bold red"),
    "pending": ("outcome unknown", "bold red"),
    "not_sent": ("not sent: the adapter did not accept the request", "bold yellow"),
    "confirm_stale": ("not sent: the module is not as it was in the review", "bold yellow"),
    "no_response": ("no answer: it may or may not have worked. Do not repeat it; "
                    "re-read to check", "bold red"),
    "wrong_responder": ("another module answered: outcome unknown. Do not repeat it; "
                        "re-read to check", "bold red"),
    "unexpected": ("unexpected answer: outcome unknown. Do not repeat it; "
                   "re-read to check", "bold red"),
}

#: The style of a pre-trip verdict's headline.
_LEVEL_STYLE = {verdict.READY: "bold white on dark_green",
                verdict.ATTENTION: "bold black on yellow",
                verdict.DO_NOT_DRIVE: "bold white on red",
                verdict.INCOMPLETE: "bold black on yellow"}

#: Why a seed request, or the key computed from it, came to nothing.
_SEED_TEXT = {
    "no_response": "the module did not answer the seed request",
    "not_sent": "the adapter did not accept the seed request",
    "wrong_responder": "another module answered the seed request",
    "unexpected": "the answer to the seed request was not a seed",
    "malformed": "the module sent an empty seed",
    "no_key_provider": "the key provider declined to compute a key",
}

_WRITE_WARNING = ("WRITE OPERATION: this can change how the vehicle behaves and this tool "
                  "cannot undo it. The Security Gateway on 2018 and newer vehicles usually "
                  "blocks it without a bypass.")

# python-OBD's unit names are long; the live table is narrow.
_UNITS = {
    "revolutions_per_minute": "rpm", "kilometer_per_hour": "km/h", "degree_Celsius": "°C",
    "percent": "%", "volt": "V", "kilopascal": "kPa", "degree": "°", "kilometer": "km",
    "second": "s", "minute": "min", "gps": "g/s", "gram / second": "g/s",
    "gram_per_second": "g/s", "milliampere": "mA", "liter_per_hour": "L/h",
}
_SHORT_COLUMNS = frozenset({"Bus", "Code", "Request", "Response", "DID", "PID", "Value", "#"})
# Not values: bitmaps, and a status word the Readiness action decodes.
_NOT_VALUES = ("PIDS_", "STATUS")

# Protocol snapshot shape returned by adapter.current_protocol().
Snapshot = tuple[str, str | None] | None


# --------------------------------------------------------------------------- #
# wording
# --------------------------------------------------------------------------- #
def _bus_label(bus: str) -> str:
    return _BUS_LABELS.get(bus, bus)


def _module_name(module: str) -> str:
    """The module's name in the bundled dataset, or ''."""
    return (module_row(module) or {}).get("name") or ""


def _module_label(module: str) -> str:
    name = _module_name(module)
    return f"{module} ({name})" if name else module


def _target_bus(bus: str, module: str) -> str:
    """The one bus to use for `module` when "both" is selected."""
    if bus != "both":
        return bus
    return (module_row(module) or {}).get("bus") or "can-c"


def _number(value: float) -> str:
    """A reading with up to three decimals, never rounded to fewer digits than that."""
    text = f"{value:.3f}"
    return text.rstrip("0").rstrip(".")


def _live_cells(row: dict) -> dict[str, str]:
    """``{value, unit}`` for one ``obd_generic.read_live`` row."""
    if row["status"] != "ok":
        return {"value": _READ_TEXT.get(row["status"], row["status"]), "unit": ""}
    value = row["value"]
    if isinstance(value, dict) and "value" in value:
        unit = str(value.get("unit") or "")
        return {"value": _number(value["value"]), "unit": _UNITS.get(unit, unit)}
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(item) for item in value if item)
    return {"value": str(value), "unit": ""}


def _monitor_label(name: str) -> str:
    """``EGR_VVT_SYSTEM_MONITORING`` -> ``EGR VVT system``."""
    words = name.removesuffix("_MONITORING").split("_")
    kept = {"EGR", "VVT", "NMHC", "NOX", "SCR", "PM"}
    text = " ".join(word if word in kept else word.lower() for word in words)
    return text[:1].upper() + text[1:]


def _dtc_name(dtc: dict) -> str:
    failure = dtc.get("failure_type")
    return f"{dtc['code']}-{failure}" if failure else str(dtc["code"])


def _reason(info: dict) -> str:
    """The key selector's reason without its command-line flag names."""
    text = info.get("reason") or "no algorithm"
    return re.sub(r" \(--[\w-]+\)", "", text)


def _outcome_rows(result: dict) -> tuple[list[tuple[str, str]], str]:
    """Table rows describing one guarded request, and the style of the headline."""
    text, style = _OUTCOME.get(result["status"], (result["status"], "bold yellow"))
    rows = [("Result", text)]
    if result.get("nrc_text"):
        rows.append(("Module said", f"{result['nrc_text']} (0x{result['nrc']})"))
    if result.get("reason"):
        rows.append(("What to do", result["reason"]))
    if result.get("request"):
        rows.append(("Request", result["request"]))
    rows.append(("Raw answer", result.get("raw") or "—"))
    return rows, style


# --------------------------------------------------------------------------- #
# seed/key recovery (offline)
# --------------------------------------------------------------------------- #
# Recovery runs in a child interpreter: a plugin is arbitrary code and the
# library's search loop cannot be interrupted from another thread, so the only
# reliable Stop/budget guarantee is to terminate the process.
_BRUTE_CHILD = r"""
import json, sys
from pacifica_obd.seedkey import find_secrets, load_algorithm, parse_pairs

algorithm_path, pairs_text, width = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    algorithm = load_algorithm(algorithm_path)
    pairs = parse_pairs(pairs_text, width=width)
    matches = find_secrets(algorithm, pairs, width=width)
except BaseException as exc:  # a broken plugin must not look like "no match"
    print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
    raise SystemExit(0)
print(json.dumps({"matches": matches}))
"""


def _run_brute_subprocess(
    algorithm_path: str, pairs_text: str, width: int, cancel: threading.Event, budget: float
) -> dict:
    """Run seed/key recovery in a killable child process.

    Returns ``{"matches": [...]}`` or ``{"error": "..."}``; raises
    ``_SearchAborted`` when Stop or the budget ends it first.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", _BRUTE_CHILD, algorithm_path, pairs_text, str(width)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + budget

    def stop() -> None:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - a wedged child
            proc.kill()
            proc.wait(timeout=2.0)

    while True:
        if cancel.is_set() or time.monotonic() > deadline:
            stop()
            raise _SearchAborted()
        try:
            out, err = proc.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            continue
    text = (out or "").strip()
    if proc.returncode != 0:
        detail = (err or text or "the recovery process failed").strip().splitlines()
        return {"error": detail[-1] if detail else "the recovery process failed"}
    try:
        return json.loads(text.splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (err or text or "unreadable result from the recovery process").strip()}


# --------------------------------------------------------------------------- #
# adapter plumbing
# --------------------------------------------------------------------------- #
def _list_serial_ports() -> list[str]:
    """Enumerate candidate serial devices *without* opening any of them.

    ``obd.scan_serial()`` probes every device with ``serial.Serial(...)``, which
    would reopen (and toggle control lines on) the adapter this app is already
    using. Enumeration here is purely passive.
    """
    try:
        devices = [info.device for info in list_ports.comports() if info.device]
    except Exception:  # noqa: BLE001 - enumeration is best effort
        return []
    names = set(devices)
    for device in list(names):  # prefer callout (cu.*) names over dial-in (tty.*)
        if "/dev/tty." in device:
            callout = device.replace("/dev/tty.", "/dev/cu.", 1)
            if callout in names:
                names.discard(device)

    def rank(device: str) -> tuple[int, str]:
        low = device.lower()
        preferred = any(key in low for key in ("usbserial", "vlinker", "ftdi", "usbmodem"))
        return (0 if preferred else 1, device)

    return sorted(names, key=rank)


def _release_handle(elm, previous: Snapshot) -> None:
    """Restore the protocol snapshot and close the port. Never raises."""
    try:
        restore_protocol(elm, previous)
    except Exception:  # noqa: BLE001 - adapter may already be gone
        pass
    elm.close()


def _open_adapter(port: str) -> tuple[SessionKeeper, Snapshot, str]:
    """Open the port, snapshot the protocol and read the adapter ID.

    ``Elm327`` itself refuses a serial device that does not answer like an adapter.
    Everything is sent through the keeper, so it always knows which module is unlocked.
    """
    elm = Elm327(port, DEFAULT_BAUD, timeout=1.0)
    try:
        previous = current_protocol(elm)
        lines = elm.cmd("ATI")
    except Exception:
        elm.close()
        raise
    return SessionKeeper(elm), previous, (lines[0].strip() if lines else "")


# --------------------------------------------------------------------------- #
# input validation (the UI counterpart of the CLI's argparse types)
# --------------------------------------------------------------------------- #
def _parse_module_id(text: str) -> str | None:
    """Validate an 11-bit CAN request ID such as '7E0'; return 3-hex upper-case."""
    token = text.strip().upper().removeprefix("0X")
    if not re.fullmatch(r"[0-9A-F]{1,3}", token):
        return None
    value = int(token, 16)
    return "%03X" % value if value <= 0x7FF else None


def _parse_dids(text: str) -> list[int] | None:
    """Validate a comma/space separated list of 16-bit DIDs."""
    tokens = [
        t.strip().upper().removeprefix("0X")
        for t in re.split(r"[,\s]+", text.strip())
        if t.strip()
    ]
    if not tokens or any(not re.fullmatch(r"[0-9A-F]{4}", t) for t in tokens):
        return None
    return list(dict.fromkeys(int(t, 16) for t in tokens))


def _parse_did(text: str) -> int | None:
    """Validate exactly one DID: a write must never quietly drop a second one."""
    dids = _parse_dids(text)
    return dids[0] if dids is not None and len(text.split()) == 1 and "," not in text else None


def _parse_range(text: str) -> tuple[int, int] | None:
    """Validate a 'START-END' hex request-ID range (both 11-bit, start <= end)."""
    match = re.fullmatch(r"\s*([0-9A-Fa-f]{1,3})\s*[-:]\s*([0-9A-Fa-f]{1,3})\s*", text)
    if not match:
        return None
    start, end = int(match.group(1), 16), int(match.group(2), 16)
    if start > end or end > 0x7FF:
        return None
    return start, end


def _parse_interval(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if 0.2 <= value <= 10.0 else None


def _parse_path(text: str) -> str | None:
    """Expand a user-supplied file path; None when blank."""
    value = text.strip()
    return str(Path(value).expanduser()) if value else None


def _parse_hex_payload(text: str, *, allow_empty: bool = False) -> str | None:
    """Validate an even-length hex byte string (spaces and a leading 0x are fine)."""
    value = (text or "").strip().upper().replace(" ", "").removeprefix("0X")
    if not value:
        return "" if allow_empty else None
    if len(value) % 2 or not re.fullmatch(r"[0-9A-F]+", value) \
            or len(value) // 2 > MAX_DATA_BYTES:
        return None
    return value


# --------------------------------------------------------------------------- #
# modal screens
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Field:
    """One entry in a :class:`FormDialog`."""

    name: str
    label: str
    value: str = ""
    placeholder: str = ""
    kind: str = "text"  # "text" | "switch" | "select"
    options: tuple[tuple[str, str], ...] = ()
    hint: str = ""


class FormDialog(ModalScreen[dict | None]):
    """Collect parameters for the parameterised actions.

    ``validate`` receives the raw values and returns an error string (shown
    in the dialog, which stays open) or None to accept.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "submit", "Submit", show=False),
    ]

    def __init__(
        self,
        title: str,
        fields: Sequence[Field],
        hint: str = "",
        validate: Callable[[dict], str | None] | None = None,
        submit_label: str = "Submit",
    ) -> None:
        super().__init__()
        self._title = title
        self._fields = list(fields)
        self._hint = hint
        self._validate = validate
        self._submit_label = submit_label

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog"):
            yield Label(self._title, id="dialog-title")
            for spec in self._fields:
                if spec.kind == "switch":
                    with Horizontal(classes="field-row"):
                        yield Switch(value=spec.value == "1", id=f"field-{spec.name}")
                        yield Label(spec.label, classes="field-label")
                else:
                    yield Label(spec.label, classes="field-label")
                    if spec.kind == "select":
                        yield Select(
                            list(spec.options),
                            value=spec.value,
                            allow_blank=False,
                            compact=True,
                            id=f"field-{spec.name}",
                        )
                    else:
                        yield Input(
                            value=spec.value,
                            placeholder=spec.placeholder,
                            compact=True,
                            id=f"field-{spec.name}",
                        )
                if spec.hint:
                    yield Label(spec.hint, classes="hint")
            yield Label("", id="dialog-error")
            if self._hint:
                yield Label(self._hint, classes="hint")
            with Horizontal(id="dialog-buttons"):
                yield Button(self._submit_label, variant="primary", id="dialog-submit")
                yield Button("Cancel", id="dialog-cancel")

    def on_mount(self) -> None:
        for widget in self.query(Input):
            widget.focus()
            break

    def values(self) -> dict:
        values: dict = {}
        for spec in self._fields:
            widget = self.query_one(f"#field-{spec.name}")
            if isinstance(widget, Switch):
                values[spec.name] = bool(widget.value)
            elif isinstance(widget, Select):
                values[spec.name] = str(widget.value)
            else:
                values[spec.name] = str(widget.value)
        return values

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_submit()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "dialog-submit":
            self.action_submit()
        else:
            self.dismiss(None)

    def action_submit(self) -> None:
        values = self.values()
        if self._validate is not None:
            error = self._validate(values)
            if error:
                # A Text (not markup) keeps user input out of the markup parser.
                self.query_one("#dialog-error", Label).update(Text(error, style="bold red"))
                return
        self.dismiss(values)

    def action_cancel(self) -> None:
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """Every action and its key, built from the app's own bindings."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("q", "close", "Close", show=False)]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog"):
            yield Label("pacifica-obd — actions and keys", id="dialog-title")
            yield Static(self._bindings_table(), id="help-table")
            yield Label(
                "Reads do not change the car. Security keys, writes and routines show the exact "
                "request first and are only sent after you type the module's ID; the Security "
                "Gateway on 2018 and newer vehicles usually blocks them without a bypass.",
                classes="hint",
            )
            yield Label("Esc closes · Ctrl+P opens the command palette", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#dialog", VerticalScroll).focus()

    def _bindings_table(self) -> Table:
        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("key", style="bold cyan", no_wrap=True)
        table.add_column("action")
        seen: set[str] = set()
        for binding in PacificaTui.BINDINGS:
            if not isinstance(binding, Binding) or not binding.description:
                continue
            if binding.action in seen:
                continue
            seen.add(binding.action)
            table.add_row(self.app.get_key_display(binding), binding.description)
        return table

    def action_close(self) -> None:
        self.dismiss(None)


class PortPicker(ModalScreen[str | None]):
    """Pick a serial port (or auto-detect). Dismisses with the path / '' / None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, ports: list[str], current: str | None) -> None:
        super().__init__()
        self._ports = ports
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Serial port", id="dialog-title")
            if not self._ports:
                yield Label("(no candidate ports; is the adapter plugged in?)", classes="hint")
            items = [ListItem(Label("(auto-detect)"), id="pick-auto")]
            for index, port in enumerate(self._ports):
                suffix = "   ← current" if port == self._current else ""
                items.append(ListItem(Label(port + suffix), id=f"pick-{index}"))
            yield ListView(*items, id="port-list")
            yield Label("Enter selects · Esc cancels", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#port-list", ListView).focus()

    @on(ListView.Selected)
    def _picked(self, event: ListView.Selected) -> None:
        event.stop()
        # Item 0 is "(auto-detect)"; the rest map back to self._ports by index.
        self.dismiss("" if event.index == 0 else self._ports[event.index - 1])

    def action_cancel(self) -> None:
        self.dismiss(None)


class PromptDialog(ModalScreen[str | None]):
    """Single-line free-text prompt. Dismisses with the text ('' = blank) or None (Esc)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, placeholder: str = "", value: str = "", hint: str = "") -> None:
        super().__init__()
        self._title = title
        self._placeholder = placeholder
        self._value = value
        self._hint = hint

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog"):
            yield Label(self._title, id="dialog-title", markup=False)
            yield Input(placeholder=self._placeholder, value=self._value, id="dialog-input")
            yield Label(self._hint, classes="hint", markup=False)
            yield Label("Enter continues · Esc cancels", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#dialog-input", Input).focus()

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmDialog(ModalScreen[bool]):
    """Gate for anything that changes the vehicle or the adapter. Starts on Cancel.

    With ``expect`` that text must be typed first (case and spaces ignored), as in the
    CLI and the web UI. There is no single-key "yes".
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question: str, detail: str = "", *, expect: str = "",
                 expect_label: str = "", confirm_label: str = "Send it") -> None:
        super().__init__()
        self._question = question
        self._detail = detail
        self._expect = expect
        self._expect_label = expect_label
        self._confirm_label = confirm_label
        self._expired: str | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dialog"):
            yield Label("Confirm", id="dialog-title")
            yield Label(self._question, id="dialog-question", markup=False)
            if self._detail:
                yield Label(self._detail, classes="hint", markup=False)
            if self._expect:
                yield Label(f"To send it, type {self._expect_label or self._expect} here:",
                            classes="field-label", markup=False)
                yield Input(id="dialog-expect", compact=True,
                            placeholder="press Tab or click to type")
            yield Label("", id="dialog-error", markup=False)
            with Horizontal(id="dialog-buttons"):
                yield Button("Cancel", variant="primary", id="dialog-no")
                yield Button(self._confirm_label, variant="error", id="dialog-yes",
                             disabled=bool(self._expect))

    def on_mount(self) -> None:
        self.query_one("#dialog-no", Button).focus()
        if self._expired:
            self.expire(self._expired)

    @property
    def _typed(self) -> bool:
        if self._expired:
            return False
        if not self._expect:
            return True
        text = self.query_one("#dialog-expect", Input).value
        return "".join(text.split()).upper() == "".join(self._expect.split()).upper()

    def expire(self, message: str) -> None:
        """Turn the dialog into a notice: what it offered can no longer be sent.

        It stays open, because closing it would send the user's next keys to the app.
        """
        self._expired = message
        if not self.is_mounted:
            return  # still waiting for another dialog to close; on_mount shows it
        self.query_one("#dialog-yes", Button).disabled = True
        self.query_one("#dialog-error", Label).update(Text(message, style="bold red"))
        self.query_one("#dialog-no", Button).focus()

    @on(Input.Changed)
    def _changed(self, event: Input.Changed) -> None:
        event.stop()
        self.query_one("#dialog-yes", Button).disabled = not self._typed

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if self._typed:
            self.dismiss(True)
        elif not self._expired:
            self.query_one("#dialog-error", Label).update(
                Text(f"That is not {self._expect}. Nothing was sent.", style="bold red"))

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "dialog-yes" and self._typed)

    def action_cancel(self) -> None:
        self.dismiss(False)


# --------------------------------------------------------------------------- #
# the app
# --------------------------------------------------------------------------- #
class PacificaTui(App[None]):
    """Textual front end for the pacifica-obd diagnostics helpers."""

    TITLE = "pacifica-obd"
    SUB_TITLE = "2021 Chrysler Pacifica · vLinker FS"

    CSS = """
    #body { height: 1fr; }
    #sidebar {
        width: 38;
        padding: 0 1;
        border-right: solid $panel;
        scrollbar-gutter: stable;
    }
    #main { width: 1fr; }
    .panel-title { color: $accent; text-style: bold; margin-top: 1; }
    .hint { color: $text-muted; text-style: italic; height: auto; }
    /* Compact action rows: the sidebar carries the whole command surface. */
    Button.narrow {
        width: 100%;
        height: 1;
        min-height: 1;
        border: none;
        margin: 0;
        padding: 0 1;
    }
    #btn-clear { width: 100%; }
    /* Outside the scrolling sidebar, so Stop and the state are always on screen. */
    #run-bar { height: 1; background: $panel; }
    #btn-stop { width: 8; min-width: 8; height: 1; min-height: 1; border: none; padding: 0 1; }
    #status { width: 1fr; height: 1; padding: 0 1; }
    #log { min-width: 20; height: 1fr; }
    /* Live values grow at the bottom when a watch/monitor runs (the table sizes
       itself to its rows). Deliberately not a tab: a hidden RichLog has no width
       and would wrap output at min_width, and stored lines never reflow. */
    #table { height: auto; max-height: 12; margin-top: 1; }
    PortPicker, PromptDialog, ConfirmDialog, FormDialog, HelpScreen {
        align: center middle;
    }
    #dialog {
        width: 76;
        max-width: 94%;
        height: auto;
        max-height: 96%;
        padding: 1 2;
        border: thick $accent;
        background: $surface;
    }
    /* A label's own width would push long text off the dialog instead of wrapping it. */
    #dialog Label { width: 100%; height: auto; }
    #dialog .field-row Label { width: 1fr; }
    #port-list { height: auto; max-height: 14; }
    #dialog-question { margin: 1 0; text-style: bold; }
    #dialog-error { height: auto; }
    .field-label { color: $text-muted; margin-top: 1; height: auto; }
    .field-row { height: auto; }
    #dialog-buttons { height: auto; align-horizontal: right; margin-top: 1; }
    #dialog-buttons Button { width: auto; min-width: 16; margin-left: 2; }
    #help-table { height: auto; }
    """

    BINDINGS = [
        # First, because a narrow terminal cuts the footer off on the right.
        Binding("s", "stop", "Stop"),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("k", "check", "Check the car"),
        # connection
        Binding("c", "connect", "Connect"),
        Binding("p", "ports", "Choose port"),
        Binding("ctrl+d", "disconnect", "Disconnect", show=False),
        # adapter reads
        Binding("i", "info", "Info"),
        Binding("v", "vin", "VIN"),
        Binding("l", "live", "Live PIDs"),
        Binding("g", "generic_dtc", "OBD DTCs"),
        Binding("m", "modules", "Modules"),
        Binding("d", "dtcs", "UDS DTCs"),
        Binding("n", "module_info", "Module info", show=False),
        Binding("r", "read_did", "Read DID"),
        Binding("t", "readiness", "Readiness", show=False),
        Binding("f", "freeze", "Freeze frame", show=False),
        Binding("a", "scan", "Scan"),
        Binding("x", "raw", "Raw command"),
        # live data + long running
        Binding("w", "watch", "Watch PIDs"),
        Binding("o", "monitor", "Monitor DIDs", show=False),
        Binding("C", "capture", "Capture", show=False),
        # offline / local database
        Binding("M", "module_map", "Module map", show=False),
        Binding("V", "vehicles", "Vehicles", show=False),
        Binding("H", "history", "History", show=False),
        Binding("S", "show", "Show VIN", show=False),
        Binding("b", "seedkey", "Seed→key brute", show=False),
        # guarded writes
        Binding("e", "security", "Security 0x27", show=False),
        Binding("W", "write_did", "Write DID 0x2E", show=False),
        Binding("R", "routine", "Routine 0x31", show=False),
        # housekeeping
        Binding("ctrl+l", "clear_log", "Clear", show=False),
        Binding("f1", "help", "Help", show=False),
    ]

    def __init__(self, port: str | None = None, store: Store | None = None,
                 no_log: bool = False, db: Path | str | None = None) -> None:
        super().__init__()
        # Adapter state: only mutated on the UI thread (see _forget/_adopt).
        self._elm: SessionKeeper | None = None
        self._port: str | None = None
        self._prev: Snapshot = None
        self._version = ""
        #: The port the user asked for; None means auto-detect on every connect.
        self._wanted_port = port or None
        #: Counts connections: a key reviewed on one is never sent on the next.
        self._generation = 0
        self._leases = SecurityLeaseStore(ttl_s=HOLD_LIMIT_S)
        # What the car itself said its VIN is (this connection), and what we typed into
        # the VIN field for the user. Neither may outlive the connection.
        self._car_vin: str | None = None
        self._vin_asked = False
        self._auto_vin: str | None = None
        self._checks: list[_Check] = []  # those whose faults are not settled; worker thread only
        # Persistence. An injected store belongs to the caller, who also closes it.
        self._store = store
        self._own_store = store is None
        self._db = store.db_file if store is not None else db
        self._logging = logging_enabled(flag_disabled=no_log)
        self._session: int | None = None  # the running operation's; worker thread only
        # Worker coordination.
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._busy: str | None = None
        self._closed = False
        self._shutdown_done = False
        # A held seed or unlock: (module, level or None, monotonic deadline).
        self._hold: tuple[str, int | None, float] | None = None
        self._keepalive_running = False
        self._key_dialog: ConfirmDialog | None = None
        # Dialogs waiting for the one on screen to close.
        self._waiting: list[tuple[ModalScreen, Callable]] = []
        # Live table state (UI thread only).
        self._live = False
        self._live_label = ""
        self._samples = 0
        self._log_view: RichLog | None = None
        self._table: DataTable | None = None
        self._status_view: Static | None = None

    # -- layout ------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="body"):
            with VerticalScroll(id="sidebar"):
                yield Static("Connection", classes="panel-title")
                yield Button("Connect", id="btn-connect", variant="success", classes="narrow")
                yield Button("Choose port…", id="btn-port", classes="narrow")
                yield Button("Disconnect", id="btn-disconnect", classes="narrow")
                yield Button("Check the car (pre-trip)", id="btn-check", variant="primary",
                             classes="narrow")
                yield Static("Bus / scan range", classes="panel-title")
                yield Select(
                    [
                        (_BUS_LABELS["can-c"], "can-c"),
                        (_BUS_LABELS["can-ihs"], "can-ihs"),
                        ("Both buses", "both"),
                    ],
                    value="can-c",
                    allow_blank=False,
                    id="bus",
                )
                yield Input(value=SCAN_RANGE, placeholder="range " + SCAN_RANGE, id="range")
                yield Label("Module scan range (hex)", classes="hint")
                yield Switch(value=False, id="identify")
                yield Label("Identify modules (VIN / part no.)", classes="hint")
                yield Static("Module / DIDs / vehicle", classes="panel-title")
                yield Input(placeholder="module 7E0 (blank = scan)", id="module")
                yield Input(placeholder="DIDs F190,F187", id="dids")
                yield Input(placeholder="VIN (blank = ask the car)", id="vin")
                yield Static("Live data", classes="panel-title")
                yield Input(value=",".join(DEFAULT_PIDS), id="pids")
                yield Input(value="0.5", placeholder="interval seconds", id="interval")
                yield Static("Reads", classes="panel-title")
                yield Button("Info", id="btn-info", classes="narrow")
                yield Button("VIN", id="btn-vin", classes="narrow")
                yield Button("Live PIDs (all supported)", id="btn-live", classes="narrow")
                yield Button("OBD DTCs (03/07/0A)", id="btn-generic-dtc", classes="narrow")
                yield Button("Modules (discovery)", id="btn-modules", classes="narrow")
                yield Button("UDS DTCs (all modules)", id="btn-dtcs", classes="narrow")
                yield Button("Module info (F186-F191)", id="btn-modinfo", classes="narrow")
                yield Button("Read DID", id="btn-readdid", classes="narrow")
                yield Button("Readiness", id="btn-readiness", classes="narrow")
                yield Button("Freeze frame", id="btn-freeze", classes="narrow")
                yield Button("Scan (VIN + DTCs + PIDs)", id="btn-scan", classes="narrow")
                yield Button("Raw command…", id="btn-raw", classes="narrow")
                yield Static("Live / long-running", classes="panel-title")
                yield Button("Watch live PIDs", id="btn-watch", classes="narrow")
                yield Button("Monitor UDS DIDs…", id="btn-monitor", classes="narrow")
                yield Button("Capture snapshot…", id="btn-capture", classes="narrow")
                yield Static("Local database / offline", classes="panel-title")
                yield Button("Module map", id="btn-modmap", classes="narrow")
                yield Button("Vehicles", id="btn-vehicles", classes="narrow")
                yield Button("History", id="btn-history", classes="narrow")
                yield Button("Show stored VIN", id="btn-show", classes="narrow")
                yield Button("Seed→key brute…", id="btn-seedkey", classes="narrow")
                yield Static("Guarded writes", classes="panel-title")
                yield Button("Security access 0x27…", id="btn-security", variant="error",
                             classes="narrow")
                yield Button("Write DID 0x2E…", id="btn-write-did", variant="error",
                             classes="narrow")
                yield Button("Routine 0x31…", id="btn-routine", variant="error", classes="narrow")
                yield Static("—", classes="panel-title")
                yield Button("Clear output", id="btn-clear")
                yield Button("Help / keys", id="btn-help", classes="narrow")
            with Vertical(id="main"):
                yield RichLog(
                    id="log", markup=False, wrap=True, min_width=20, max_lines=MAX_LOG_LINES
                )
                yield DataTable(id="table", zebra_stripes=True)
        with Horizontal(id="run-bar"):
            yield Button("Stop", id="btn-stop", variant="warning", disabled=True)
            yield Static(id="status")
        yield Footer()

    def on_mount(self) -> None:
        self._log_view = self.query_one("#log", RichLog)
        self._table = self.query_one("#table", DataTable)
        self._status_view = self.query_one("#status", Static)
        self._write(
            Text("pacifica-obd TUI — press c to connect, then k to check the car.", style="bold")
        )
        self._line(
            "Keys: c connect · p port · k check the car · i info · v VIN · g OBD DTCs · "
            "d UDS DTCs · m modules · r read DID · w watch · o monitor · C capture · "
            "x raw · s stop · ? all keys",
            "dim",
        )
        self._line(
            "Offline (no adapter): M module map · V vehicles · H history · S show · "
            "b seed→key.  Guarded writes: e security · W write DID · R routine.",
            "dim",
        )
        if not self._logging:
            self._line("Local logging is off: nothing will be stored.", "yellow")
        self.set_interval(0.2, self._show_waiting)
        self.set_interval(1.0, self._tick_status)
        self._set_busy(None)

    async def on_unmount(self) -> None:
        # Runs when the terminal/app goes away without action_quit. Only flags
        # workers to stop here: the port is closed by run()'s finally, i.e. off
        # the event loop, so nothing blocking happens while the UI is winding
        # down and a worker waiting in call_from_thread() can still complete.
        self._begin_shutdown()

    @property
    def _main(self):
        """The main screen: ``query`` on the app searches whatever dialog is on top."""
        return self.screen_stack[0]

    # -- dialogs (one at a time) -------------------------------------------
    def _open_dialog(self, dialog: ModalScreen, callback: Callable, *,
                     wait: bool = False) -> None:
        """Show a dialog unless another is open.

        One that the user just asked for is then dropped (a stray second key press).
        ``wait=True`` queues it instead: a result that arrives from a worker must not
        appear over a form that is being typed in, or be lost.
        """
        if len(self.screen_stack) == 1:
            self.push_screen(dialog, callback)
        elif wait:
            self._waiting.append((dialog, callback))
            self.notify("Something is waiting for your confirmation. Close this window "
                        "to see it.", severity="warning", markup=False)

    def _show_waiting(self) -> None:
        if self._waiting and len(self.screen_stack) == 1:
            dialog, callback = self._waiting.pop(0)
            self.push_screen(dialog, callback)

    # -- thread marshalling ------------------------------------------------
    def _post(self, callback: Callable[..., object], *args: object) -> object:
        """Run `callback` on the UI thread and return its result.

        Returns None once the app is shutting down (the UI is gone). Anything
        else is re-raised so a failing callback is reported by the worker
        instead of silently leaving the UI half-updated.
        """
        if self._closed:
            return None
        try:
            return self.call_from_thread(callback, *args)
        except RuntimeError:  # "App is not running" / loop closed during exit
            if self._closed:
                return None
            raise

    # -- output helpers (UI thread) ---------------------------------------
    def _write(self, renderable: object) -> None:
        if self._log_view is not None:
            self._log_view.write(renderable)

    def _line(self, message: str, style: str = "") -> None:
        self._write(Text(message, style=style))

    def _section(self, title: str) -> None:
        heading = Text()
        heading.append("\n" + title + " ", style="bold cyan")
        heading.append("─" * max(0, 58 - len(title)), style="cyan")
        self._write(heading)

    def _log_err(self, message: str) -> None:
        self._write(Text(message, style="bold red"))
        self.notify(message, severity="error", markup=False, timeout=8)

    def _log_warn(self, message: str) -> None:
        self._write(Text(message, style="yellow"))
        self.notify(message, severity="warning", markup=False, timeout=6)

    def _write_table(self, title: str, columns: list[str], rows: list[tuple[str, ...]]) -> None:
        if not rows:
            self._line(f"{title}: nothing to show.", "dim")
            return
        table = Table(title=title, title_justify="left", header_style="bold cyan")
        for column in columns:
            # On a narrow terminal the long columns wrap; nothing is ever cut short.
            table.add_column(column, overflow="fold", no_wrap=column in _SHORT_COLUMNS,
                             min_width=min(len(column), 8))
        for row in rows[:MAX_ROWS]:
            # Text, not str: data from a module must not be read as Rich markup.
            table.add_row(*(Text(str(cell)) for cell in row))
        self._write(table)
        if len(rows) > MAX_ROWS:
            self._line(f"… and {len(rows) - MAX_ROWS} more row(s) not shown.", "yellow")

    # -- status bar --------------------------------------------------------
    def _tick_status(self) -> None:
        if self._hold is not None:
            self._refresh_status()

    def _refresh_status(self) -> None:
        if self._status_view is None:
            return
        if self._busy:
            state, style = f"busy: {self._busy}", "bold yellow"
        elif self._elm is None:
            state, style = "disconnected", "bold red"
        else:
            state, style = "connected", "bold green"
        try:
            bus = self._bus()
        except Exception:  # noqa: BLE001 - the DOM is gone during teardown
            return
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(state, style=style)
        if self._live:
            text.append("  ● live", style="bold magenta")
        if self._hold is not None:
            module, level, deadline = self._hold
            what = "seed held" if level is None else "unlocked"
            left = max(0, round(deadline - time.monotonic()))
            text.append(f"  {module} {what} {left}s", style="bold magenta")
        text.append("  bus ", style="dim")
        text.append(_bus_label(bus))
        text.append("  port ", style="dim")
        text.append(self._port or "—", style="bold")
        text.append("  adapter ", style="dim")
        text.append(self._version or "—", style="bold")
        self._status_view.update(text)

    def _set_busy(self, label: str | None) -> None:
        try:
            widgets = list(self._main.query("#sidebar .narrow"))
            stop = self._main.query_one("#btn-stop", Button)
        except Exception:  # noqa: BLE001 - the DOM is gone during teardown
            return
        for widget in widgets:
            # Help and Disconnect (which also stops a run) always work.
            if isinstance(widget, Button) and widget.id not in ("btn-help", "btn-disconnect"):
                widget.disabled = label is not None
        stop.disabled = label is None
        self._refresh_status()

    # -- adapter handle hand-off (always called on the UI thread) ----------
    def _forget_adapter(self) -> tuple[SessionKeeper, Snapshot] | None:
        """Detach the current handle and return it so the worker can close it.

        Deliberately does no rendering: a drawing failure here would lose the
        handle (shutdown would no longer see it either), leaking an open port.
        """
        old, previous = self._elm, self._prev
        self._elm = None
        self._port = None
        self._prev = None
        self._version = ""
        self._hold = None
        self._leases.clear()
        self._car_vin, self._vin_asked = None, False
        return (old, previous) if old is not None else None

    def _forget_vin(self) -> None:
        """Clear a VIN *we* put in the field: the next car is probably another one."""
        try:
            field = self._main.query_one("#vin", Input)
        except Exception:  # noqa: BLE001 - the DOM is gone during teardown
            return
        if self._auto_vin and field.value == self._auto_vin:
            field.value = ""
        self._auto_vin = None

    def _adopt_adapter(self, elm: SessionKeeper, port: str, previous: Snapshot,
                       version: str) -> bool:
        """Take ownership of a freshly opened handle. False => keep it on the worker."""
        if self._closed:
            return False
        self._elm = elm
        self._port = port
        self._prev = previous
        self._version = version or "unknown adapter"
        self._generation += 1
        try:
            self._forget_vin()
            self._line(f"Connected to {port} ({self._version}).", "bold green")
            self._refresh_status()
        except Exception:  # noqa: BLE001 - never lose an adopted handle to a render error
            pass
        return True

    def _post_quiet(self, callback: Callable[..., object], *args: object) -> None:
        """Cosmetic UI update from a worker: never let it abort the caller.

        Used for status/button repaints, which must not be able to interrupt a
        cleanup path (closing the port) or leave the busy flag stuck.
        """
        try:
            self._post(callback, *args)
        except Exception:  # noqa: BLE001 - cosmetic only
            pass

    # -- worker plumbing ---------------------------------------------------
    @contextmanager
    def _exclusive(
        self, label: str, *, require_adapter: bool = True, wait: float = 0.0
    ) -> Iterator[SessionKeeper | None]:
        """Hold the adapter for one operation.

        Raises ``_Refused`` (before the body runs, so no lock is held) when the
        app is closing, no adapter is open, or another operation owns it. A
        positive `wait` gives a cancelled operation a moment to release the
        adapter first (used by Disconnect).
        """
        if self._closed:
            raise _Refused("app is shutting down")
        if require_adapter and self._elm is None:
            self._post(self._log_err, "Not connected — press c (or click Connect) first.")
            raise _Refused("no adapter")
        if self._busy is None:
            # The lock can only be taken by the keep-alive message of a held session.
            wait = max(wait, KEEPALIVE_GRACE_S)
        owned = self._lock.acquire(timeout=wait) if wait > 0 else self._lock.acquire(blocking=False)
        if not owned:
            self._post(
                self._log_warn,
                f"Adapter busy ({self._busy or 'another operation'}) — try again shortly.",
            )
            raise _Refused("busy")
        try:
            # Clear a stale Stop, then re-check under the lock: a shutdown that
            # began while we were waiting must not be undone, or a polling worker
            # would never see the cancellation it depends on.
            self._cancel.clear()
            if self._closed:
                raise _Refused("app is shutting down")
            if require_adapter and self._elm is None:  # lost while we waited
                raise _Refused("no adapter")
            self._busy = label
            self._post_quiet(self._set_busy, label)
            try:
                yield self._elm
            finally:
                self._busy = None
                self._post_quiet(self._set_busy, None)
        finally:
            self._lock.release()

    def _guarded(
        self, label: str, body: Callable[[SessionKeeper | None], str | None],
        require_adapter: bool = True, record: str | None = None, details: dict | None = None,
    ) -> None:
        """Worker entry point: hold the adapter, run `body`, report failures.

        ``record`` is the command name to store the run under (the CLI's names). `body`
        may return a session status; otherwise it is "ok", or "cancelled" after Stop.
        Offline operations pass ``require_adapter=False`` and ignore the handle;
        they still run under the same lock so the busy state stays truthful.
        """
        try:
            with self._exclusive(label, require_adapter=require_adapter) as elm:
                with self._recorded(record, details) as outcome:
                    outcome["status"] = body(elm)
        except _Refused:
            return  # already explained to the user by _exclusive
        except (AdapterError, ValueError) as exc:
            self._post(self._log_err, f"{label}: {exc}")
        except Elm327Error as exc:
            self._drop_adapter(label, exc)
        except Exception as exc:  # noqa: BLE001 - never let a driver error kill the UI
            self._post(self._log_err, f"{label}: {type(exc).__name__}: {exc}")

    @contextmanager
    def _recorded(self, command: str | None, details: dict | None) -> Iterator[dict]:
        """Store one run as a session, so History and reports see the TUI's work too."""
        outcome: dict = {"status": None}
        store = self._writable_store() if command else None
        if store is None:
            self._session = None
            yield outcome
            return
        self._session = store.start_session(command, {"ui": "tui", **(details or {})}, self._port)
        try:
            yield outcome
        except BaseException:
            outcome["status"] = "error"
            raise
        finally:
            status = outcome["status"] or ("cancelled" if self._cancel.is_set() else "ok")
            store.finish_session(self._session, status)
            self._session = None

    def _writable_store(self) -> Store | None:
        """The log database, or None when logging is off or unavailable."""
        if not self._logging:
            return None
        if self._store is None:
            try:
                self._store = Store(db_file=self._db)
            except Exception:  # noqa: BLE001 - persistence must never break a command
                return None
        return self._store if self._store.available else None

    def _open_readonly_store(self) -> Store | None:
        """Read-only database for the offline views; None when there is none."""
        try:
            store = Store(db_file=self._db, readonly=True)
        except Exception:  # noqa: BLE001
            return None
        return store if store.available else None

    def _event(self, kind: str, name: str, detail: dict) -> bool:
        """Log one guarded request; False if it was lost. Never pass it a seed or a key."""
        store = self._writable_store()
        saved = store is not None and store.event(self._session, kind, name, detail) is not None
        return saved or not self._logging

    def _drop_adapter(self, label: str, exc: Exception) -> None:
        """The adapter stopped answering: close it, so the status is true and c works."""
        stale = self._post(self._forget_adapter)
        if isinstance(stale, tuple):
            stale[0].close()  # no protocol restore: nobody is listening
        self._post_quiet(self._refresh_status)
        # After a write, "reconnect" alone would invite sending it again.
        what = f"{exc}" if isinstance(exc, OutcomeUnknown) else f"the adapter was lost ({exc})."
        self._post(self._log_err, f"{label}: {what} Check the cable, then press c to "
                                  "reconnect.")

    def _warn(self, message: str) -> None:
        """Warning line for worker threads (marshalled to the UI thread)."""
        self._post(self._line, "warning: " + message, "yellow")

    def _start(
        self, label: str, body: Callable[[SessionKeeper | None], str | None], *,
        require_adapter: bool = True, record: str | None = None, details: dict | None = None,
    ) -> None:
        if self._closed:
            return
        self.run_worker(
            partial(self._guarded, label, body, require_adapter, record, details),
            name=label,
            description=label,
            group="adapter",
            thread=True,
            exit_on_error=False,
        )

    def _start_offline(self, label: str, body: Callable[[], None]) -> None:
        """Run work that needs no adapter (local DB, plugin files)."""
        self._start(label, lambda _elm: body(), require_adapter=False)

    # -- keeping an unlock alive ---------------------------------------------
    def _start_keepalive(self, elm: SessionKeeper) -> None:
        """Send TesterPresent while idle, until the hold ends (UI thread)."""
        if self._keepalive_running or self._closed:
            return
        self._keepalive_running = True
        self.run_worker(partial(self._worker_keepalive, elm), name="Keep-alive",
                        group="keepalive", thread=True, exit_on_error=False)

    def _worker_keepalive(self, elm: SessionKeeper) -> None:
        lost: Exception | None = None
        while not self._closed:
            if not self._lock.acquire(timeout=0.5):
                continue  # an operation owns the adapter
            try:
                if self._elm is not elm:
                    break
                delay = elm.tick()
            except Elm327Error as exc:
                lost = exc
                break
            finally:
                self._lock.release()
            if delay is None:
                break
            time.sleep(min(delay, 0.5))
        self._post_quiet(self._hold_ended, elm)
        if lost is not None:
            self._drop_adapter("Keep-alive", lost)

    def _hold_started(self, elm: SessionKeeper, module: str, level: int | None) -> None:
        """Show what is held (``level`` None = a seed under review) and keep it alive."""
        if self._elm is not elm:
            return
        self._hold = (module, level, time.monotonic() + elm.hold_remaining())
        self._refresh_status()
        self._start_keepalive(elm)

    def _hold_ended(self, elm: SessionKeeper) -> None:
        self._keepalive_running = False
        if self._elm is elm and elm.hold_remaining() > 0:  # a new hold began meanwhile
            self._start_keepalive(elm)
            return
        hold, self._hold = self._hold, None
        self._refresh_status()
        if self._key_dialog is not None:
            self._key_dialog.expire("The seed has expired, so this key cannot be sent any "
                                    "more. Nothing was sent. Close this and start again.")
        elif hold is not None and hold[1] is not None:
            self._line(f"Module {hold[0]} is no longer kept unlocked (the limit is "
                       f"{HOLD_LIMIT_S:.0f} s, or another module was used). Run Security "
                       "access again before writing to it.", "yellow")

    # -- actions: connection ----------------------------------------------
    def action_connect(self) -> None:
        """Open the adapter on the remembered port, or auto-detect one."""
        if self._elm is not None:
            self.notify(f"Already connected to {self._port}.", markup=False)
            return
        self._start_connect(self._wanted_port)

    def action_ports(self) -> None:
        """Choose a serial port from a picker."""
        self._start_port_scan()

    def action_disconnect(self) -> None:
        """Restore the protocol snapshot, close the port and stop any watch."""
        if self._elm is None:
            self.notify("Not connected.", severity="warning", markup=False)
            return
        self._cancel.set()  # ask a running scan/watch to wind down
        self.run_worker(
            self._worker_disconnect,
            name="Disconnect",
            group="adapter",
            thread=True,
            exit_on_error=False,
        )

    def _start_port_scan(self) -> None:
        if self._closed:
            return
        self.run_worker(
            self._worker_scan_ports,
            name="Ports",
            group="scan",
            thread=True,
            exclusive=True,
            exit_on_error=False,
        )

    def _worker_scan_ports(self) -> None:
        """List serial ports off the event loop, then open the picker.

        Uses passive enumeration: obd.scan_serial() would open (and pulse the
        control lines of) the very adapter this app may already own.
        """
        self._post(self._push_port_picker, _list_serial_ports())

    def _push_port_picker(self, ports: list[str]) -> None:
        self._open_dialog(PortPicker(ports, self._port), self._port_chosen)

    def _port_chosen(self, selection: str | None) -> None:
        if selection is None:  # cancelled
            return
        self._wanted_port = selection or None
        self._start_connect(self._wanted_port)

    def _start_connect(self, port: str | None) -> None:
        if self._closed:
            return
        self.run_worker(
            partial(self._worker_connect, port),
            name="Connect",
            description="Connect",
            group="adapter",
            thread=True,
            exit_on_error=False,
        )

    def _worker_connect(self, port: str | None) -> None:
        """Open the adapter and hand the handle to the UI thread."""
        try:
            with self._exclusive("Connect", require_adapter=False):
                stale = self._post(self._forget_adapter)
                self._post_quiet(self._refresh_status)
                if isinstance(stale, tuple):
                    # Release before rendering anything: a drawing failure here
                    # must never skip the close.
                    _release_handle(*stale)
                    self._post(self._line, "Closed the previous adapter handle.", "dim")
                resolved = find_port(port)
                if resolved is None:
                    self._post(
                        self._log_err,
                        "No serial port found. Plug in the vLinker FS or choose one with p.",
                    )
                    return
                self._post(self._line, f"Opening {resolved} @ {DEFAULT_BAUD} baud…", "dim")
                elm, previous, version = _open_adapter(resolved)
                if self._post(self._adopt_adapter, elm, resolved, previous, version) is not True:
                    # The UI thread never took ownership (quit during connect):
                    # the handle is still ours, so close it here.
                    _release_handle(elm, previous)
        except _Refused:
            return  # busy / closing: _exclusive already told the user
        except Elm327Error as exc:
            self._post(self._log_err, f"Connect failed: {exc}")
        except Exception as exc:  # noqa: BLE001
            self._post(self._log_err, f"Connect failed: {type(exc).__name__}: {exc}")

    def _worker_disconnect(self) -> None:
        try:
            # Give a just-cancelled watch/scan a moment to release the adapter so
            # a single Disconnect press is enough when something is running.
            with self._exclusive("Disconnect", require_adapter=False, wait=2.0):
                stale = self._post(self._forget_adapter)
                self._post_quiet(self._forget_vin)
                self._post_quiet(self._refresh_status)
                if not isinstance(stale, tuple):
                    self._post(self._line, "Not connected.", "dim")
                    return
                _release_handle(*stale)
                self._post(self._line, "Adapter closed; protocol snapshot restored.", "dim")
        except _Refused:
            return
        except Exception as exc:  # noqa: BLE001
            self._post(self._log_err, f"Disconnect: {type(exc).__name__}: {exc}")

    # -- actions: reads ----------------------------------------------------
    # The engine-computer reads (generic OBD-II) are only served on CAN-C, so they do not
    # follow the bus selector; everything about modules does.
    def action_check(self) -> None:
        """The pre-trip check: engine codes, self-tests and every module on both networks."""
        self._start("Check the car", partial(self._do_check, self._typed_vin()), record="check",
                    details={"bus": "both", "start": "%03X" % capture.SCAN_START,
                             "end": "%03X" % capture.SCAN_END})

    def action_info(self) -> None:
        """Adapter identity, voltage, whether the car answers, and the VIN."""
        self._start("Info", self._do_info, record="info")

    def action_vin(self) -> None:
        """Read the VIN (mode 09 02, then UDS F190)."""
        self._start("VIN", self._do_vin, record="vin")

    def action_live(self) -> None:
        """Dump the current value of every supported OBD-II PID."""
        self._start("Live", self._do_live, record="live")

    def action_generic_dtc(self) -> None:
        """Stored/pending/permanent codes via plain OBD-II (modes 03/07/0A)."""
        self._start("OBD DTCs", partial(self._do_generic_dtc, self._typed_vin()), record="dtc")

    def action_scan(self) -> None:
        """One-shot VIN + engine codes + supported-PID count."""
        self._start("Scan", partial(self._do_scan, self._typed_vin()), record="scan")

    def action_modules(self) -> None:
        """Probe a CAN bus for UDS-responding modules."""
        rng = self._range_input()
        if rng is None:
            return
        identify = self._main.query_one("#identify", Switch).value
        self._start("Modules",
                    partial(self._do_modules, self._bus(), *rng, identify, self._typed_vin()),
                    record="modules", details={"bus": self._bus()})

    def _module_or_range(self) -> tuple[str | None, int, int] | None:
        """The Module field, or the scan range when it is blank; None = invalid."""
        ok, module = self._module_input(required=False)
        if not ok:
            return None
        if module is not None:
            return module, capture.SCAN_START, capture.SCAN_END
        rng = self._range_input()
        return None if rng is None else (None, *rng)

    def action_dtcs(self) -> None:
        """Read DTCs (UDS 0x19 02) from one module or every responding one."""
        target = self._module_or_range()
        if target is not None:
            self._start("DTCs", partial(self._do_dtcs, self._bus(), *target, self._typed_vin()),
                        record="dtc-all", details={"bus": self._bus(), "module": target[0]})

    def action_module_info(self) -> None:
        """Read the F186..F191 identification block for one module or a range."""
        target = self._module_or_range()
        if target is not None:
            self._start("Module info",
                        partial(self._do_module_info, self._bus(), *target, self._typed_vin()),
                        record="module-info", details={"bus": self._bus(), "module": target[0]})

    def action_read_did(self) -> None:
        """Read one or more DIDs (UDS 0x22) from a module."""
        ok, module = self._module_input(required=True)
        if not ok or module is None:
            return
        dids = _parse_dids(self._input("dids"))
        if dids is None:
            self._log_err("DIDs must be 4 hex digits each, e.g. F190,F187.")
            return
        bus = _target_bus(self._bus(), module)
        self._start("Read DID", partial(self._do_read_did, bus, module, dids, self._typed_vin()),
                    record="read-did", details={"bus": bus, "module": module})

    def action_readiness(self) -> None:
        """Readiness / I-M monitors (mode 01 PID 01)."""
        self._start("Readiness", self._do_readiness, record="readiness")

    def action_freeze(self) -> None:
        """Show the freeze-frame snapshot stored behind a DTC (mode 02)."""
        self._start("Freeze frame", self._do_freeze, record="freeze")

    def action_raw(self) -> None:
        """Send one raw AT/ST/OBD/UDS command to the adapter."""
        ok, module = self._module_input(required=False)
        if not ok:
            return
        # Fixed now, so what the dialog says is where the command goes.
        module = module or "7E0"
        bus = _target_bus(self._bus(), module)
        self._open_dialog(
            PromptDialog(
                "Raw adapter command",
                placeholder="22F190",
                hint=f"Hex requests go to module {_module_label(module)} on {_bus_label(bus)}; "
                "change the Module field or the bus to send elsewhere. AT/ST commands go to "
                "the adapter. Reads are sent, other requests ask first, and dangerous ones "
                "are refused.",
            ),
            partial(self._raw_command, bus, module),
        )

    def _raw_command(self, bus: str, module: str, command: str | None) -> None:
        if not command:
            return
        decision = raw_guard.classify(command)
        if decision.tier == raw_guard.DENY:
            where = {"security": " Use Security access (e) instead.",
                     "writes": " Use Write DID (W) or Routine (R) instead.",
                     }.get(decision.pointer or "", "")
            if decision.service in ("04", "14"):
                where = " To clear codes use 'pacifica-obd dtc --clear'."
            self._log_err(f"Not sent: {decision.reason}.{where}")
            return
        # Always the canonical form that was classified, never the text as typed.
        send = decision.command
        target = f"module {_module_label(module)} on {_bus_label(bus)}" \
            if decision.kind == "hex" else "the adapter"
        start = partial(self._start, "Raw", partial(self._do_raw, send, decision.kind, bus, module),
                        record="raw", details={"command": send, "bus": bus, "module": module})
        if decision.tier == raw_guard.READ:
            start()
            return

        def answered(confirmed: bool | None) -> None:
            if confirmed:
                start()
            else:
                self._line(f"Raw command {send} cancelled; nothing was sent.", "yellow")

        self._open_dialog(
            ConfirmDialog(f"Send {send} to {target}?",
                          f"{decision.reason}. This may change the vehicle or the adapter, and "
                          "cannot be undone from here.", expect=send),
            answered, wait=True)

    def action_watch(self) -> None:
        """Start/stop live PID polling."""
        if self._live:
            self.action_stop()
            return
        names = [name for name in re.split(r"[,\s]+", self._input("pids")) if name]
        commands, rejected = obd_generic.select_live(names)
        if rejected:
            self._log_err(f"Unknown live value: {', '.join(rejected)}. Live PIDs (l) lists the "
                          "names this car supports.")
            return
        if not commands:
            self._log_err("Give at least one live value, e.g. RPM,SPEED.")
            return
        interval = self._interval_input()
        if interval is not None:
            self._start("Watch", partial(self._do_watch, commands, interval), record="watch",
                        details={"pids": [command.name for command in commands]})

    def action_monitor(self) -> None:
        """Start/stop polling UDS DIDs on modules (stored as samples)."""
        if self._live:
            self.action_stop()
            return
        dids = _parse_dids(self._input("dids"))
        if dids is None:
            self._log_err("Monitor DIDs must be 4 hex digits each, e.g. F190,F187.")
            return
        interval = self._interval_input()
        target = self._module_or_range() if interval is not None else None
        if interval is None or target is None:
            return
        bus = self._bus() if target[0] is None else _target_bus(self._bus(), target[0])
        self._start(
            "Monitor",
            partial(self._do_monitor, bus, *target, dids, interval, self._typed_vin()),
            record="monitor", details={"bus": bus, "dids": len(dids)},
        )

    def action_capture(self) -> None:
        """Full snapshot (modules + DTCs + ID block) stored in the local DB."""
        rng = self._range_input()
        if rng is None:
            return
        typed = self._typed_vin()
        if typed is not None and not looks_like_vin(typed):
            self._log_warn(f"{typed!r} is not a valid 17-character VIN; storing under it anyway.")
        self._start("Capture", partial(self._do_capture, self._bus(), *rng, typed),
                    record="capture", details={"bus": self._bus()})

    # -- offline / local database -----------------------------------------
    def action_module_map(self) -> None:
        """Known module addresses (bundled dataset + optional ECU database)."""
        self._open_dialog(
            PromptDialog(
                "External ECU database path (optional)",
                # default_db() only builds a Path: no filesystem or SQLite work
                # happens on the event loop just to show the placeholder.
                placeholder=str(default_db() or ""),
                hint="Blank or missing file: the bundled module list is still shown.",
            ),
            self._module_map_path,
        )

    def _module_map_path(self, path: str | None) -> None:
        if path is not None:  # None = Esc; '' = no external database
            self._start_offline("Module map", partial(self._do_module_map, _parse_path(path)))

    def action_vehicles(self) -> None:
        """Vehicles with stored records (no adapter needed)."""
        self._start_offline("Vehicles", self._do_vehicles)

    def action_history(self) -> None:
        """Stored vehicles and recent sessions (no adapter needed)."""
        self._start_offline("History", self._do_history)

    def action_show(self) -> None:
        """Everything stored for the Vehicle VIN field (no adapter needed)."""
        vin = normalize_vin(self._input("vin"))
        if vin is None:
            self._log_err("Enter the VIN to show in the Vehicle / VIN field.")
            return
        self._start_offline("Show", partial(self._do_show, vin))

    def action_seedkey(self) -> None:
        """Recover a short per-ECU secret from observed seed/key pairs."""
        self._open_form(
            FormDialog(
                "Seed→key recovery",
                [
                    Field("pairs", "Seed:key pairs (hex)", placeholder="1234:ABCD,5678:EF01",
                          hint="Comma-separated observations of the same ECU."),
                    Field("algorithm", "Algorithm file", placeholder="~/my_algorithm.py",
                          hint="Python file exposing algorithm(seed, secret) -> key."),
                    Field("width", "Secret width (bytes)", value="2",
                          hint=f"1..{MAX_BRUTE_WIDTH}; width 3 takes a few seconds. "
                               "Use the CLI for width 4 (it can run for hours)."),
                ],
                validate=self._validate_seedkey,
            ),
            self._seedkey_run,
        )

    def _validate_seedkey(self, values: dict) -> str | None:
        pairs = str(values.get("pairs", "")).strip()
        if not pairs:
            return "Give at least one SEED:KEY observation."
        algorithm = _parse_path(str(values.get("algorithm", "")))
        if algorithm is None:
            return "Point at a Python file exposing algorithm(seed, secret) -> key."
        try:
            width = int(str(values.get("width", "2")).strip() or "2")
        except ValueError:
            return "Width must be a number (bytes)."
        if not 1 <= width <= MAX_BRUTE_WIDTH:
            return (
                f"Width must be 1..{MAX_BRUTE_WIDTH} in the TUI. A 4-byte secret is "
                f"2**32 candidates: run 'pacifica-obd seedkey-brute --width 4' instead."
            )
        return None

    def _seedkey_run(self, values: dict | None) -> None:
        if not values:
            return
        self._start_offline(
            "Seed→key",
            partial(
                self._do_seedkey,
                str(values.get("pairs", "")),
                _parse_path(str(values.get("algorithm", ""))) or "",
                int(str(values.get("width", "2")).strip() or "2"),
            ),
        )

    # -- guarded writes ----------------------------------------------------
    def action_security(self) -> None:
        """UDS 0x27: read a seed, optionally send the matching key."""
        self._open_form(
            FormDialog(
                "Security access (UDS 0x27)",
                [
                    Field("module", "Module request ID", value=self._module_default(),
                          placeholder="744",
                          hint="It must answer an extended session or we refuse."),
                    Field("level", "Security level (odd)", value="1"),
                    Field("unlock", "Prepare a key to unlock it", value="0", kind="switch"),
                    Field("device-id", "Device ID (optional)",
                          hint="Needed when a module has several possible key algorithms."),
                    Field("variant", "Variant ID (optional, hex 0x.. or decimal)"),
                    Field("provider", "Key provider file (optional)",
                          placeholder="~/my_provider.py",
                          hint="Python file exposing key_for(seed, **ctx) -> int. It is run. "
                               "Leave blank to use the built-in algorithms."),
                ],
                hint="Reading a seed changes nothing. A key is shown first and only sent "
                     f"after you confirm it. {UNLOCK_NOTICE}",
                validate=self._validate_security,
                submit_label="Continue",
            ),
            self._security_review,
        )

    def _validate_security(self, values: dict) -> str | None:
        module = _parse_module_id(values["module"])
        if module is None:
            return "Module must be an 11-bit hex request ID (e.g. 744)."
        try:
            level = int(values["level"].strip() or "1", 0)
        except ValueError:
            return "Level must be a number."
        if not 1 <= level <= 0x7D or level % 2 == 0:
            return "Level must be an odd number in 1..125 (0x7D)."
        ids = self._security_ids(values)
        if ids is None:
            return "Device ID and variant must be numbers (or blank)."
        if not values["unlock"] or _parse_path(values["provider"]) is not None:
            return None  # an explicit provider always wins
        provider, info = resolve_builtin(module, level, **ids)
        return None if provider is not None else f"No key can be computed: {_reason(info)}."

    @staticmethod
    def _security_ids(values: dict) -> dict | None:
        """Parse the optional device ID / variant fields (None = invalid)."""
        out: dict = {"device_id": None, "variant_id": None}
        for field, key in (("device-id", "device_id"), ("variant", "variant_id")):
            text = values[field].strip()
            if not text:
                continue
            try:
                out[key] = int(text, 0)
            except ValueError:
                return None
        return out

    def _security_review(self, values: dict | None) -> None:
        if not values:
            return
        # The bus is fixed here, on the UI thread, so the confirmation and the
        # request it describes cannot disagree.
        module = _parse_module_id(values["module"]) or ""
        bus = _target_bus(self._bus(), module)
        level = int(values["level"].strip() or "1", 0)
        details = {"bus": bus, "module": module, "level": level}
        if not values["unlock"]:
            self._start("Security", partial(self._do_security_seed, bus, module, level),
                        record="security", details=details)
            return
        self._start(
            "Security",
            partial(self._do_security_prepare, bus, module, level,
                    _parse_path(values["provider"]), self._security_ids(values) or {}),
            record="security", details=details,
        )

    def _security_section(self, bus: str, module: str, level: int, what: str) -> None:
        self._post(self._section,
                   f"{what} 0x27 level {level:02X} — {_module_label(module)} on {_bus_label(bus)}")

    def _do_security_seed(self, bus: str, module: str, level: int, elm: SessionKeeper) -> None:
        """Read the security seed (0x27) without sending any key."""
        self._security_section(bus, module, level, "Security seed")
        self._leases.invalidate(module, level, bus)  # a new seed replaces a reviewed one
        session = elm.open(bus, module, timeout_ms=DEFAULT_TIMEOUT_MS)
        result = request_seed(elm, level, wait=read_wait(DEFAULT_TIMEOUT_MS),
                              expect_header=session.response_id)
        self._event("security", module, {"bus": bus, "level": level, "status": result["status"]})
        if result["status"] == "ok":
            self._post(self._write_table, "Security seed", ["Item", "Value"],
                       [("Module", _module_label(module)), ("Bus", _bus_label(bus)),
                        ("Level", "0x%02X" % level), ("Seed", result["seed"])])
            self._post(self._line, "Seed read only; no key was sent and the module stays locked.",
                       "dim")
        else:
            self._seed_failed(result)

    def _seed_failed(self, result: dict) -> None:
        """There is no seed to work with, or no key for it. Nothing was at risk."""
        status = result["status"]
        if status == "already_unlocked":
            self._security_result(result)
            return
        why = result.get("nrc_text") or result.get("reason") or _SEED_TEXT.get(status, status)
        self._post(self._line, f"No key was sent: {why}.", "bold yellow")

    def _security_result(self, result: dict) -> None:
        rows, style = _outcome_rows(result)
        self._post(self._line, f"Security access: {rows[0][1]}.", style)
        self._post(self._write_table, "Security result", ["Item", "Value"],
                   [row for row in rows if row[0] != "Request"])

    def _do_security_prepare(
        self, bus: str, module: str, level: int, provider_path: str | None, ids: dict,
        elm: SessionKeeper,
    ) -> None:
        """Read one seed and compute the key, then hand the exact request to the UI."""
        self._security_section(bus, module, level, "Security unlock")
        ignored = ""
        if provider_path is not None:
            try:
                provider = load_provider(provider_path)
            except SeedKeyError as exc:
                self._post(self._log_err, str(exc))
                return
            algorithm = f"provider file {provider_path}"
        else:
            provider, info = resolve_builtin(module, level, **ids)
            if provider is None:
                self._post(self._log_err, f"No key can be computed: {_reason(info)}. "
                                          "Nothing was sent.")
                return
            algorithm = f"built-in algorithm {info['algorithm']}"
            if info.get("ignored_ids"):
                ignored = "Not used to choose the algorithm: " + ", ".join(
                    f"{name} {value}" for name, value in info["ignored_ids"].items()) + ". "
        result = prepare_unlock(elm, self._leases, bus=bus, module=module, level=level,
                                provider=provider, generation=str(self._generation),
                                timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel)
        self._event("security", module, {"bus": bus, "level": level, "status": result["status"]})
        if result["status"] == "preview":
            self._post(self._security_confirm_key, elm, bus, module, level, result,
                       f"Key from {algorithm}. {ignored}")
            return
        self._seed_failed(result)
        if result["status"] == "already_unlocked":
            self._post(self._hold_started, elm, module, level)

    def _security_confirm_key(
        self, elm: SessionKeeper, bus: str, module: str, level: int, preview: dict, about: str
    ) -> None:
        """Show the exact key request (UI thread) and ask before sending it."""
        request = preview["request"]
        self._line(_WRITE_WARNING, "bold red")
        self._line(UNLOCK_NOTICE, "yellow")
        self._line(f"Request under review: {request} (seed {preview['seed']}) for module "
                   f"{_module_label(module)} on {_bus_label(bus)}.", "yellow")

        def answered(confirmed: bool | None) -> None:
            self._key_dialog = None
            if confirmed:
                self._start(
                    "Security",
                    partial(self._do_security_send_key, bus, module, level, preview["token"]),
                    record="security", details={"bus": bus, "module": module, "level": level})
                return
            elm.close_session()  # stop keeping the seed alive
            self._line("Security unlock not sent; the module stays locked.", "yellow")

        dialog = ConfirmDialog(
            f"Send the key {request} to module {_module_label(module)} on {_bus_label(bus)}?",
            f"{about}A wrong key can lock the module for a while or for good. Seed "
            f"{preview['seed']} is held for {HOLD_LIMIT_S:.0f} seconds. {UNLOCK_NOTICE}",
            expect=module, expect_label=f"the module ID {module}", confirm_label="Send key")
        self._key_dialog = dialog
        self._hold_started(elm, module, None)
        self._open_dialog(dialog, answered, wait=True)

    def _do_security_send_key(
        self, bus: str, module: str, level: int, token: str, elm: SessionKeeper
    ) -> None:
        """Send the reviewed key once, against the seed it was computed from."""
        self._security_section(bus, module, level, "Security unlock")
        result = confirm_unlock(elm, self._leases, token, bus=bus, module=module, level=level,
                                generation=str(self._generation), timeout_ms=DEFAULT_TIMEOUT_MS,
                                cancel=self._cancel)
        self._event("security", module, {"bus": bus, "level": level, "status": result["status"],
                                         "nrc": result.get("nrc"), "sent": result["sent"]})
        if not result["sent"] and result.get("reason"):
            self._post(self._line, f"No key was sent: {result['reason']}.", "bold yellow")
            return
        self._security_result(result)
        if result["unlocked"]:
            self._post(self._hold_started, elm, module, level)
            self._post(self._line, f"The module is kept unlocked for up to {HOLD_LIMIT_S:.0f} "
                                   "seconds. Reading another module ends it sooner.", "green")

    def _module_default(self) -> str:
        """Prefill the write forms from the Module field, if that is valid."""
        return _parse_module_id(self._input("module")) or ""

    def action_write_did(self) -> None:
        """UDS 0x2E WriteDataByIdentifier (guarded)."""
        self._open_form(
            FormDialog(
                "Write data identifier (UDS 0x2E)",
                [
                    Field("module", "Module request ID", value=self._module_default(),
                          placeholder="744",
                          hint="It must answer an extended session or we refuse."),
                    Field("did", "DID (4 hex)", placeholder="F190"),
                    Field("data", "Data (even-length hex)", placeholder="01"),
                ],
                hint="Writes module configuration. This tool cannot undo it. Most writes need "
                     "Security access first.",
                validate=self._validate_write_did,
                submit_label="Review",
            ),
            self._write_did_confirm,
        )

    def _validate_write_did(self, values: dict) -> str | None:
        if _parse_module_id(values["module"]) is None:
            return "Module must be an 11-bit hex request ID (e.g. 744)."
        if _parse_did(values["did"]) is None:
            return "DID must be 4 hex digits, e.g. F190."
        if _parse_hex_payload(values["data"]) is None:
            return "Data must be non-empty, even-length hex, e.g. 01."
        return None

    def _write_did_confirm(self, values: dict | None) -> None:
        if not values:
            return
        did = _parse_did(values["did"])
        data = _parse_hex_payload(values["data"])
        if did is None or data is None:
            return
        self._review_guarded(
            "Write DID", _parse_module_id(values["module"]) or "",
            f"Writes {data} to DID {did:04X}.", record="write-did",
            details={"did": "%04X" % did, "data": data},
            preview=guarded.preview_write_did, execute=guarded.execute_write_did,
            params={"did": did, "data": data})

    def action_routine(self) -> None:
        """UDS 0x31 RoutineControl (guarded)."""
        self._open_form(
            FormDialog(
                "Routine control (UDS 0x31)",
                [
                    Field("module", "Module request ID", value=self._module_default(),
                          placeholder="744",
                          hint="It must answer an extended session or we refuse."),
                    Field("rid", "Routine ID (4 hex)", placeholder="0203"),
                    Field("sub", "Sub-function", value="1", kind="select",
                          options=(("1 start", "1"), ("2 stop", "2"), ("3 request results", "3"))),
                    Field("data", "Data (optional hex)", placeholder="",
                          hint="Blank is fine; some routines take no data."),
                ],
                hint="Routines can move parts of the car or change calibrations. Most need "
                     "Security access first.",
                validate=self._validate_routine,
                submit_label="Review",
            ),
            self._routine_confirm,
        )

    def _validate_routine(self, values: dict) -> str | None:
        if _parse_module_id(values["module"]) is None:
            return "Module must be an 11-bit hex request ID (e.g. 744)."
        if _parse_did(values["rid"]) is None:
            return "Routine ID must be 4 hex digits, e.g. 0203."
        if _parse_hex_payload(values["data"], allow_empty=True) is None:
            return "Data must be even-length hex, or blank."
        return None

    def _routine_confirm(self, values: dict | None) -> None:
        if not values:
            return
        rid = _parse_did(values["rid"])
        data = _parse_hex_payload(values["data"], allow_empty=True)
        if rid is None or data is None:
            return
        sub = int(values["sub"])
        verb = {1: "Starts", 2: "Stops", 3: "Asks for the results of"}[sub]
        self._review_guarded(
            "Routine", _parse_module_id(values["module"]) or "",
            f"{verb} routine {rid:04X}. It can move parts of the car or change calibrations.",
            record="routine", details={"rid": "%04X" % rid, "sub": sub, "data": data},
            preview=guarded.preview_routine, execute=guarded.execute_routine,
            params={"rid": rid, "sub": sub, "data": data})

    def _review_guarded(self, label: str, module: str, effect: str, *, record: str,
                        details: dict, preview: Callable, execute: Callable,
                        params: dict) -> None:
        """Read the present state, then ask, then send once (:mod:`pacifica_obd.guarded`)."""
        bus = _target_bus(self._bus(), module)
        params = {"bus": bus, "module": module, "timeout_ms": DEFAULT_TIMEOUT_MS, **params}
        details = {"bus": bus, **details}
        self._start(f"{label} review",
                    partial(self._do_preview, label, effect, record, details, preview, execute,
                            params),
                    record=f"{record}-preview", details={"module": module, **details})

    def _do_preview(self, label: str, effect: str, record: str, details: dict,
                    preview: Callable, execute: Callable, params: dict,
                    elm: SessionKeeper) -> str | None:
        module = params["module"]
        try:
            seen = preview(elm, cancel=self._cancel, **params)
        except guarded.OperationCancelled:
            self._post(self._line, f"{label} stopped; nothing was sent.", "yellow")
            return "cancelled"
        except (AdapterError, Elm327Error) as exc:
            self._event("write-preview", module, {**details, "status": "refused",
                                                  "reason": str(exc)})
            raise
        if not self._event("write-preview", module, {
                **details, "status": "previewed", "request": seen["request"],
                "current": seen["current"]}):
            raise AdapterError(guarded.NOT_SAVED)
        if seen["unlocked_level"] is not None:  # the preview held it for longer
            self._post(self._hold_started, elm, module, seen["unlocked_level"])
        if seen["current"] is not None:
            params = {**params, "expected_current": seen["current"]}
        params = {**params, "expected_level": seen["unlocked_level"]}
        send = partial(self._do_guarded, label, record, details, execute, params, elm,
                       guarded.confirmation())
        self._post(self._confirm_guarded, label, effect, record, details, seen, send)
        return None

    def _confirm_guarded(self, label: str, effect: str, record: str, details: dict,
                         seen: dict, send: Callable) -> None:
        """Show what will be sent (UI thread); send it if the module ID is typed."""
        if self._cancel.is_set() or self._elm is None:
            self._line(f"{label} stopped; nothing was sent.", "yellow")
            return
        module, bus, request = seen["module"], seen["bus"], seen["request"]
        current = seen["current"]
        self._line(_WRITE_WARNING, "bold red")
        self._line(f"Request under review: {request} for module {_module_label(module)} on "
                   f"{_bus_label(bus)}.", "yellow")
        if current is not None:
            self._line(f"Current value: {current}. Keep it: it is what to write back.", "yellow")

        def answered(confirmed: bool | None) -> None:
            if confirmed:
                self._start(label, send, record=record, details={"module": module, **details})
            else:
                self._line(f"{label} cancelled; nothing was sent.", "yellow")

        self._open_dialog(
            ConfirmDialog(
                f"Send {request} to module {_module_label(module)} on {_bus_label(bus)}?",
                (f"The value is {current} now. " if current is not None else "")
                + f"{effect} "
                + (f"The module is unlocked for {HOLD_LIMIT_S:.0f} seconds more. "
                   if seen["unlocked_level"] is not None else
                   "This app has not unlocked the module, so it will probably refuse. ")
                + "This tool cannot undo it.",
                expect=module, expect_label=f"the module ID {module}"),
            answered, wait=True)

    def _do_guarded(self, label: str, record: str, details: dict, execute: Callable,
                    params: dict, reviewed: SessionKeeper, authorize: Callable,
                    elm: SessionKeeper) -> str | None:
        """Send one reviewed 0x2E/0x31 request (already confirmed by the caller)."""
        module, bus = params["module"], params["bus"]
        self._post(self._section, f"{label} — {_module_label(module)} on {_bus_label(bus)}")
        try:
            if elm is not reviewed:
                raise guarded.ConfirmationExpired(
                    "the adapter was reconnected since the review; nothing was sent. Start again")
            # Reuses an unlocked session; a new one would lock the module again.
            result = execute(elm, cancel=self._cancel, authorize=authorize, **params)
        except guarded.OperationCancelled:
            self._post(self._line, f"{label} stopped; nothing was sent.", "yellow")
            return "cancelled"
        except (AdapterError, Elm327Error) as exc:
            self._event(record, module, {
                **details, "reason": str(exc),
                "status": "unknown" if isinstance(exc, OutcomeUnknown) else "not_sent"})
            raise
        self._event(record, module, {**details, "status": result["status"],
                                     "nrc": result.get("nrc"), "raw": result.get("raw"),
                                     "current": result.get("current")})
        rows, style = _outcome_rows(result)
        self._post(self._line, f"{label}: {rows[0][1]}.", style)
        self._post(self._write_table, f"{label} result", ["Item", "Value"],
                   [("Module", _module_label(module)), ("Bus", _bus_label(bus)), *rows])
        if result.get("nrc") == "33":
            self._post(self._line, "The module is locked. Run Security access (e), then send this "
                                   f"within {HOLD_LIMIT_S:.0f} seconds.", "yellow")
        # Never None: a Stop that came too late must not record it as cancelled.
        return "ok" if result["sent"] else result["status"]

    def action_help(self) -> None:
        """Show every action and key."""
        self._open_dialog(HelpScreen(), lambda _result: None)

    def action_stop(self) -> None:
        """Ask the running operation to stop after its current request."""
        if self._busy is None:
            self.notify("Nothing is running.", severity="warning", markup=False)
            return
        self._cancel.set()
        running = self._busy.split(" · ")[0]  # without the progress note
        self.notify(f"Stopping {running} after the current request…", markup=False)

    def action_clear_log(self) -> None:
        if self._log_view is not None:
            self._log_view.clear()

    # -- action helpers (UI thread) ---------------------------------------
    def _input(self, widget_id: str) -> str:
        return self._main.query_one("#" + widget_id, Input).value

    def _bus(self) -> str:
        return str(self._main.query_one("#bus", Select).value)

    def _typed_vin(self) -> str | None:
        """The VIN the *user* typed; one we filled in ourselves does not count."""
        value = normalize_vin(self._input("vin"))
        return None if value == self._auto_vin else value

    def _range_input(self) -> tuple[int, int] | None:
        rng = _parse_range(self._input("range"))
        if rng is None:
            self._log_err(f"Scan range must look like {SCAN_RANGE} (hex, 11-bit, start <= end).")
        return rng

    def _interval_input(self) -> float | None:
        interval = _parse_interval(self._input("interval"))
        if interval is None:
            self._log_err("Interval must be a number between 0.2 and 10 seconds.")
        return interval

    def _open_form(
        self, dialog: FormDialog, callback: Callable[[dict | None], None]
    ) -> None:
        self._open_dialog(dialog, callback)

    def _module_input(self, *, required: bool) -> tuple[bool, str | None]:
        """Validate the Module field.

        Returns ``(ok, module)``; ``(True, None)`` means "blank, so scan the
        range". An *invalid* value returns ``(False, None)`` so callers abort
        instead of silently scanning every module.
        """
        text = self._input("module").strip()
        if not text:
            if required:
                self._log_err("Enter a module request ID (e.g. 7E0) in the Module field.")
                return False, None
            return True, None
        module = _parse_module_id(text)
        if module is None:
            self._log_err(f"Module {text!r} is not an 11-bit hex CAN ID (000-7FF).")
            return False, None
        return True, module

    # -- button dispatch ---------------------------------------------------
    @on(Button.Pressed)
    def _button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        handler = {
            "btn-connect": self.action_connect,
            "btn-port": self.action_ports,
            "btn-disconnect": self.action_disconnect,
            "btn-check": self.action_check,
            "btn-info": self.action_info,
            "btn-vin": self.action_vin,
            "btn-live": self.action_live,
            "btn-generic-dtc": self.action_generic_dtc,
            "btn-modules": self.action_modules,
            "btn-dtcs": self.action_dtcs,
            "btn-modinfo": self.action_module_info,
            "btn-readdid": self.action_read_did,
            "btn-readiness": self.action_readiness,
            "btn-freeze": self.action_freeze,
            "btn-scan": self.action_scan,
            "btn-raw": self.action_raw,
            "btn-watch": self.action_watch,
            "btn-monitor": self.action_monitor,
            "btn-capture": self.action_capture,
            "btn-modmap": self.action_module_map,
            "btn-vehicles": self.action_vehicles,
            "btn-history": self.action_history,
            "btn-show": self.action_show,
            "btn-seedkey": self.action_seedkey,
            "btn-security": self.action_security,
            "btn-write-did": self.action_write_did,
            "btn-routine": self.action_routine,
            "btn-stop": self.action_stop,
            "btn-clear": self.action_clear_log,
            "btn-help": self.action_help,
        }.get(event.button.id or "")
        if handler is not None:
            handler()

    @on(Select.Changed)
    def _bus_changed(self, event: Select.Changed) -> None:
        self._refresh_status()

    # ===================================================================== #
    # operation bodies — these run on a worker thread with the adapter lock
    # and must only touch the UI through self._post(...)
    # ===================================================================== #
    def _obd(self, elm: SessionKeeper) -> ElmObd:
        return ElmObd(elm, port=self._port, timeout_ms=DEFAULT_TIMEOUT_MS)

    def _progress(self, event: dict) -> None:
        """Show how far a module scan is (called by :mod:`capture`)."""
        kind = event["kind"]
        if kind == "bus":
            self._post(self._line, f"Scanning {_bus_label(event['bus'])}…", "dim")
        elif kind == "found":
            self._post(self._line, f"  found {_module_label(event['request_id'])}", "dim")
        elif kind == "module":
            self._post(self._line, f"  read {_module_label(event['request_id'])}", "dim")
        elif kind == "probe" and int(event["request_id"], 16) % 16 == 0:
            self._post_quiet(self._show_probe, event["request_id"], event["service"])

    def _show_probe(self, module: str, service: str) -> None:
        if self._busy:
            self._busy = f"{self._busy.split(' · ')[0]} · trying {module} ({service})"
            self._refresh_status()

    def _stopped(self, what: str = "the results above are partial") -> bool:
        """If Stop was pressed, say so; a cut-short scan must not look complete."""
        if self._cancel.is_set():
            self._post(self._line, f"Stopped: {what}.", "bold yellow")
            return True
        return False

    # -- which car this is ---------------------------------------------------
    def _learn_vin(self, vin: str | None) -> None:
        """Remember a VIN the car itself reported, and store this run under it."""
        vin = normalize_vin(vin)
        if vin is None or not looks_like_vin(vin):
            return
        self._car_vin, self._vin_asked = vin, True
        store = self._writable_store()
        if store is not None and self._session is not None:
            store.upsert_vehicle(vin, year=year_from_vin(vin))
            store.backfill_vin(self._session, vin)

    def _tag_vin(self, elm: SessionKeeper, typed: str | None) -> str | None:
        """The VIN to store rows under: the car's own, else what the user typed.

        Asked once per connection, before a read whose result is stored. Not while a
        module is held unlocked: asking other modules would end that.
        """
        if self._car_vin is None and not self._vin_asked and not elm.hold_remaining() \
                and self._writable_store() is not None:
            conn = self._obd(elm)
            if obd_generic.link_state(conn) == "car":
                self._vin_asked = True
                self._learn_vin(obd_generic.read_vin(conn) or capture.read_uds_vin(
                    elm, timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel))
        if self._car_vin is None:
            self._learn_typed(typed)
            return typed
        if typed is not None and typed != self._car_vin:
            self._warn(f"this car reports VIN {self._car_vin}, not the one in the VIN field. "
                       "The results are stored under the car's own VIN.")
        self._learn_vin(self._car_vin)
        return self._car_vin

    def _learn_typed(self, typed: str | None) -> None:
        store = self._writable_store()
        if typed is not None and store is not None and self._session is not None:
            store.upsert_vehicle(typed, year=year_from_vin(typed))
            store.backfill_vin(self._session, typed)

    # -- the pre-trip check ----------------------------------------------------
    def _do_check(self, typed: str | None, elm: SessionKeeper) -> str | None:
        """Read everything the verdict needs, then say it. A part that fails is a gap."""
        self._post(self._section, "Pre-trip check")
        self._post(self._line, "Reads the trouble codes of the whole car. Nothing is cleared or "
                               "changed. It can take a few minutes; s stops it.", "dim")
        problems: list[str] = []
        lost: list[Elm327Error] = []

        def part(text: str, read: Callable[[], object]) -> object:
            if lost or self._cancel.is_set():
                return None
            self._post(self._line, text, "dim")
            try:
                return read()
            except Elm327Error as exc:  # what was read until now still counts
                lost.append(exc)
                problems.append(f"The adapter was lost: {exc}")
            except Exception as exc:  # noqa: BLE001 - one failed part must not end the check
                problems.append(str(exc) or type(exc).__name__)
            return None

        # The plug can move to another car without a disconnect, so what an earlier read
        # said does not count: only this check's own answer, or else what the user typed.
        self._car_vin, self._vin_asked = None, True
        part("Asking which car this is…", lambda: self._learn_vin(
            obd_generic.read_vin(self._obd(elm)) or capture.agreed_vin(
                elm, [("can-c", "7E0")], timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel)))
        generic = part("Reading the engine codes…",
                       lambda: obd_generic.read_codes(self._obd(elm)))
        readiness = part("Reading the emissions self-tests…",
                         lambda: obd_generic.read_readiness(self._obd(elm)))
        modules: list[dict] = []
        scan = part("Asking the car's modules…", lambda: capture.scan_codes(
            elm, bus="both", timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel,
            progress=self._progress, results=modules))
        if scan is None:  # cut short, which is not the same as a car that is silent
            scan = {"buses": ["can-c", "can-ihs"], "modules": modules,
                    "cancelled": self._cancel.is_set(), "failed": not self._cancel.is_set()}
        # Whether something could not be read is settled here; the VIN is only about where
        # the results are kept.
        failed, unread = bool(problems), list(problems)
        if self._car_vin is None:
            answered = [(row["bus"], row["request_id"]) for row in modules
                        if row["status"] in ("ok", "negative")]
            part("Asking the modules which car this is…", lambda: self._learn_vin(
                capture.agreed_vin(elm, answered[:4], agree=2, timeout_ms=DEFAULT_TIMEOUT_MS,
                                   cancel=self._cancel)))
        vin = self._tag_vin(elm, typed)
        if self._car_vin is None:
            self._vin_asked = False  # the next read may ask again
        if generic is not None:
            self._store_codes(vin, generic)
        self._store_module_codes(vin, modules)
        # The code scan searches for the modules itself, so its list is the discovery.
        self._show_check(verdict.assess(scan, scan, generic, readiness), scan, unread, vin)
        if lost:
            raise lost[0]
        # Not "ok": other screens would take the scan for a complete one.
        return "error" if failed else None

    def _show_check(self, result: dict, scan: dict, problems: list[str],
                    vin: str | None) -> None:
        """Findings first and the verdict last, where a terminal leaves the reader."""
        level, steps, note = result["level"], result["next_steps"], None
        this_car = [one for one in self._checks if not (one.vin and vin and one.vin != vin)]
        standing = [one for one in this_car
                    if verdict.still_stands(result, one.level, one.modules)]
        if standing:
            worst = next((one for one in standing if one.level == verdict.DO_NOT_DRIVE),
                         standing[-1])
            note = (f'The check at {worst.at} said "{verdict.LEVEL_TEXT[worst.level]}". This one '
                    "could not read everything, so what that check found still stands.")
            if not (vin and worst.vin):
                note = "If this is still the same car: " + note[0].lower() + note[1:]
            if level == verdict.READY:
                level = worst.level
                steps = [f"Have what the check at {worst.at} found looked at. A module that had "
                         "a code then cannot report codes now, so this check cannot tell "
                         "whether it is gone."]
        # An earlier fault is forgotten only once a full check of that car did not need it.
        self._checks = [one for one in self._checks
                        if one.vin != vin or not verdict.settles(result, one.modules)]
        if result["level"] in (verdict.ATTENTION, verdict.DO_NOT_DRIVE):
            self._checks.append(_Check(time.strftime("%H:%M"), result["level"],
                                       verdict.modules_with_codes(scan), vin))
        reasons = result["reasons"] or (["Every module answered and none has a trouble code."]
                                        if level == verdict.READY else [])
        self._post(self._bullets, "What was found", reasons)
        self._post(self._bullets, "Could not be checked",
                   list(dict.fromkeys(result["missing"] + problems)))
        headline = Text("\n")
        headline.append(f" {verdict.LEVEL_TEXT[level].upper()} ", style=_LEVEL_STYLE[level])
        self._post(self._write, headline)
        if note:
            self._post(self._line, note, "bold yellow")
        self._post(self._bullets, "What to do next", steps)
        self._post(self._line, "This reads trouble codes. It cannot see tyres, brake wear or "
                               "leaks.", "dim")

    def _bullets(self, title: str, lines: list[str]) -> None:
        if not lines:
            return
        self._line(title, "bold")
        for line in lines:
            row = Table.grid(padding=(0, 1))  # keeps wrapped lines under their own text
            row.add_column(no_wrap=True)
            row.add_column(overflow="fold")
            row.add_row("  •", Text(line))
            self._write(row)

    # -- the engine computer (generic OBD-II) ----------------------------------
    def _do_info(self, elm: SessionKeeper) -> None:
        self._post(self._section, "Adapter / vehicle info")
        info = obd_generic.connection_info(self._obd(elm))
        answering = info["link"] == "car"
        self._learn_vin(info["vin"])
        self._post(self._write_table, "Connection info", ["Item", "Value"], [
            ("Adapter", info["adapter"] or self._version or "—"),
            ("Port", self._port or "—"),
            ("Protocol", info["protocol"]),
            ("Voltage", obd_generic.value_text(info["voltage"]) or "not read"),
            ("Vehicle", "answering" if answering else "not answering"),
            ("VIN (09 02)", info["vin"] or ("not reported; try VIN (v)" if answering
                                            else "not read")),
        ])
        if not answering:
            self._post(self._line, "The adapter works, but the car is not answering. Turn the "
                                   "ignition to ON and try again.", "bold yellow")

    def _read_any_vin(self, elm: SessionKeeper, conn: ElmObd) -> tuple[str | None, str]:
        self._vin_asked = True
        vin = obd_generic.read_vin(conn)
        if vin:
            return vin, "mode 09 02"
        self._post(self._line, "Mode 09 02 gave no VIN; asking the modules (UDS F190)…", "dim")
        return capture.read_uds_vin(elm, timeout_ms=DEFAULT_TIMEOUT_MS,
                                    cancel=self._cancel), "UDS F190"

    def _do_vin(self, elm: SessionKeeper) -> None:
        self._post(self._section, "VIN")
        vin, source = self._read_any_vin(elm, self._obd(elm))
        if vin is None:
            if not self._stopped("no VIN was read"):
                self._post(self._line, "No VIN was read: nothing answered mode 09 02 or UDS F190. "
                                       "Is the ignition on?", "bold yellow")
            return
        self._learn_vin(vin)
        self._post(self._line, f"VIN: {vin}  ({source})", "bold green")

    def _show_codes(self, codes: dict) -> None:
        """The three generic code lists, each with how its read went."""
        rows: list[tuple[str, ...]] = []
        for kind, label in _CODE_KINDS:
            status = codes["read"][kind]
            rows += [(label, dtc["code"], dtc["description"] or "") for dtc in codes[kind] or []]
            if status != "ok":
                why = _READ_TEXT.get(status, status)
                rows.append((label, "—", f"incomplete: {why}" if codes[kind] else why))
            elif not codes[kind]:
                rows.append((label, "none", ""))
        self._post(self._write_table, "Engine trouble codes (modes 03/07/0A)",
                   ["List", "Code", "Description"], rows)
        # Many cars have no permanent list, but every car must have the stored one.
        failed = [label.lower() for kind, label in _CODE_KINDS
                  if codes["read"][kind] != "ok"
                  and (kind == "stored" or codes["read"][kind] != "not_supported")]
        found = len({dtc["code"] for kind, _label in _CODE_KINDS for dtc in codes[kind] or []})
        text, style = f"{found} engine code(s).", "bold red" if found else "green"
        if failed:
            text = f"The {' and '.join(failed)} codes could not be read completely. " + (
                text if found else "This is not a clean result.")
            style = "bold red" if found else "bold yellow"
        self._post(self._line, text, style)

    def _store_codes(self, vin: str | None, codes: dict) -> None:
        store = self._writable_store()
        if store is not None:
            store.add_generic_codes(self._session, vin, codes)

    def _do_generic_dtc(self, typed: str | None, elm: SessionKeeper) -> None:
        """Stored/pending/permanent codes with plain OBD-II services."""
        self._post(self._section, "Engine trouble codes (OBD-II)")
        vin = self._tag_vin(elm, typed)
        codes = obd_generic.read_codes(self._obd(elm))
        self._store_codes(vin, codes)
        self._show_codes(codes)

    def _do_live(self, elm: SessionKeeper) -> None:
        """Dump the current value of every PID the vehicle says it supports."""
        self._post(self._section, "Live values — all supported PIDs")
        conn = self._obd(elm)
        obd_generic.require_link(conn)
        commands, _rejected = obd_generic.select_live(["ELM_VOLTAGE"])
        commands += [command for command in obd_generic.supported_pids(conn)
                     if not command.name.startswith(_NOT_VALUES)]
        self._post(self._line, f"{len(commands)} value(s); reading…", "dim")
        rows: list[tuple[str, ...]] = []
        for command in commands:
            if self._cancel.is_set():
                break
            row = obd_generic.read_live(conn, [command])[0]
            cells = _live_cells(row)
            rows.append((row["name"], row["command"], cells["value"], cells["unit"]))
        self._post(self._write_table, "Live PID dump", ["Name", "Request", "Value", "Unit"], rows)
        self._stopped()

    def _do_scan(self, typed: str | None, elm: SessionKeeper) -> None:
        """One-shot VIN + engine codes + supported-PID count (the CLI's scan)."""
        self._post(self._section, "Scan")
        conn = self._obd(elm)
        obd_generic.require_link(conn)
        vin, _source = self._read_any_vin(elm, conn)
        self._learn_vin(vin)
        conn = self._obd(elm)  # the VIN search may have aimed the adapter elsewhere
        codes = obd_generic.read_codes(conn)
        self._store_codes(self._tag_vin(elm, typed), codes)
        self._post(self._write_table, "Scan summary", ["Item", "Value"], [
            ("VIN", vin or "not read"),
            ("Supported OBD-II PIDs", str(len(obd_generic.supported_pids(conn)))),
        ])
        self._show_codes(codes)
        self._stopped()

    def _do_readiness(self, elm: SessionKeeper) -> None:
        self._post(self._section, "Readiness monitors")
        data = obd_generic.read_readiness(self._obd(elm))
        if not data["available"]:
            self._post(self._line, "Readiness could not be read: "
                       f"{_READ_TEXT.get(data['status'], data['reason'])}.", "bold yellow")
            return
        headline = Text()
        headline.append(f"{data['ignition_type']} ignition  ", style="dim")
        headline.append(
            "check-engine light ON  " if data["mil"] else "check-engine light off  ",
            style="bold red" if data["mil"] else "bold green",
        )
        headline.append(f"{data['dtc_count']} stored code(s)  ")
        headline.append(
            "READY" if data["ready"] else "NOT READY",
            style="bold green" if data["ready"] else "bold yellow",
        )
        self._post(self._write, headline)
        self._post(self._write_table, "Monitors", ["Monitor", "State"], [
            (_monitor_label(monitor["name"]),
             "complete" if monitor["complete"] else "not finished yet")
            for monitor in data["monitors"]
        ])

    def _do_freeze(self, elm: SessionKeeper) -> None:
        self._post(self._section, "Freeze frame (mode 02)")
        data = obd_generic.read_freeze(self._obd(elm))
        if data["dtc"] is None and data["status"] == "ok":
            self._post(self._line, "No freeze frame is stored. One is only saved when an "
                                   "emissions fault sets.", "green")
            return
        if data["dtc"] is None:
            self._post(self._line, "The freeze frame could not be read: "
                       f"{_READ_TEXT.get(data['status'], data['reason'])}.", "bold yellow")
            return
        self._post(self._line, f"Freeze-frame DTC: {data['dtc']}", "bold red")
        if data["reason"]:
            self._post(self._line, data["reason"], "yellow")
        self._post(self._write_table, f"Freeze frame behind {data['dtc']} (frame 0)",
                   ["PID", "Parameter", "Value"],
                   [(row["pid"], row["name"], f"{_number(row['value'])} {row['unit']}")
                    for row in data["params"]])

    # -- modules (UDS) -----------------------------------------------------------
    def _do_modules(self, bus: str, start: int, end: int, identify: bool, typed: str | None,
                    elm: SessionKeeper) -> None:
        self._post(self._section, f"Module discovery — {_bus_label(bus)} {start:03X}-{end:03X}")
        vin = self._tag_vin(elm, typed)
        found = capture.discover(elm, bus=bus, start=start, end=end,
                                 timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel,
                                 progress=self._progress)
        store = self._writable_store()
        rows: list[tuple[str, ...]] = []
        if identify:
            capture.identify_modules(elm, found["modules"], timeout_ms=DEFAULT_TIMEOUT_MS,
                                     cancel=self._cancel)
        for module in found["modules"]:
            rid, extra = module["request_id"], ""
            if identify and not self._cancel.is_set():
                extra = " / ".join(filter(None, (module.get("vin"), module.get("part_number")))) \
                    or "not reported"
            if store is not None:
                store.add_module(self._session, vin, module["bus"], module)
            rows.append((module["bus"], rid, module["response_id"], _module_name(rid),
                         module["kind"], extra))
        self._post(self._write_table, f"Modules on {_bus_label(bus)}",
                   ["Bus", "Request", "Response", "Name", "Answer", "VIN / part"], rows)
        if self._stopped("not every address was tried"):
            return
        if not rows:
            self._post(self._line, "No module answered. Is the ignition on?", "bold yellow")
        else:
            self._post(self._line, f"{len(rows)} module(s) answered.", "green")

    def _do_dtcs(self, bus: str, module: str | None, start: int, end: int, typed: str | None,
                 elm: SessionKeeper) -> None:
        if module is not None:
            bus = _target_bus(bus, module)
        self._post(self._section, f"Module trouble codes (UDS 0x19) — {_bus_label(bus)}")
        vin = self._tag_vin(elm, typed)
        result = capture.scan_codes(elm, bus=bus, module=module, start=start, end=end,
                                    timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel,
                                    progress=self._progress)
        self._store_module_codes(vin, result["modules"])
        self._show_module_codes(result["modules"])
        self._code_summary(result["modules"], stopped=self._stopped("not every module was read"))

    def _store_module_codes(self, vin: str | None, records: Sequence[dict]) -> None:
        store = self._writable_store()
        if store is not None:
            for record in records:
                store.add_dtcs(self._session, vin, record["bus"], record["request_id"],
                               record["dtcs"], record["raw"], read_status=record["status"])

    def _show_module_codes(self, records: Sequence[dict]) -> None:
        """Codes that count, then past ones apart; never-tested records only as a number."""
        rows: list[tuple[str, ...]] = []
        past: list[tuple[str, ...]] = []
        untested = 0
        for record in records:
            where = (record["bus"], _module_label(record["request_id"]))
            if record["status"] != "ok":
                rows.append((*where, "—", _READ_TEXT.get(record["status"], record["status"]),
                             record["detail"] or ""))
                continue
            counted = [dtc for dtc in record["dtcs"] if is_counted(dtc)]
            if not counted:
                rows.append((*where, "none", "", ""))
            for index, dtc in enumerate(counted):
                rows.append((*(where if index == 0 else ("", "")), _dtc_name(dtc),
                             _STATE_TEXT.get(dtc["state"], dtc["state"]),
                             dtc.get("description") or ""))
            past += [(*where, _dtc_name(dtc), dtc.get("description") or "")
                     for dtc in record["dtcs"] if dtc["state"] == "history"]
            untested += sum(dtc["state"] == "not_tested" for dtc in record["dtcs"])
        self._post(self._write_table, "Module trouble codes",
                   ["Bus", "Module", "Code", "State", "Description"], rows)
        if past:
            self._post(self._write_table, "Past faults, not active now (not counted)",
                       ["Bus", "Module", "Code", "Description"], past)
        if untested:
            self._post(self._line, f"{untested} code(s) are listed by the modules but were never "
                                   "tested since the last clear; they are not faults.", "dim")

    def _code_summary(self, records: Sequence[dict], *, stopped: bool) -> None:
        read = [record for record in records if record["status"] == "ok"]
        total = sum(count_dtcs(record["dtcs"]) for record in read)
        unread = len(records) - len(read)
        if not records:
            if not stopped:
                self._post(self._line, "No module answered, so no codes were read. "
                                       "Is the ignition on?", "bold yellow")
            return
        text = f"{total} trouble code(s) in {len(read)} module(s) read." if read \
            else "No module could be read, so this says nothing about trouble codes."
        if read and unread:
            text += f" {unread} more could not be read."
        clean = read and not unread and not stopped
        self._post(self._line, text,
                   "bold red" if total else "green" if clean else "bold yellow")

    def _store_reading(self, vin: str | None, record: dict, bus: str, module: str,
                       category: str) -> None:
        store = self._writable_store()
        if store is not None:
            store.add_reading(self._session, vin, bus, module, record["did"], record.get("name"),
                              record.get("hex"), record.get("ascii"), record["status"],
                              record.get("raw"), category=category)

    def _do_module_info(self, bus: str, module: str | None, start: int, end: int,
                        typed: str | None, elm: SessionKeeper) -> None:
        if module is not None:
            bus = _target_bus(bus, module)
        self._post(self._section, f"Module identification (F186-F191) — {_bus_label(bus)}")
        vin = self._tag_vin(elm, typed)
        result = capture.scan_identification(elm, bus=bus, module=module, start=start, end=end,
                                             timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel,
                                             progress=self._progress)
        rows: list[tuple[str, ...]] = []
        previous = None
        for record in result["modules"]:
            key = (record["bus"], record["module"])
            where = ("", "") if key == previous else (key[0], _module_label(key[1]))
            previous = key
            rows.append((*where, record.get("name") or record["did"], did_value(record),
                         did_ascii(record)))
            self._store_reading(vin, record, *key, "module-info")
        self._post(self._write_table, "Module identification",
                   ["Bus", "Module", "Item", "Hex", "Text"], rows)
        if self._stopped():
            return
        if not any(record["status"] == "ok" for record in result["modules"]):
            self._post(self._line, "Nothing could be read. Is the ignition on?", "bold yellow")

    def _open_for_read(self, elm: SessionKeeper, bus: str, module: str) -> str | None:
        """Aim at a module for reading, without relocking one that is held unlocked."""
        if elm.in_session(bus, module):
            return address_module(elm, module)
        return capture.open_module(elm, module, wait=read_wait(DEFAULT_TIMEOUT_MS))

    def _do_read_did(self, bus: str, module: str, dids: list[int], typed: str | None,
                     elm: SessionKeeper) -> None:
        self._post(self._section, f"Read DID — {_module_label(module)} on {_bus_label(bus)}")
        vin = self._tag_vin(elm, typed)
        configure_bus(elm, bus, DEFAULT_TIMEOUT_MS)
        expected = self._open_for_read(elm, bus, module)
        rows: list[tuple[str, ...]] = []
        for did in dids:
            if self._cancel.is_set():
                break
            record = read_did(elm, did, read_wait(DEFAULT_TIMEOUT_MS), expect_header=expected)
            self._store_reading(vin, record, bus, module, "read-did")
            text = did_ascii(record)
            if record["status"] == "negative":
                text = nrc_text(negative_code(record["raw"])) or ""
            rows.append((record["did"], record.get("name") or "", did_value(record), text))
        self._post(self._write_table, f"DIDs from module {module}",
                   ["DID", "Name", "Hex", "Text"], rows)
        self._stopped()

    def _do_raw(self, command: str, kind: str, bus: str, module: str, elm: SessionKeeper) -> None:
        where = f" → {_module_label(module)} on {_bus_label(bus)}" if kind == "hex" else ""
        self._post(self._section, f"Raw command — {command}{where}")
        if kind == "hex":
            # Always aimed anew: an earlier read or a raw ATSH/ATCRA must not decide who
            # gets this. configure_bus also restores framing (ATCAF1), without which the
            # bytes would not be the service they look like.
            configure_bus(elm, bus, DEFAULT_TIMEOUT_MS)
            reset_flow_control(elm)
            address_module(elm, module)
        lines = elm.cmd(command, wait=read_wait(DEFAULT_TIMEOUT_MS))
        for line in lines or ["(no response)"]:
            self._post(self._line, line, "" if lines else "dim")
        _header, uds = parse_uds_frame(lines) if kind == "hex" else (None, None)
        refusal = nrc_text(negative_code(uds))
        if refusal:
            self._post(self._line, f"The module refused: {refusal}.", "yellow")
        if command.startswith("ATSH"):
            self._post(self._line, "Note: hex requests from here go to the Module field's module, "
                                   "not to this header.", "dim")

    # -- live data -------------------------------------------------------------
    def _pause(self, started: float, interval: float) -> None:
        """Wait out the polling interval, staying responsive to Stop."""
        while (not self._cancel.is_set() and not self._closed
               and time.monotonic() < started + interval):
            time.sleep(0.05)

    def _do_watch(self, commands: list, interval: float, elm: SessionKeeper) -> str:
        conn = self._obd(elm)
        if any(command.name != "ELM_VOLTAGE" for command in commands):
            obd_generic.require_link(conn)
        self._post(self._live_start, "Watch",
                   [("PID", "pid"), ("Value", "value"), ("Unit", "unit")],
                   {command.name: (command.name, "…", "") for command in commands})
        self._post(self._line, f"Reading {len(commands)} value(s) every {interval:g} s — "
                               "press s to stop.", "dim")
        try:
            while not self._cancel.is_set() and not self._closed:
                started = time.monotonic()
                values = {}
                for command in commands:
                    if self._cancel.is_set() or self._closed:
                        break
                    row = obd_generic.read_live(conn, [command])[0]
                    values[row["name"]] = _live_cells(row)
                self._post(self._live_sample, values)
                self._pause(started, interval)
        finally:
            self._post(self._live_finished, "Watch")
        return "ok"  # Stop is how a watch normally ends

    def _do_monitor(
        self,
        bus: str,
        module: str | None,
        start: int,
        end: int,
        dids: list[int],
        interval: float,
        typed: str | None,
        elm: SessionKeeper,
    ) -> str | None:
        """Poll UDS DIDs on one or many modules, storing every sample."""
        self._post(self._section, f"Monitor UDS DIDs — {_bus_label(bus)}")
        store = self._writable_store()
        if store is None:
            self._post(self._line, "Local logging is off/unavailable: samples will not be stored.",
                       "yellow")
        vin = self._tag_vin(elm, typed)
        if module is not None:
            targets = [(bus, module)]
        else:
            found = capture.discover(elm, bus=bus, start=start, end=end,
                                     timeout_ms=DEFAULT_TIMEOUT_MS, cancel=self._cancel,
                                     progress=self._progress)
            targets = [(row["bus"], row["request_id"]) for row in found["modules"]]
        if self._stopped("monitoring did not start"):
            return None
        if not targets:
            self._post(self._line, "No modules responded. Is the ignition on?", "bold yellow")
            return None
        self._post(
            self._live_start, "Monitor",
            [("Bus", "bus"), ("Module", "module"), ("DID", "did"), ("Value", "value"),
             ("Text", "text")],
            {f"{on}:{rid}:{did:04X}": (on, rid, "%04X" % did, "…", "")
             for on, rid in targets for did in dids},
        )
        self._post(self._line, f"Reading {len(dids)} DID(s) from {len(targets)} module(s) every "
                               f"{interval:g} s — press s to stop.", "dim")
        try:
            selected = None
            while not self._cancel.is_set() and not self._closed:
                started = time.monotonic()
                values: dict[str, dict[str, str]] = {}
                samples: list[dict] = []
                for on, rid in targets:
                    if self._cancel.is_set() or self._closed:
                        break
                    if on != selected:
                        configure_bus(elm, on, DEFAULT_TIMEOUT_MS)
                        selected = on
                    expected = self._open_for_read(elm, on, rid)
                    for did in dids:
                        if self._cancel.is_set() or self._closed:
                            break
                        record = read_did(elm, did, read_wait(DEFAULT_TIMEOUT_MS),
                                          expect_header=expected)
                        values[f"{on}:{rid}:{did:04X}"] = {"value": did_value(record),
                                                           "text": did_ascii(record)}
                        data = record.get("hex") or ""
                        samples.append({
                            "bus": on, "module": rid, "did": record["did"],
                            "name": record.get("name"), "status": record["status"],
                            "value_num": int(data, 16) if 0 < len(data) <= 4 else None,
                            "value_text": record.get("ascii") or data or None,
                            "raw": record.get("raw"),
                        })
                if store is not None:
                    store.add_samples(self._session, vin, samples)
                self._post(self._live_sample, values)
                self._pause(started, interval)
        finally:
            self._post(self._live_finished, "Monitor")
            if store is not None:
                self._post(self._line, f"Samples stored in {store.db_file}.", "dim")
        return "ok"

    # -- operation bodies: capture and offline views -----------------------
    def _do_capture(self, bus: str, start: int, end: int, typed: str | None,
                    elm: SessionKeeper) -> str | None:
        """Full snapshot: module discovery + DTCs + ID block, stored locally."""
        self._post(self._section, f"Capture — {_bus_label(bus)}")
        store = self._writable_store()
        if store is None:
            self._post(self._line, "Local logging is off/unavailable: nothing will be stored.",
                       "yellow")
        snapshot = capture.capture_snapshot(
            elm, bus=bus, start=start, end=end, timeout_ms=DEFAULT_TIMEOUT_MS, vin=typed,
            assumed_vin=self._car_vin, store=store, session_id=self._session,
            cancel=self._cancel, progress=self._progress)
        mismatch = snapshot["vin_mismatch"]
        if snapshot["aborted"] and not snapshot["cancelled"] and mismatch is None:
            elm.cmd("ATI")  # raises if the adapter is gone, which reconnecting fixes
        reported = mismatch["reported"] if mismatch else next(
            (module["vin"] for module in snapshot["modules"] if module["vin"]), None)
        if reported and mismatch is None:
            self._learn_vin(reported)
            if typed is None:
                self._post(self._adopt_discovered_vin, reported)
        self._post(self._write_table, "Modules", ["Bus", "Module", "Codes", "VIN / part"],
                   self._capture_rows(snapshot))
        with_codes = [record for record in snapshot["dtcs"] if record["dtcs"]]
        if with_codes:
            self._show_module_codes(with_codes)
        state = "stopped by you; partial" if snapshot["cancelled"] \
            else f"incomplete: {snapshot['aborted']}" if snapshot["aborted"] else "complete"
        self._post(self._write_table, "Capture summary", ["Item", "Value"], [
            ("VIN", snapshot["vin"] or "not known"),
            ("Modules", str(len(snapshot["modules"]))),
            ("Capture", state),
            ("Stored in", str(store.db_file) if store is not None else "not stored"),
        ])
        self._code_summary(snapshot["dtcs"], stopped=bool(snapshot["aborted"]))
        if mismatch is not None:
            self._post(self._ask_vin, mismatch)
        return "error" if snapshot["aborted"] and not snapshot["cancelled"] else None

    @staticmethod
    def _capture_rows(snapshot: dict) -> list[tuple[str, ...]]:
        codes = {(row["bus"], row["request_id"]): row for row in snapshot["dtcs"]}
        rows = []
        for module in snapshot["modules"]:
            record = codes.get((module["bus"], module["request_id"]))
            status = record["status"] if record else "not_read"
            rows.append((
                module["bus"], _module_label(module["request_id"]),
                str(count_dtcs(record["dtcs"])) if status == "ok"
                else _READ_TEXT.get(status, status),
                " / ".join(filter(None, (module["vin"], module["part_number"]))) or "—",
            ))
        return rows

    def _ask_vin(self, mismatch: dict) -> None:
        """The typed VIN is not this car's: let the user decide (UI thread)."""
        reported = mismatch["reported"]

        def answered(confirmed: bool | None) -> None:
            if confirmed:
                self._adopt_discovered_vin(reported)
                self.action_capture()
            else:
                self._line("Capture stopped. Clear or correct the VIN field and run it again.",
                           "yellow")

        self._open_dialog(
            ConfirmDialog(
                f"This car reports VIN {reported}, but you entered {mismatch['entered']}.",
                "The capture stopped so that two cars are not mixed up. Run it again and store "
                "it under the car's own VIN? This only reads.",
                confirm_label="Use the car's VIN"),
            answered, wait=True)

    def _adopt_discovered_vin(self, vin: str) -> None:
        """Put a VIN the car reported into the Vehicle field (UI thread)."""
        self._auto_vin = vin
        self._main.query_one("#vin", Input).value = vin

    def _do_module_map(self, ecu_db: str | None) -> None:
        """Bundled module addresses plus an optional external ECU database map."""
        self._post(self._section, "Module map")
        rows = [(row["bus"], row["name"], row["request"].removeprefix("0x"),
                 row["response"].removeprefix("0x"), row.get("powertrain") or "", "bundled")
                for row in known_modules()]
        db = EcuDatabase(path=ecu_db)
        try:
            if db.available:
                for row in db.pn_modules():
                    rows.append(
                        (
                            row.get("bus") or "",
                            row.get("name") or row.get("ecu") or "",
                            ("%03X" % row["request"]) if row.get("request") is not None else "",
                            ("%03X" % row["response"]) if row.get("response") is not None else "",
                            "",
                            "ecu-db",
                        )
                    )
                self._post(self._line, f"External ECU database: {db.path}", "dim")
            else:
                self._post(
                    self._line,
                    "No external ECU database; showing the bundled list only "
                    "(set PACIFICA_OBD_ECU_DB or give a path).",
                    "dim",
                )
        finally:
            db.close()
        self._post(
            self._write_table,
            "Known modules",
            ["Bus", "Module", "Request", "Response", "Powertrain", "Source"],
            rows,
        )

    def _do_vehicles(self) -> None:
        """Vehicles with stored records (read-only, no adapter)."""
        self._post(self._section, "Stored vehicles")
        store = self._open_readonly_store()
        if store is None:
            self._post(self._line, "No local database found.", "yellow")
            return
        try:
            vehicles = store.vehicles()
            self._post(self._line, f"Database: {store.db_file}", "dim")
        finally:
            store.close()
        rows = [
            (
                vehicle.get("vin") or "",
                vehicle.get("make") or "",
                vehicle.get("model") or "",
                str(vehicle.get("year") or ""),
                vehicle.get("powertrain") or "",
                vehicle.get("last_seen") or "",
            )
            for vehicle in vehicles
        ]
        self._post(
            self._write_table,
            "Vehicles",
            ["VIN", "Make", "Model", "Year", "Powertrain", "Last seen"],
            rows,
        )

    def _do_history(self) -> None:
        """Stored vehicles and recent sessions (read-only, no adapter)."""
        self._post(self._section, "History")
        store = self._open_readonly_store()
        if store is None:
            self._post(self._line, "No local database found.", "yellow")
            return
        try:
            vehicles = store.vehicles()
            sessions = store.sessions(limit=25)
            self._post(self._line, f"Database: {store.db_file}", "dim")
        finally:
            store.close()
        self._post(
            self._write_table,
            "Vehicles",
            ["VIN", "Make", "Model", "Year", "Last seen"],
            [
                (
                    vehicle.get("vin") or "",
                    vehicle.get("make") or "",
                    vehicle.get("model") or "",
                    str(vehicle.get("year") or ""),
                    vehicle.get("last_seen") or "",
                )
                for vehicle in vehicles
            ],
        )
        self._post(
            self._write_table,
            "Recent sessions (25)",
            ["#", "Started", "Command", "Status", "Codes read", "Samples", "VIN"],
            [
                (
                    str(session.get("id") or ""),
                    session.get("started_at") or "",
                    session.get("command") or "",
                    session.get("status") or "unfinished",
                    "yes" if session["read_codes"] else "",
                    str(session["sample_count"] or ""),
                    session.get("vin") or "",
                )
                for session in sessions
            ],
        )

    def _do_show(self, vin: str) -> None:
        """Everything stored for one VIN (read-only, no adapter)."""
        self._post(self._section, f"Stored data for {vin}")
        store = self._open_readonly_store()
        if store is None:
            self._post(self._line, "No local database found.", "yellow")
            return
        try:
            summary = store.vehicle_summary(vin)
        finally:
            store.close()
        if not any(summary.get(key) for key in ("modules", "dtcs", "readings", "samples")):
            self._post(self._line, f"Nothing stored for {vin}.", "yellow")
            return
        for row in summary["dtcs"]:  # rows of older versions have no state
            row["state"] = row.get("state") or dtc_state(row.get("status"))
        shown = [row for row in summary["dtcs"] if row["state"] != "not_tested"]
        self._post(
            self._write,
            Text(
                f"{len(summary['modules'])} module rows · {len(shown)} DTC rows · "
                f"{len(summary['readings'])} readings · {len(summary['samples'])} samples",
                style="bold",
            ),
        )
        self._post(
            self._write_table,
            "Stored DTCs",
            ["When", "Bus", "Module", "Code", "State"],
            [
                (
                    row.get("ts") or "",
                    row.get("bus") or "",
                    row.get("module") or "",
                    _dtc_name(row),
                    _STATE_TEXT.get(row["state"], row["state"]),
                )
                for row in shown
            ],
        )
        self._post(
            self._write_table,
            "Stored modules",
            ["When", "Bus", "Request", "Response", "Kind", "VIN", "Part"],
            [
                (
                    row.get("ts") or "",
                    row.get("bus") or "",
                    row.get("request_id") or "",
                    row.get("response_id") or "",
                    row.get("kind") or "",
                    row.get("vin_read") or "",
                    row.get("part_number") or "",
                )
                for row in summary["modules"]
            ],
        )
        self._post(
            self._write_table,
            "Stored readings",
            ["When", "Module", "DID", "Name", "ASCII", "Hex"],
            [
                (
                    row.get("ts") or "",
                    row.get("module") or "",
                    row.get("did") or "",
                    row.get("name") or "",
                    row.get("value_ascii") or "",
                    row.get("value_hex") or "",
                )
                for row in summary["readings"]
            ],
        )
        samples = summary["samples"][:50]
        self._post(
            self._write_table,
            f"Stored samples (latest {len(samples)} of {len(summary['samples'])})",
            ["When", "Module", "DID", "Value", "Status"],
            [
                (
                    row.get("ts") or "",
                    row.get("module") or "",
                    row.get("did") or "",
                    row.get("value_text")
                    or ("" if row.get("value_num") is None else str(row.get("value_num"))),
                    row.get("status") or "",
                )
                for row in samples
            ],
        )

    def _do_seedkey(self, pairs_text: str, algorithm_path: str, width: int) -> None:
        """Recover the per-ECU secret consistent with the observed pairs."""
        self._post(self._section, "Seed→key recovery")
        self._post(
            self._line,
            f"Searching {width}-byte secrets consistent with the pairs "
            f"(up to {1 << (8 * width):,} candidates, {BRUTE_BUDGET_SECONDS:g}s budget). "
            "Stop cancels it.",
            "dim",
        )
        try:
            result = _run_brute_subprocess(
                algorithm_path, pairs_text, width, self._cancel, BRUTE_BUDGET_SECONDS
            )
        except _SearchAborted:
            self._post(
                self._line,
                "Search stopped (Stop pressed or the budget ran out). Narrow the width, "
                "use a faster algorithm, or run it in the CLI.",
                "yellow",
            )
            return
        if "error" in result:
            self._post(self._log_err, f"Recovery failed: {result['error']}")
            return
        matches = result.get("matches") or []
        if not matches:
            self._post(self._line, "No secret consistent with those pairs.", "yellow")
            return
        if len(matches) > 1:
            self._post(
                self._line,
                "Ambiguous: several secrets fit; supply more observations (distinct seeds).",
                "yellow",
            )
            return
        secret = "%0*X" % (width * 2, int(matches[0]))
        self._post(
            self._write, Text(f"Recovered {width}-byte secret: {secret}", style="bold green")
        )
        self._post(
            self._line,
            "That is a candidate, not a proof: matching pairs do not confirm the algorithm family.",
            "dim",
        )

    # -- live table UI callbacks (UI thread) -------------------------------
    def _live_start(
        self, label: str, columns: list[tuple[str, str]], rows: dict[str, tuple[str, ...]]
    ) -> None:
        self._live = True
        self._live_label = label
        self._samples = 0
        table = self._table
        if table is not None:
            table.clear(columns=True)
            table.add_columns(*columns)
            for key, cells in rows.items():
                table.add_row(*cells, key=key)
        self._live_button_label(label, active=True)
        self._refresh_status()

    def _live_sample(self, values: dict[str, dict[str, str]]) -> None:
        table = self._table
        if table is not None:
            for key, cells in values.items():
                try:
                    for column, value in cells.items():
                        # Columns were sized for the placeholder: a cut number looks real.
                        table.update_cell(key, column, value, update_width=True)
                except Exception:  # noqa: BLE001 - the row set was rebuilt under us
                    pass
        self._samples += 1
        self._refresh_status()

    def _live_finished(self, label: str) -> None:
        self._live = False
        self._live_button_label(label, active=False)
        self._refresh_status()
        self._line(f"{label} stopped after {self._samples} sample(s).", "dim")

    def _live_button_label(self, label: str, *, active: bool) -> None:
        """Keep the Watch/Monitor button honest about which one is running."""
        try:
            watch = self._main.query_one("#btn-watch", Button)
            monitor = self._main.query_one("#btn-monitor", Button)
        except Exception:  # noqa: BLE001 - DOM gone during teardown
            return
        if active:  # everything is disabled while busy, except what stops it
            (watch if label == "Watch" else monitor).disabled = False
        watch.label = "Stop live watch" if (active and label == "Watch") else "Watch live PIDs"
        monitor.label = "Stop monitor" if (active and label == "Monitor") else "Monitor UDS DIDs…"

    # -- lifecycle ---------------------------------------------------------
    def _begin_shutdown(self) -> None:
        """Tell every worker to stop. Non-blocking, safe on the event loop.

        Sets the flags that make ``_exclusive`` refuse new work and that make
        ``_post`` a no-op, so a worker blocked in ``call_from_thread`` is never
        left waiting on a UI that has already gone away.
        """
        self._closed = True
        self._cancel.set()

    def shutdown(self) -> None:
        """Restore the protocol snapshot and close the port.

        Called from ``run()``'s ``finally`` (after the event loop has stopped)
        and idempotent. The snapshot is only restored while this thread owns the
        adapter; if a worker refuses to give up the lock we close the port
        instead of issuing commands on a bus we do not own.
        """
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._begin_shutdown()
        owned = self._lock.acquire(timeout=3.0)
        if self._own_store and self._store is not None:
            self._store.close()
        elm, previous = self._elm, self._prev
        self._elm, self._port, self._prev, self._version = None, None, None, ""
        if elm is None:
            if owned:
                self._lock.release()
            return
        try:
            if owned:
                _release_handle(elm, previous)
            else:  # pragma: no cover - a wedged worker; closing unblocks its read
                elm.close()
        finally:
            if owned:
                self._lock.release()


def run(port: str | None = None, store: Store | None = None, no_log: bool = False,
        db: Path | str | None = None) -> None:
    """Launch the interactive TUI.

    ``port`` is used by Connect instead of auto-detection. ``store`` is an open, writable
    store to record into (the caller closes it); without one, ``db`` names the database
    file. ``no_log`` stores nothing, whatever else is given.
    """
    app = PacificaTui(port=port, store=store, no_log=no_log, db=db)
    try:
        app.run()
    finally:
        # Runs on normal exit, Ctrl-C and unhandled exceptions alike.
        app.shutdown()


if __name__ == "__main__":
    run()
