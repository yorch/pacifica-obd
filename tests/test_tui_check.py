"""The pre-trip check in the terminal UI, against the shared fake adapter.

Run: uv run python tests/test_tui_check.py
"""

from __future__ import annotations

import sys
import time

from test_tui_flows import OTHER_VIN, adapter, drive, new_store  # first: isolates the data folder

from fake_elm import FAKE_VIN, FakeCar, FakeElm, FakeModule

from pacifica_obd.diag_session import SessionKeeper
from pacifica_obd.elm import Elm327Error

NEEDED = ("7E0", "744", "747", "75A")


def whole_car(dtcs=None, *, without=(), vin=FAKE_VIN, **kwargs) -> FakeElm:
    return adapter(*(FakeModule(name, dtcs=(dtcs or {}).get(name, ()),
                                dids={0xF190: vin.encode().hex()})
                     for name in NEEDED if name not in without),
                   car=FakeCar(vin=vin), **kwargs)


AIRBAG = {"744": [("B0001", 0, 0x09)]}


def test_check_says_ready_only_after_a_full_clean_read_and_is_stored():
    store = new_store()

    async def check(d):
        await d.attach(whole_car())
        d.set("bus", "can-ihs"), d.set("range", "700-701")  # the check ignores both
        await d.run("k")
        assert "READY TO DRIVE" in d.log and "Every module answered" in d.flat, d.log
        assert "Could not be checked" not in d.log and "cannot see tyres" in d.flat, d.log

    drive(check, store=store)
    session = store.sessions()[0]
    assert (session["command"], session["status"], session["vin"]) == ("check", "ok", FAKE_VIN)
    assert session["read_codes"], session


def test_check_puts_the_verdict_after_the_findings():
    async def check(d):
        await d.attach(whole_car(AIRBAG, without=("747",)))
        await d.pilot.click("#btn-check")
        await d.idle()
        places = [d.log.index(text) for text in (
            "Active airbag fault", "Could not be checked", "brake controller (ABS)",
            "DO NOT DRIVE", "Leave the car parked")]
        assert places == sorted(places), d.log
        assert "READY" not in d.log, d.log

    drive(check, size=(80, 24), no_log=True)


def test_check_of_a_silent_car_is_not_clean():
    async def check(d):
        await d.attach(adapter())
        await d.run("k")
        assert "NOT FULLY CHECKED" in d.log and "No control module answered" in d.flat, d.log
        assert "Turn the ignition on" in d.flat, d.log

    drive(check, no_log=True)


def test_check_keeps_a_fault_when_the_adapter_is_lost():
    store = new_store()

    async def check(d):
        elm = whole_car(AIRBAG)
        real = elm.cmd

        def unplug(command, wait=None):
            if elm.header == 0x747 and command.startswith("19"):
                raise Elm327Error("serial write failed: device disconnected")
            return real(command, wait)

        elm.cmd = unplug
        await d.attach(elm)
        await d.run("k")
        assert "DO NOT DRIVE" in d.log and "Active airbag fault" in d.flat, d.log
        assert "The adapter was lost" in d.flat and "press c to reconnect" in d.flat, d.log
        assert elm.closed and d.app._elm is None

    drive(check, store=store)
    session = store.sessions()[0]
    assert session["status"] == "error"
    assert {r["code"] for r in store.session_rows(session["id"], "dtcs")} == {"B0001"}


def test_a_stopped_check_does_not_take_back_the_earlier_one():
    store = new_store()

    async def check(d):
        await d.attach(whole_car(AIRBAG))
        await d.run("k")
        elm = whole_car()
        real = elm.reply
        elm.reply = lambda command: (time.sleep(0.002), real(command))[1]
        d.app._elm = SessionKeeper(elm)
        d.clear()
        await d.pilot.press("k")
        await d.until(lambda: "trying" in d.status, what="progress in the status bar")
        await d.pilot.press("s")
        await d.idle()
        assert "NOT FULLY CHECKED" in d.log and "stopped before it finished" in d.flat, d.log
        assert 'said "Do not drive"' in d.flat and "still stands" in d.flat, d.log
        assert "No control module answered" not in d.flat, d.log
        # Repaired and read in full: now it is taken back, also for the check after that.
        await d.attach(whole_car())
        d.clear()
        await d.run("k")
        assert "READY TO DRIVE" in d.log and "still stands" not in d.flat, d.log
        await d.attach(whole_car(without=("747",)))
        d.clear()
        await d.run("k")
        assert "NOT FULLY CHECKED" in d.log and "still stands" not in d.flat, d.log

    drive(check, store=store)
    assert [s["status"] for s in store.sessions()] == ["ok", "ok", "cancelled", "ok"]


def test_a_check_is_compared_with_the_same_car_only():
    async def check(d):
        await d.attach(whole_car(AIRBAG))
        await d.run("k")
        await d.attach(whole_car(without=("747",), vin=OTHER_VIN))
        d.clear()
        await d.run("k")
        assert "still stands" not in d.flat, d.log
        # Another adapter session, and the car does not say which one it is.
        await d.attach(whole_car(AIRBAG))
        await d.run("k")
        silent = whole_car(without=("747",), vin="")
        silent.car.obd["0902"] = None
        d.app._forget_adapter()
        await d.attach(silent)
        d.clear()
        await d.run("k")
        assert "If this is still the same car" in d.flat and "still stands" in d.flat, d.log

    drive(check, no_log=True)


def test_a_check_with_a_failed_scan_is_not_stored_as_complete():
    store = new_store()

    async def check(d):
        await d.attach(whole_car(reject=("STP53",)))
        await d.run("k")
        assert "NOT FULLY CHECKED" in d.log and "rejected by adapter" in d.flat, d.log
        assert "stopped before" not in d.flat and "run to the end" not in d.flat, d.log

    drive(check, store=store)
    assert store.sessions()[0]["status"] == "error"


def test_a_check_never_uses_the_vin_of_an_earlier_read():
    store = new_store()

    async def check(d):
        await d.attach(whole_car(AIRBAG))
        await d.run("k")
        # The plug moves without a disconnect, to a car that does not say its VIN.
        other = whole_car({"747": [("C0040", 0, 0x09)]}, vin="")
        other.car.obd["0902"] = None
        d.app._elm = SessionKeeper(other)
        d.set("vin", OTHER_VIN)
        d.clear()
        await d.run("k")
        assert "this car reports VIN" not in d.flat and "still stands" not in d.flat, d.log
        # One used module with another car's VIN does not say which car this is; two do.
        for donors, vin in ((1, None), (2, OTHER_VIN)):
            used = whole_car()
            used.car.obd["0902"] = None
            for index, module in enumerate(used.modules):
                module.dids = {0xF190: OTHER_VIN.encode().hex()} if 1 <= index <= donors else {}
            d.app._elm = SessionKeeper(used)
            d.set("vin", "")
            await d.run("k")
            assert d.app._car_vin == vin, (donors, d.app._car_vin)

    drive(check, store=store)
    rows = store.sessions()
    assert [row["vin"] for row in rows] == [OTHER_VIN, None, OTHER_VIN, FAKE_VIN], rows
    assert {r["vin"] for r in store.session_rows(rows[2]["id"], "dtcs")} == {OTHER_VIN}


def test_every_unsettled_check_is_remembered():
    async def check(d):
        climate = FakeModule("783", dtcs=[("B1234", 0, 0x09)], bus="can-ihs")
        mute = FakeModule("783", replies={"1902FF": "7F1911"}, bus="can-ihs")
        for fault, module, without, words in (
                (AIRBAG, FakeModule("783", bus="can-ihs"), (), "DO NOT DRIVE"),
                (None, climate, ("747",), 'said "Do not drive"'),
                # The airbag is settled now, the climate control can no longer be read.
                (None, mute, (), 'said "Needs attention"')):
            car = whole_car(fault, without=without)
            car.modules.append(module)
            await d.attach(car)
            d.clear()
            await d.run("k")
            assert words in d.flat and "READY TO DRIVE" not in d.log, d.log

    drive(check, no_log=True)


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func) and (
                len(sys.argv) < 2 or sys.argv[1] in name):
            func()
            print(f"ok  {name}", flush=True)
    print("all pre-trip check tests passed")
