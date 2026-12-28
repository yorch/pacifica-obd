"""TUI behaviour, driven through real key presses against the shared fake adapter.

Run: uv run python tests/test_tui_flows.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
for _name in ("PACIFICA_OBD_DB", "PACIFICA_OBD_LOG", "PACIFICA_OBD_NO_LOG"):
    os.environ.pop(_name, None)

from fake_elm import FAKE_VIN, FakeCar, FakeClock, FakeElm, FakeModule, serve_pty  # noqa: E402
from textual.widgets import Button, DataTable, Input, Label, Switch  # noqa: E402

from pacifica_obd import tui  # noqa: E402
from pacifica_obd.diag_session import SessionKeeper  # noqa: E402
from pacifica_obd.elm import Elm327Error  # noqa: E402
from pacifica_obd.store import Store  # noqa: E402

OTHER_VIN = "1C4TESTPAC1F1CB22"
PROVIDER = Path(os.environ["PACIFICA_OBD_HOME"]) / "provider.py"
PROVIDER.write_text("def key_for(seed, **ctx):\n    return 0xABCD\n")


def new_store() -> Store:
    folder = Path(tempfile.mkdtemp())
    return Store(folder / "t.db", folder / "t.jsonl")


class Driver:
    """The app under test plus the few helpers every check needs."""

    def __init__(self, app, pilot):
        self.app, self.pilot = app, pilot

    async def attach(self, elm, port="/dev/fake"):
        self.app._adopt_adapter(SessionKeeper(elm), port, None, "fake")
        self.app.set_focus(None)

    async def until(self, condition, seconds=20.0, what="condition"):
        end = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < end, f"timed out: {what}\n{self.log[-1500:]}"
            await self.pilot.pause(0.02)

    async def idle(self):
        await self.pilot.pause(0.05)
        await self.until(lambda: self.app._busy is None and not self.app._lock.locked(),
                         what="idle")
        await self.pilot.pause(0.05)

    async def run(self, *keys):
        self.app.set_focus(None)
        await self.pilot.press(*keys)
        await self.idle()

    def set(self, name, value):
        self.app._main.query_one("#" + name).value = value

    async def fill(self, **values):
        for name, value in values.items():
            widget = self.app.screen.query_one("#field-" + name)
            widget.value = value
        await self.pilot.pause()

    async def submit(self):
        self.app.screen.query_one("#dialog-submit", Button).press()
        await self.pilot.pause(0.05)

    async def confirm_open(self):
        await self.until(lambda: self.dialog == "ConfirmDialog" and self.app.focused is not None,
                         what="confirmation dialog")
        await self.pilot.pause(0.05)

    async def type_and_send(self, text):
        # Opening the dialog focuses Cancel; moving on before that lands would lose the focus.
        await self.confirm_open()
        field = self.app.screen.query_one("#dialog-expect", Input)
        field.focus()
        await self.until(lambda: self.app.focused is field, what="focus in the confirm field")
        await self.pilot.press(*text, "enter")
        await self.idle()

    @property
    def dialog(self) -> str:
        return type(self.app.screen).__name__

    @property
    def log(self) -> str:
        return "\n".join(strip.text.rstrip() for strip in self.app._log_view.lines)

    @property
    def flat(self) -> str:
        return " ".join(self.log.split())

    def clear(self):
        self.app._log_view.clear()

    @property
    def status(self) -> str:
        return str(self.app._status_view.render())


def drive(check, *, size=(140, 45), **kwargs):
    async def main():
        app = tui.PacificaTui(**kwargs)
        try:
            async with app.run_test(size=size) as pilot:
                await check(Driver(app, pilot))
        finally:
            app.shutdown()

    asyncio.run(main())


def adapter(*modules, car=None, **kwargs) -> FakeElm:
    return FakeElm(modules, car, clock=time.monotonic, **kwargs)


# -- raw console and dangerous dialogs -------------------------------------------------
def test_raw_uses_the_shared_guard():  # TUI-1, TUI-3, ARCH-4
    async def check(d):
        elm = adapter(FakeModule("7E0"))
        await d.attach(elm)
        for command in ("04", "14FFFFFF", "1002", "1082", "ATZ", "STSBR 9600", "ATCAF0", "ATSP6",
                        "3103FF00", "ATCEA"):
            await d.run("x")
            d.app.screen.query_one("#dialog-input", Input).value = command
            await d.pilot.press("enter", "enter")
            await d.idle()
            assert d.dialog == "Screen", (command, d.dialog)
            assert "Not sent" in d.log, command
            d.clear()
        assert elm.sent == [], elm.sent

        # Not on the read list: asks, starts on Cancel, and wants the exact bytes.
        await d.run("x")
        d.app.screen.query_one("#dialog-input", Input).value = "87 01 01"
        await d.pilot.press("enter")
        await d.pilot.pause()
        assert d.dialog == "ConfirmDialog" and d.app.focused.id == "dialog-no"
        assert "7E0" in str(d.app.screen.query_one("#dialog-question", Label).render())
        await d.pilot.press("y", "enter")
        await d.idle()
        assert d.dialog == "Screen" and elm.sent == []

        await d.run("x")
        d.app.screen.query_one("#dialog-input", Input).value = "87 01 01"
        await d.pilot.press("enter")
        await d.pilot.pause()
        await d.type_and_send("8701")
        assert d.dialog == "ConfirmDialog" and elm.sent == []
        await d.pilot.press(*"01", "enter")
        await d.idle()
        assert elm.bus_log == [("7E0", "870101")], elm.bus_log

    drive(check, no_log=True)


def test_raw_goes_to_the_selected_bus_and_module():  # TUI-12
    async def check(d):
        elm = adapter(FakeModule("7E0"), FakeModule("744"),
                      FakeModule("7BF", bus="can-ihs"))
        await d.attach(elm)
        elm.cmd("STP 53"), elm.cmd("ATSH 7BF"), elm.cmd("ATCRA 53F")  # left by a scan
        for module, expected in (("", "7E0"), ("744", "744")):
            elm.bus_log.clear()
            d.set("module", module)
            await d.run("x")
            assert expected in str(d.app.screen.query(".hint").first().render())
            d.app.screen.query_one("#dialog-input", Input).value = "22F190"
            await d.pilot.press("enter")
            await d.idle()
            assert elm.bus_log == [(expected, "22F190")], elm.bus_log
        assert "62 F1 90" in d.log

    drive(check, no_log=True)


def _open_write(d):
    async def go(data="01"):
        await d.run("W")
        await d.fill(module="744", did="0123", data=data)
        await d.submit()
        await d.confirm_open()
    return go


def test_write_needs_the_module_typed_and_reports_refusal():  # TUI-1, TUI-14
    store = new_store()

    async def check(d):
        module = FakeModule("744", dids={0x0123: "55"})
        elm = adapter(module)
        await d.attach(elm)
        write = _open_write(d)
        await write()
        await d.pilot.press("enter")  # the key that submitted the form, pressed twice
        await d.idle()
        assert d.dialog == "Screen" and module.received == ["1003", "220123"], module.received
        await write()
        await d.type_and_send("745")
        assert "The value is 55 now" in " ".join(
            str(hint.render()) for hint in d.app.screen.query(".hint"))
        assert "2E012301" not in module.received, "wrong module accepted"
        assert d.dialog == "ConfirmDialog", "a wrong module must leave the dialog open"
        await d.pilot.press("backspace", "4", "enter")
        await d.idle()
        # Read for each review, and once more right before the write.
        assert module.received == ["1003", "220123", "220123", "220123", "2E012301"], \
            module.received
        assert "security access denied" in d.flat and "The module is locked" in d.flat

    drive(check, store=store)
    session = store.sessions()[0]
    assert (session["command"], session["status"]) == ("write-did", "ok"), session
    preview = store.query("SELECT detail FROM events WHERE kind = 'write-preview'")[0]["detail"]
    assert '"current": "55"' in preview, preview
    event = store.query("SELECT detail FROM events WHERE kind = 'write-did'")[0]["detail"]
    assert "2E" not in event or '"nrc": "33"' in event


def test_unlock_then_write_uses_one_seed_and_one_session():  # TUI-7, D1
    store = new_store()

    async def check(d):
        module = FakeModule("744", s3=2.4)  # keep-alive has to be sent in time
        module.dids[0x0123] = "00"
        elm = adapter(module)
        await d.attach(elm)
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(module="744", provider=str(PROVIDER))
        await d.submit()
        await d.confirm_open()
        assert d.app.focused.id == "dialog-no"
        assert "2702ABCD" in str(d.app.screen.query_one("#dialog-question", Label).render())
        await d.pilot.pause(3.0)  # reading the dialog for longer than S3
        await d.type_and_send("744")
        assert "unlocked" in d.status, d.status
        await d.pilot.pause(2.6)
        await _open_write(d)("77")
        await d.type_and_send("744")
        assert module.written == {0x0123: "77"}, module.received
        # Reading it back must not lock the module again.
        d.set("module", "744"), d.set("dids", "0123")
        await d.run("r")
        assert module.unlocked
        sent = [r for r in module.received if r != "3E80"]
        assert sent.count("2701") == 1 and sent.count("1003") == 1, sent
        assert "3E80" in module.received

    drive(check, store=store)
    log = str(store.query("SELECT detail FROM events")) + store.log_file.read_text()
    assert "1234" not in log and "ABCD" not in log, "a seed or key was logged"


def test_cancelled_key_is_never_sent():
    async def check(d):
        module = FakeModule("744")
        await d.attach(adapter(module))
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(module="744", provider=str(PROVIDER))
        await d.submit()
        await d.confirm_open()
        await d.pilot.press("enter")  # Cancel
        await d.until(lambda: not d.app._keepalive_running, what="keep-alive end")
        assert not [r for r in module.received if r.startswith("2702")]
        assert d.app._hold is None

    drive(check, no_log=True)


def test_expired_key_dialog_cannot_send():
    async def check(d):
        module = FakeModule("744")
        await d.attach(adapter(module))
        d.app._elm.hold_limit_s = 0.6
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(module="744", provider=str(PROVIDER))
        await d.submit()
        await d.confirm_open()
        await d.until(lambda: not d.app._keepalive_running, what="expiry")
        await d.pilot.pause()
        assert "expired" in str(d.app.screen.query_one("#dialog-error", Label).render())
        await d.type_and_send("744")
        assert d.dialog == "ConfirmDialog"  # stays: closing would leak keys to the app
        assert not [r for r in module.received if r.startswith("2702")]

    drive(check, no_log=True)


def test_key_review_waits_for_the_form_being_typed_in():  # TUI-2
    async def check(d):
        module = FakeModule("744")
        elm = adapter(module)
        await d.attach(elm)
        real, form_open = elm.reply, threading.Event()
        # The seed arrives only once the next form is open, however slow this machine is.
        elm.reply = lambda command: (form_open.wait(10) if command == "2701" else None,
                                     real(command))[1]
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(module="744", provider=str(PROVIDER))
        await d.submit()
        await d.pilot.press("W")
        assert d.dialog == "FormDialog"
        form_open.set()
        await d.until(lambda: d.app._waiting, what="queued key review")
        await d.pilot.pause(0.4)
        assert d.dialog == "FormDialog", "the key dialog opened over the form"
        await d.pilot.press("escape")
        await d.confirm_open()
        assert d.app.focused.id == "dialog-no"
        assert not [r for r in module.received if r.startswith("2702")]

    drive(check, no_log=True)


def test_dialog_text_wraps_and_buttons_fit():  # TUI-8
    async def check(d):
        await d.attach(adapter(FakeModule("744")))
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(module="744", provider=str(PROVIDER))
        await d.submit()
        await d.confirm_open()
        dialog = d.app.screen.query_one("#dialog")
        for label in d.app.screen.query("#dialog Label"):
            assert label.region.width <= dialog.content_region.width, label
        hint = d.app.screen.query("#dialog .hint").first()
        assert hint.region.height > 1
        button = d.app.screen.query_one("#dialog-yes")
        assert dialog.region.contains_region(button.region), (dialog.region, button.region)

    drive(check, size=(80, 24), no_log=True)


# -- reads that fail are not zero ------------------------------------------------------
def test_silence_is_never_zero_codes():  # TUI-6
    async def check(d):
        await d.attach(adapter())
        for key in "ag":
            d.clear()
            await d.run(key)
            assert "not answering" in d.flat and "0 " not in d.flat, d.log
        await d.attach(adapter(FakeModule("7E0")))  # refuses modes 03/07/0A
        for key in "ag":
            d.clear()
            await d.run(key)
            assert "not a clean result" in d.flat and "0 engine" not in d.flat, d.log
        await d.attach(adapter(FakeModule("7E0", replies={"1902FF": None})))
        d.set("range", "7E0-7E1")
        d.clear()
        await d.run("d")
        assert "no answer" in d.flat and "No module could be read" in d.flat, d.log
        d.set("range", "750-751")
        d.clear()
        await d.run("d")
        assert "No module answered" in d.flat and "0 trouble" not in d.flat, d.log

    drive(check, no_log=True)


def test_one_unread_list_is_named():
    async def check(d):
        await d.attach(adapter(car=FakeCar(stored=None)))
        await d.run("g")
        assert "stored codes could not be read" in d.flat, d.log
        assert "not a clean result" in d.flat, d.log

    drive(check, no_log=True)


def test_codes_are_separated_by_state_and_stored():  # D5, TUI-14
    store = new_store()

    async def check(d):
        await d.attach(adapter(
            FakeModule("744", dtcs=[("B0001", 0, 0x09), ("B0002", 0, 0x20), ("B0003", 0, 0x50)]),
            car=FakeCar(stored=["P0171"], pending=["P0300"])))
        d.set("range", "744-744")
        await d.run("d")
        assert "1 trouble code(s) in 1 module(s)" in d.flat, d.log
        assert "Past faults" in d.log and "B0002" in d.log and "B0003" not in d.log
        d.clear()
        await d.run("g")
        assert "2 engine code(s)" in d.flat and "P0171" in d.log, d.log
        d.clear()
        await d.run("H")
        assert "dtc-all" in d.log and FAKE_VIN in d.log, d.log

    drive(check, store=store)
    generic, modules = store.sessions()[:2]
    assert (generic["command"], modules["command"]) == ("dtc", "dtc-all")
    assert generic["read_codes"] and modules["read_codes"]
    assert generic["vin"] == modules["vin"] == FAKE_VIN
    assert {r["code"] for r in store.session_rows(modules["id"], "dtcs")} == \
        {"B0001", "B0002", "B0003"}


def test_codes_are_not_cut_on_a_narrow_terminal():
    async def check(d):
        await d.attach(adapter(FakeModule("744", dtcs=[("B0001", 0, 0x09)])))
        d.set("range", "744-744")
        await d.run("d")
        assert "B0001-00" in d.log, d.log

    drive(check, size=(80, 24), no_log=True)


def test_every_read_action_works():
    store = new_store()

    async def check(d):
        await d.attach(adapter(
            FakeModule("744", dids={0xF187: b"PART123".hex()}),
            car=FakeCar(stored=["P0171"], mil=True)))
        d.set("range", "740-748"), d.set("module", "744"), d.set("dids", "F190,F1FF")
        d.app._main.query_one("#identify", Switch).value = True
        for key, texts in {
            "i": ("12.4", "answering", FAKE_VIN), "v": (FAKE_VIN, "mode 09 02"),
            "l": ("RPM", "1726", "rpm", "ELM_VOLTAGE"), "a": ("P0171", "Supported"),
            "m": ("744", "PART123", "1 module(s)"), "n": ("PART123",),
            "r": (FAKE_VIN, "request out of range"), "t": ("NOT READY", "Misfire", "light ON"),
            "f": ("Freeze-frame DTC: P0171", "Engine RPM", "1726"),
        }.items():
            d.clear()
            await d.run(key)
            for text in texts:
                assert text in d.log, (key, text, d.log)

    drive(check, store=store, size=(170, 50))
    names = [s["command"] for s in store.sessions()]
    assert names == ["freeze", "readiness", "read-did", "module-info", "modules", "scan", "live",
                     "vin", "info"], names
    assert all(s["status"] == "ok" for s in store.sessions())
    assert store.query("SELECT COUNT(*) n FROM readings")[0]["n"] > 5


def test_shared_probe_list_finds_a_module_that_only_answers_f100():  # TUI-13, ARCH-7
    async def check(d):
        await d.attach(adapter(FakeModule(
            "744", replies={"1003": None, "22F190": None, "22F100": "62F10001"})))
        d.set("range", "744-744")
        await d.run("m")
        assert "1 module(s) answered" in d.flat, d.log

    drive(check, no_log=True)


def test_stop_marks_a_scan_as_partial():  # TUI-11
    store = new_store()

    async def check(d):
        elm = adapter(FakeModule("7E0"))
        real = elm.reply
        elm.reply = lambda command: (time.sleep(0.002), real(command))[1]
        await d.attach(elm)
        for key in "dmn":
            d.clear()
            await d.pilot.press(key)
            await d.until(lambda: "trying" in d.status, what="progress in the status bar")
            assert not d.app._main.query_one("#btn-stop", Button).disabled
            await d.pilot.press("s")
            await d.idle()
            assert "Stopped:" in d.log, d.log
            assert "0 trouble" not in d.log and "No module answered" not in d.log, d.log

    drive(check, store=store)
    assert [s["status"] for s in store.sessions()] == ["cancelled"] * 3


# -- live view -------------------------------------------------------------------------
def test_live_values_are_shown_whole_and_can_be_stopped():  # TUI-4, TUI-9
    async def check(d):
        await d.attach(adapter(car=FakeCar(obd={"010C": "410C0C81"})))
        d.set("pids", "rpm,ELM_VOLTAGE")
        await d.pilot.press("w")
        await d.until(lambda: d.app._samples >= 1, what="a sample")
        await d.pilot.pause(0.1)
        table = d.app._main.query_one("#table", DataTable)
        assert table.get_row("RPM") == ["RPM", "800.25", "rpm"], table.get_row("RPM")
        lines = "\n".join(table.render_line(y).text for y in range(table.size.height))
        assert "800.25" in lines, lines
        watch = d.app._main.query_one("#btn-watch", Button)
        assert not watch.disabled and "Stop" in str(watch.label)
        assert not d.app._main.query_one("#btn-disconnect", Button).disabled
        stop = d.app._main.query_one("#btn-stop", Button)
        assert d.app.screen.region.contains_region(stop.region) and stop.region.height == 1
        await d.pilot.click("#btn-stop")
        await d.idle()
        assert not d.app._live and str(watch.label) == "Watch live PIDs"

    drive(check, size=(80, 24), no_log=True)


def test_monitor_stores_samples_and_shows_long_values():  # TUI-4
    store = new_store()

    async def check(d):
        await d.attach(adapter(FakeModule("744", dids={0x0123: "0A"})))
        d.set("module", "744"), d.set("dids", "F190,0123"), d.set("interval", "0.2")
        await d.pilot.press("o")
        await d.until(lambda: d.app._samples >= 2, what="samples")
        table = d.app._main.query_one("#table", DataTable)
        assert table.get_row("can-c:744:F190")[3:] == [FAKE_VIN.encode().hex().upper(), FAKE_VIN]
        column = list(table.ordered_columns)[3]
        assert column.content_width >= 34, column.content_width
        await d.pilot.press("s")
        await d.idle()

    drive(check, store=store)
    session = store.sessions()[0]
    assert session["command"] == "monitor" and session["status"] == "ok", session
    rows = store.query("SELECT * FROM samples ORDER BY id")
    assert session["sample_count"] == len(rows) >= 4
    assert rows[0]["ts"] == rows[1]["ts"] and rows[1]["value_num"] == 10


# -- which car is it -------------------------------------------------------------------
def test_vin_does_not_follow_to_the_next_car():  # TUI-5
    store = new_store()

    async def check(d):
        d.set("range", "744-744")
        for vin in (FAKE_VIN, OTHER_VIN):
            await d.attach(adapter(FakeModule("744", dtcs=[("B0001", 0, 9)],
                                              dids={0xF190: vin.encode().hex()})))
            await d.run("C")
            assert d.app._main.query_one("#vin", Input).value == vin
            await d.run("ctrl+d")
            assert d.app._main.query_one("#vin", Input).value == ""
        await d.attach(adapter(car=FakeCar(vin=OTHER_VIN, stored=["P0171"])))
        d.set("vin", FAKE_VIN)  # typed, say, to look at stored data
        await d.run("g")
        assert f"this car reports VIN {OTHER_VIN}" in d.flat, d.log

    drive(check, store=store)
    assert [s["vin"] for s in store.sessions()] == [OTHER_VIN, OTHER_VIN, FAKE_VIN]
    for vin, codes in ((FAKE_VIN, {"B0001"}), (OTHER_VIN, {"B0001", "P0171"})):
        assert {row["code"] for row in store.vehicle_summary(vin)["dtcs"]} == codes


def test_capture_asks_when_the_typed_vin_is_another_car():  # TUI-5, D18
    store = new_store()

    async def check(d):
        await d.attach(adapter(FakeModule("744", dtcs=[("B0001", 0, 9)])))
        d.set("range", "744-744"), d.set("vin", OTHER_VIN)
        await d.pilot.press("C")
        await d.confirm_open()
        assert d.app.focused.id == "dialog-no"
        assert store.vehicle_summary(OTHER_VIN)["dtcs"] == []
        await d.pilot.click("#dialog-yes")
        await d.idle()
        assert d.app._main.query_one("#vin", Input).value == FAKE_VIN

    drive(check, store=store)
    again, first = store.sessions()
    assert (first["status"], first["vin"]) == ("error", None), first
    assert (again["status"], again["vin"]) == ("ok", FAKE_VIN), again
    assert len(store.vehicle_summary(FAKE_VIN)["dtcs"]) == 1


# -- connection ------------------------------------------------------------------------
def test_lost_adapter_is_dropped():  # TUI-10
    async def check(d):
        elm = adapter(FakeModule("7E0"), fail_after=5)
        await d.attach(elm)
        await d.run("g")
        assert "adapter was lost" in d.flat and "disconnected" in d.status, d.log
        assert elm.closed and d.app._elm is None
        # A capture keeps what it read and reports the failure in its result.
        elm = adapter(FakeModule("744"), fail_after=20)
        await d.attach(elm)
        d.set("range", "744-744")
        await d.run("C")
        assert elm.closed and "adapter was lost" in d.flat, d.log

    drive(check, no_log=True)


def test_connect_uses_the_given_port_and_refuses_other_devices():  # TUI-17
    port, stop = serve_pty(adapter(car=FakeCar()))

    async def check(d):
        await d.run("c")
        assert f"Connected to {port}" in d.flat and "connected" in d.status, d.log
        d.clear()
        await d.run("i")
        assert FAKE_VIN in d.log, d.log
        await d.run("ctrl+d")
        assert "disconnected" in d.status

    async def refuse(d):
        with_open = tui.Elm327
        try:
            def broken(*_args, **_kwargs):
                raise Elm327Error("no ELM327 adapter answered on /dev/x")
            tui.Elm327 = broken
            await d.run("c")
        finally:
            tui.Elm327 = with_open
        assert "no ELM327 adapter answered" in d.flat and "disconnected" in d.status, d.log

    try:
        drive(check, port=port, no_log=True)
    finally:
        stop()
    drive(refuse, port="/dev/x", no_log=True)


def test_no_log_and_db_are_honoured():
    folder = Path(tempfile.mkdtemp())

    async def check(d):
        await d.attach(adapter(car=FakeCar()))
        await d.run("g")

    drive(check, db=folder / "a.db", no_log=True)
    assert not (folder / "a.db").exists()
    drive(check, db=folder / "a.db")
    saved = Store(folder / "a.db", readonly=True)
    assert [s["command"] for s in saved.sessions()] == ["dtc"]
    saved.close()
    store = new_store()
    drive(check, store=store)
    assert store.available, "an injected store is the caller's to close"


# -- small things ----------------------------------------------------------------------
def test_module_map_escape_help_keys_and_busy_under_a_dialog():  # TUI-15, TUI-19
    async def check(d):
        await d.pilot.press("M")
        await d.pilot.pause()
        await d.pilot.press("escape")
        await d.idle()
        assert "Module map ─" not in d.log
        await d.run("M")
        await d.pilot.press("enter")
        await d.idle()
        assert "Module map ─" in d.log
        table = d.app._main
        await d.attach(adapter(FakeModule("7E0")))
        await d.pilot.press("d", "question_mark")
        assert d.dialog == "HelpScreen"
        text = "\n".join(strip.text for y in range(d.app.size.height)
                         for strip in [d.app.screen._compositor.render_strips()[y]])
        assert "question_mark" not in text and "?" in text, text
        await d.pilot.press("s")
        d.app.action_stop()
        await d.idle()
        # The run ended while Help was on top: the main screen must know.
        assert not table.query_one("#btn-info", Button).disabled

    drive(check, no_log=True)


def test_key_selection_refuses_and_explains():  # TUI-16, ARCH-5
    async def check(d):
        elm = adapter(FakeModule("742", seed="12345678"))
        await d.attach(elm)
        for module in ("747", "791", "799", "7E0", "123"):  # never filled in for the user
            await d.run("e")
            d.app.screen.query_one("#field-unlock", Switch).value = True
            await d.fill(module=module)
            await d.submit()
            assert d.dialog == "FormDialog", module
            error = str(d.app.screen.query_one("#dialog-error", Label).render())
            assert "No key can be computed" in error and "--" not in error, error
            await d.pilot.press("escape")
        assert elm.sent == []
        await d.run("e")
        d.app.screen.query_one("#field-unlock", Switch).value = True
        await d.fill(**{"module": "742", "device-id": "11872", "variant": "5"})
        await d.submit()
        await d.confirm_open()
        hint = str(d.app.screen.query("#dialog .hint").first().render())
        assert "CalculateKeyS1_IPC_PN" in hint and "variant 5" in hint, hint

    drive(check, no_log=True)


def test_front_end_shares_the_logic():  # TUI-16, TUI-18, ARCH-12
    from pacifica_obd import fca_keys

    assert tui.resolve_builtin is fca_keys.resolve_builtin
    source = Path(tui.__file__).read_text(encoding="utf-8")
    assert "pacifica_obd.cli" not in source and "configure_flow_control" not in source
    assert "_query(" not in source


def test_stop_during_the_setup_stops_the_write():  # SAFE-7
    async def check(d):
        module = FakeModule("744", replies={"2E012301": "6E0123"}, dids={0x0123: "55"})
        elm = adapter(module)
        inner = elm.cmd

        def cmd(command, wait=None):
            if command.startswith("STPTO") and d.app._busy == "Write DID":
                d.app.call_from_thread(d.app.action_stop)
            return inner(command, wait)

        elm.cmd = cmd
        await d.attach(elm)
        await _open_write(d)()
        await d.type_and_send("744")
        assert "2E012301" not in module.received, module.received
        assert "nothing was sent" in d.flat, d.log

    drive(check, no_log=True)


def test_a_routine_that_ran_is_not_recorded_as_cancelled():
    store = new_store()

    async def check(d):
        module = FakeModule("744", replies={"31010203": "71010203"})
        elm = adapter(module)
        inner = elm.cmd

        def cmd(command, wait=None):
            reply = inner(command, wait)
            if command.startswith("31"):
                d.app.call_from_thread(d.app.action_stop)  # too late
            return reply

        elm.cmd = cmd
        await d.attach(elm)
        d.app.action_routine()
        await d.pilot.pause()
        await d.fill(module="744", rid="0203")
        await d.submit()
        await d.type_and_send("744")
        assert "31010203" in module.received and "accepted by the module" in d.flat, d.log

    drive(check, store=store)
    session = store.sessions()[0]
    assert (session["command"], session["status"]) == ("routine", "ok"), session


def test_a_write_needs_a_known_unchanged_value_and_the_same_adapter():
    async def check(d):
        module = FakeModule("744", replies={"2E012301": "6E0123"})
        await d.attach(adapter(module))
        await d.run("W")
        await d.fill(module="744", did="0123", data="01")
        await d.submit()
        await d.idle()
        assert d.dialog == "Screen" and "refusing a blind write" in d.flat, d.log
        module.dids[0x0123] = "55"
        await _open_write(d)()
        module.dids[0x0123] = "56"
        await d.type_and_send("744")
        assert "changed since the preview" in d.flat, d.log
        await _open_write(d)()
        d.app._elm = tui.SessionKeeper(d.app._elm._elm)  # reconnected meanwhile
        await d.type_and_send("744")
        assert "reconnected since the review" in d.flat, d.log
        assert "2E012301" not in module.received, module.received

    drive(check, no_log=True)


def test_an_adapter_lost_after_a_write_leaves_the_outcome_unknown():  # SAFE-12
    store = new_store()

    async def check(d):
        elm = adapter(FakeModule("744", replies={"2E012301": "6E0123"}, dids={0x0123: "55"}))
        inner = elm.cmd

        def cmd(command, wait=None):
            reply = inner(command, wait)
            if command.startswith("2E"):
                raise Elm327Error("serial read failed")
            return reply

        elm.cmd = cmd
        await d.attach(elm)
        await _open_write(d)()
        await d.type_and_send("744")
        assert "outcome is unknown: do not repeat it" in d.flat, d.log
        assert "disconnected" in d.status

    drive(check, store=store)
    events = store.query("SELECT kind, detail FROM events WHERE kind = 'write-did'", ())
    assert events and '"unknown"' in events[0]["detail"], events


def test_monitoring_lets_an_unlock_end():  # SAFE-6
    clock = FakeClock()
    module = FakeModule("744")
    keeper = tui.SessionKeeper(FakeElm([module], clock=clock), clock=clock)
    session = keeper.open("can-c", "744")
    module.unlocked = True
    keeper.mark_unlocked(1)
    keeper.hold()
    for _second in range(70):
        tui.PacificaTui._open_for_read(None, keeper, session.bus, "744")
        tui.read_did(keeper, 0xF190, 0.25)
        clock.advance(1)
    assert not module.unlocked, "polling kept the module unlocked"


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func) and (
                len(sys.argv) < 2 or sys.argv[1] in name):
            func()
            print(f"ok  {name}", flush=True)
    print("all TUI checks passed")
