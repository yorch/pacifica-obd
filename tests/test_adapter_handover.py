"""python-OBD resets the adapter as it closes; the raw channel must survive that.

    uv run python tests/test_adapter_handover.py
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor

import obd

from fake_elm import FakeCar, FakeElm, FakeModule, serve_pty
from pacifica_obd.elm import Elm327, Elm327Error

obd.logger.setLevel(logging.CRITICAL)


class SlowReset(FakeElm):
    """Takes a while to reset, like a chip that reboots."""

    delay = 0.0

    def reply(self, command: str) -> list[str]:
        if command.upper() == "ATZ":
            time.sleep(self.delay)
        return super().reply(command)


def handover(delay: float, drops_input: bool) -> None:
    elm = SlowReset([FakeModule("7E0")], FakeCar())
    elm.delay = delay
    port, stop = serve_pty(elm, drop_after_reset=drops_input)
    try:
        for _ in range(2):
            obd.OBD(port, baudrate=115200, fast=False, timeout=2).close()
            channel = Elm327(port)
            try:
                # In step: each answer belongs to the command that was just sent.
                assert "OK" in channel.cmd("ATE0"), delay
                assert channel.cmd("ATI")[0].startswith("ELM327"), delay
                assert channel.cmd("ATS1") == ["OK"], delay
            finally:
                channel.close()
    finally:
        stop()


def test_a_late_reset_reply_does_not_shift_the_answers():
    cases = [(delay, drops) for delay in (0.0, 0.02, 0.3, 0.9) for drops in (False, True)]
    with ThreadPoolExecutor(len(cases)) as pool:
        for job in [pool.submit(handover, *case) for case in cases]:
            job.result()


def test_another_serial_device_is_still_refused():
    class Other(FakeElm):
        def reply(self, command: str) -> list[str]:
            return ["login:"]

    port, stop = serve_pty(Other())
    try:
        Elm327(port, timeout=0.3).close()
    except Elm327Error as exc:
        assert "no ELM327 adapter answered" in str(exc)
    else:
        raise AssertionError("a stranger passed for an adapter")
    finally:
        stop()


if __name__ == "__main__":
    for name, test in sorted(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"PASS {name}")
