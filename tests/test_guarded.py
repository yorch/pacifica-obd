"""The checks around a write, shared by every front end (synthetic data only).

``uv run python tests/test_guarded.py``
"""

import threading

from fake_elm import FakeClock, FakeElm, FakeModule

from pacifica_obd import guarded
from pacifica_obd.diag_session import SessionKeeper

TARGET = {"bus": "can-c", "module": "744"}


def _car():
    clock = FakeClock()
    module = FakeModule("744", dids={0x0123: "55"},
                        replies={"2E012301": "6E0123", "31010203": "71010203"})
    return clock, module, SessionKeeper(FakeElm([module], clock=clock), clock=clock)


def _sent(module) -> list[str]:
    return [request for request in module.received if request[:2] in ("2E", "31")]


def test_an_old_confirmation_sends_nothing():
    clock, module, keeper = _car()
    seen = guarded.preview_write_did(keeper, **TARGET, did=0x0123, data="01")
    authorize = guarded.confirmation(clock)
    send = {**TARGET, "did": 0x0123, "data": "01", "expected_current": seen["current"]}
    clock.advance(guarded.CONFIRM_TTL_S)
    try:
        guarded.execute_write_did(keeper, **send, authorize=authorize)
    except guarded.ConfirmationExpired as exc:
        assert "nothing was sent" in str(exc)
    else:
        raise AssertionError("an old confirmation was accepted")
    assert _sent(module) == []
    assert guarded.execute_write_did(
        keeper, **send, authorize=guarded.confirmation(clock))["status"] == "ok"
    assert _sent(module) == ["2E012301"]


def test_an_unlock_that_ended_during_the_review_sends_nothing():
    for preview, execute, params in (
            (guarded.preview_write_did, guarded.execute_write_did, {"did": 0x0123, "data": "01"}),
            (guarded.preview_routine, guarded.execute_routine,
             {"rid": 0x0203, "sub": 1, "data": ""})):
        clock, module, keeper = _car()
        keeper.open("can-c", "744")
        keeper.mark_unlocked(1)
        seen = preview(keeper, **TARGET, **params)
        assert seen["unlocked_level"] == 1
        clock.advance(61)
        result = execute(keeper, **TARGET, **params, expected_level=1)
        assert result["status"] == "confirm_stale" and not result["sent"], result
        assert "unlock ended" in result["reason"] and _sent(module) == []


def test_a_stop_during_the_read_ends_the_preview():
    _clock, module, keeper = _car()
    cancel = threading.Event()
    inner = keeper._elm.cmd

    def cmd(command, wait=None):
        if command == "220123":
            cancel.set()
        return inner(command, wait)

    keeper._elm.cmd = cmd
    try:
        guarded.preview_write_did(keeper, **TARGET, did=0x0123, data="01", cancel=cancel)
    except guarded.OperationCancelled:
        pass
    else:
        raise AssertionError("a stopped preview must not be offered for confirmation")
    assert _sent(module) == []


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all guarded checks passed")
