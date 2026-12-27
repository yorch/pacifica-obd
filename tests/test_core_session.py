"""Keeping one diagnostic session alive between an unlock and a write.

    uv run python tests/test_core_session.py
"""
from __future__ import annotations

import threading

from fake_elm import FakeClock, FakeElm, FakeModule
from pacifica_obd import uds
from pacifica_obd.adapter import AdapterError
from pacifica_obd.diag_session import SessionKeeper, confirm_unlock, prepare_unlock
from pacifica_obd.security import SecurityLeaseStore

TARGET = {"bus": "can-c", "module": "744", "level": 1}


def right_key(_seed, **_ctx):
    return 0xABCD


def bench(**module_options):
    clock = FakeClock()
    module = FakeModule("744", **module_options)
    elm = FakeElm([module, FakeModule("7E0")], clock=clock)
    return SessionKeeper(elm, clock=clock), SecurityLeaseStore(60, clock=clock), module, clock


def idle(keeper, clock, seconds):
    """Let time pass the way a front end does: tick whenever the adapter is idle."""
    end = clock() + seconds
    while clock() < end:
        delay = keeper.tick()
        clock.advance(min(delay or 1.0, end - clock()) or 0.01)


def refused(func, *args, **kwargs) -> str:
    try:
        func(*args, **kwargs)
    except AdapterError as exc:
        return str(exc)
    raise AssertionError("not refused")


def test_unlock_then_write_works_in_one_session():
    keeper, leases, module, clock = bench()
    preview = prepare_unlock(keeper, leases, provider=right_key, **TARGET)
    assert preview["status"] == "preview" and preview["request"] == "2702ABCD", preview
    assert "2702ABCD" not in module.received, "a preview must not send the key"
    idle(keeper, clock, 20)  # the user reads the key and types the confirmation
    result = confirm_unlock(keeper, leases, preview["token"], **TARGET)
    assert result["status"] == "unlocked" and result["sent"], result
    idle(keeper, clock, 20)
    session = keeper.open("can-c", "744")
    assert session.reused and session.unlocked_level == 1, session
    written = uds.write_did(keeper, 0x2023, "01", expect_header=session.response_id)
    assert written["status"] == "ok" and module.written == {0x2023: "01"}, written
    assert module.received.count("1003") == 1, "a second 10 03 locks the module"
    assert module.received.count("2701") == 1, "one seed per unlock"
    assert set(module.received) >= {"3E80"}, module.received


def test_without_the_keeper_the_write_is_refused():
    """Documents the defect: re-entering the session locks the module again."""
    _keeper, _leases, module, _clock = bench()
    module.session_until, module.unlocked = 200.0, True
    module.answer("1003", 100.0)
    assert module.answer("2E202301", 100.0) == "7F2E33"


def test_the_hold_ends_by_itself():
    keeper, leases, module, clock = bench()
    preview = prepare_unlock(keeper, leases, provider=right_key, **TARGET)
    idle(keeper, clock, 75)
    assert keeper.tick() is None and keeper.hold_remaining() == 0
    late = [t for t in module.received if t == "3E80"]
    assert 25 <= len(late) <= 32, len(late)
    before = list(module.received)
    result = confirm_unlock(keeper, leases, preview["token"], **TARGET)
    assert result["status"] == "session_lapsed" and result["sent"] is False, result
    assert module.received == before, "nothing may be sent for a dead seed"


def test_a_lease_is_single_use_and_bound_to_its_module():
    keeper, leases, module, _clock = bench()
    preview = prepare_unlock(keeper, leases, provider=right_key, **TARGET)
    other = confirm_unlock(keeper, leases, preview["token"], **{**TARGET, "level": 3})
    assert other["sent"] is False and other["unlocked"] is False, other
    preview = prepare_unlock(keeper, leases, provider=right_key, **TARGET)
    confirm_unlock(keeper, leases, preview["token"], **TARGET)
    again = confirm_unlock(keeper, leases, preview["token"], **TARGET)
    assert again["sent"] is False, again
    assert sum(r.startswith("2702") for r in module.received) == 1, module.received


def test_a_wrong_key_is_reported_and_not_retried():
    keeper, leases, module, _clock = bench()
    preview = prepare_unlock(keeper, leases, provider=lambda seed, **c: 1, **TARGET)
    result = confirm_unlock(keeper, leases, preview["token"], **TARGET)
    assert result["status"] == "rejected" and result["nrc"] == "35", result
    assert keeper.unlocked_level("can-c", "744") is None
    assert sum(r.startswith("27") for r in module.received) == 2


def test_no_key_means_no_lease():
    keeper, leases, _module, _clock = bench()
    preview = prepare_unlock(keeper, leases, provider=None, **TARGET)
    assert preview["status"] == "no_key_provider" and preview["token"] is None, preview
    assert keeper.tick() is None, "nothing to keep alive"


def test_anything_that_ends_the_session_is_noticed():
    for command in ("1003", "1001", "1101"):
        keeper, _leases, _module, _clock = bench()
        keeper.open("can-c", "744")
        keeper.mark_unlocked(1)
        keeper.cmd(command)
        assert keeper.unlocked_level("can-c", "744") is None, command
    keeper, _leases, _module, clock = bench()
    keeper.open("can-c", "744")
    clock.advance(4.5)
    assert not keeper.in_session("can-c", "744"), "S3 is about to run out"
    assert keeper.open("can-c", "744").reused is False


def test_keep_alive_never_reaches_another_module():
    keeper, _leases, module, clock = bench()
    keeper.open("can-c", "744")
    keeper.hold()
    keeper.cmd("ATSH 7E0")
    clock.advance(3)
    assert keeper.tick() is None and "3E80" not in module.received


def test_a_session_for_writing_must_be_proven():
    keeper, _leases, _module, _clock = bench(replies={"1003": "7F1022"})
    assert "did not enter" in refused(keeper.open, "can-c", "744")
    keeper, _leases, module, _clock = bench()
    assert "no known response" in refused(keeper.open, "can-c", "7DF")
    assert not module.received, "a write must never be broadcast"
    keeper, _leases, _module, _clock = bench(replies={"1003": ["4C5 06 50 03 00 32 01 F4"]})
    refused(keeper.open, "can-c", "744")
    keeper = SessionKeeper(FakeElm([FakeModule("744", bus="can-ihs")]))
    refused(keeper.open, "can-c", "744")


def test_background_keep_alive_uses_the_adapter_one_command_at_a_time():
    ticked = threading.Event()

    class Elm(FakeElm):
        def cmd(self, command, wait=None):
            if command == "3E80":
                ticked.set()
            return super().cmd(command, wait)

    now = FakeClock()
    keeper = SessionKeeper(Elm([FakeModule("744")], clock=now), clock=now)
    keeper.open("can-c", "744")
    keeper.hold()
    now.advance(3)
    with keeper.keep_alive():
        assert ticked.wait(2), "no TesterPresent while waiting for the user"
    count = keeper.sent.count("3E80")
    now.advance(3)
    assert keeper.sent.count("3E80") == count, "the thread outlived the block"


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all diagnostic session checks passed")
