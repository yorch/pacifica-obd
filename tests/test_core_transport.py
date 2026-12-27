"""Adapter transport and UDS requests: timing, resync, retry safety, addressing.

    uv run python tests/test_core_transport.py
"""
from __future__ import annotations

import threading
from unittest import mock

from fake_elm import FAKE_VIN, FakeClock, FakeElm, FakeModule, FakeSerial, frames
from pacifica_obd import elm as elm_module
from pacifica_obd import uds
from pacifica_obd.adapter import AdapterError, address_module, configure_bus
from pacifica_obd.elm import Elm327, Elm327Error


def raises(kind, func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except kind as exc:
        return exc
    raise AssertionError(f"{kind.__name__} was not raised")


def on_serial(script, init=False):
    """An Elm327 over a FakeSerial, sharing its clock."""
    clock = FakeClock()
    port = FakeSerial(clock, script)
    patches = (mock.patch.object(elm_module.serial, "Serial", lambda *a, **k: port),
               mock.patch.object(elm_module.time, "monotonic", clock))
    for patch in patches:
        patch.start()
    try:
        return Elm327("fake", init=init), port, clock
    finally:
        patches[0].stop()


def test_a_long_reply_is_read_to_the_end():
    """40 frames at 20 ms each take longer than `wait`, but are never silent for it."""
    lines = frames("4C4", "59021F" + "00010009" * 69)
    script = {"1902FF": [(0.05, lines[0] + "\r")]
              + [(0.02, line + "\r") for line in lines[1:]] + [(0.02, "\r>")]}
    elm, port, _clock = on_serial(script)
    reply = elm.cmd("1902FF", wait=0.25)
    assert reply == lines and elm.last_complete, len(reply)
    assert len(uds.parse_dtcs(uds.parse_uds_frame(reply)[1])) == 69
    mock.patch.stopall()


def test_a_pending_reply_is_waited_for():
    script = {"2EF19041": [(0.05, "7E8 03 7F 2E 78 \r"), (4.0, "7E8 03 6E F1 90 \r"),
                           (0.01, "\r>")]}
    elm, port, _clock = on_serial(script)
    assert uds.write_did(elm, 0xF190, "41", wait=0.25)["status"] == "ok"
    assert port.executed == ["2EF19041"]
    mock.patch.stopall()


def test_after_a_truncated_read_the_next_command_is_not_lost():
    """The adapter treats any byte as an interrupt while busy: it ate the next ATSH."""
    script = {"22F190": [(0.05, "7E8 10 14 62 F1 90 31 43 34 \r"), (30.0, "\r>")],
              "ATSH744": [(0.01, "OK\r\r>")]}
    elm, port, _clock = on_serial(script)
    lines = elm.cmd("22F190", wait=0.25)
    assert not elm.last_complete and "STOPPED" not in lines, lines
    assert uds.parse_uds_frame(lines) == (None, None), "half a reply is no reply"
    assert elm.cmd("ATSH 744") == ["OK"]
    assert port.executed == ["22F190", "ATSH744"], port.executed
    mock.patch.stopall()


def test_a_silent_write_is_never_sent_twice():
    for tail in ([(60.0, "\r>")], []):  # still busy, or the prompt itself was lost
        script = {"2EF19041": [(0.05, "7E8 03 7F 2E 78 \r"), *tail],
                  "ATI": [(0.01, "ELM327 v1.4b\r\r>")]}
        elm, port, _clock = on_serial(script)
        result = uds.write_did(elm, 0xF190, "41", wait=0.25)
        assert result["status"] == "pending" and "outcome is unknown" in result["reason"], result
        assert port.executed.count("2EF19041") == 1, port.executed
        elm.cmd("ATRV")
        assert port.executed.count("2EF19041") == 1, port.executed
        mock.patch.stopall()


def test_a_dead_adapter_is_an_error():
    elm, _port, _clock = on_serial({"0100": [], "ATI": []})
    assert "stopped responding" in str(raises(Elm327Error, elm.cmd, "0100", 0.25))
    mock.patch.stopall()
    # a serial device that is not an ELM327 echoes nothing useful
    silent = {c: [(0.01, "login:\r>")] for c in ("ATZ", "ATE0", "ATL0", "ATS1")}
    assert "no ELM327" in str(raises(Elm327Error, on_serial, silent, True))
    mock.patch.stopall()


def test_one_command_per_call():
    elm, port, _clock = on_serial({})
    for text in ("", "  ", "ATSH 7E0\r14FFFFFF", "0100\n04", "caf\u00e9"):
        raises(ValueError, elm.cmd, text)
    assert port.executed == []
    mock.patch.stopall()


def test_a_module_is_addressed_with_its_own_filter():
    """A body module answers at request - 0x280; the last module's filter hid it."""
    elm = FakeElm([FakeModule("7E0"), FakeModule("744", dtcs=[("B0001", 0x11, 0x09)])])
    configure_bus(elm, "can-c", 100)
    assert address_module(elm, 0x7E0) == "7E8"
    assert address_module(elm, "744") == "4C4"
    codes = uds.read_dtcs(elm, 0.25, "4C4")
    assert codes["status"] == "ok" and codes["dtcs"][0]["code"] == "B0001", codes
    assert address_module(elm, "7DF") is None and elm.filter is None
    for bad in ("zz", 0x800, -1):
        raises(AdapterError, address_module, elm, bad)
    for prefix in ("ATSH", "ATCRA"):
        raises(AdapterError, address_module, FakeElm([FakeModule("744")], reject=[prefix]), 0x744)


def test_discovery_reports_failure_and_cancellation():
    modules = [FakeModule("744", replies={"1003": "7F1011"}), FakeModule("7E0")]
    found = list(uds.probe_ids_multi(FakeElm(modules), 0x740, 0x7FF,
                                     receive_id=lambda rid: rid + 8 if rid >= 0x7E0
                                     else rid - 0x280))
    assert [(m["request_id"], m["response_id"], m["kind"]) for m in found] == [
        ("744", "4C4", "negative"), ("7E0", "7E8", "positive")], found
    # unplugged half way: an error, never "found 0 modules"
    raises(Elm327Error, list, uds.probe_ids_multi(FakeElm(modules, fail_after=9), 0x700, 0x7FF))
    raises(Elm327Error, list, uds.probe_ids_multi(FakeElm(modules, reject=["ATSH"]), 0x700, 0x7FF))
    elm, stop = FakeElm(modules), threading.Event()
    stop.set()
    assert list(uds.probe_ids_multi(elm, 0x700, 0x7FF, cancel=stop)) == [] and not elm.sent
    list(uds.probe_ids_multi(elm, 0x7D0, 0x7FF))
    assert "ATSH 7DF" not in elm.sent and "ATSH 7E8" not in elm.sent, "broadcast was probed"


def test_dtc_states():
    cases = {"09": "active", "01": "active", "08": "stored", "80": "stored", "04": "pending",
             "20": "history", "50": "not_tested", "40": "not_tested", "00": "history"}
    for status, state in cases.items():
        assert uds.dtc_state(status) == state, (status, uds.dtc_state(status))
    dtcs = uds.parse_dtcs("5902FF" + "030000" + "09" + "C10000" + "50" + "A00100" + "20")
    assert [d["state"] for d in dtcs] == ["active", "not_tested", "history"], dtcs
    assert uds.count_dtcs(dtcs) == 1, "untested and past records are not trouble codes"


def test_failed_dtc_reads_say_why():
    for reply, status, word in (("7F1922", "negative", "conditions"), (None, "no_response", ""),
                                ("7F1978", "no_response", "still working"),
                                ("5902FF0300", "no_response", "damaged")):
        elm = FakeElm([FakeModule("7E0", replies={"1902FF": reply})])
        address_module(elm, 0x7E0)
        result = uds.read_dtcs(elm, 0.25, "7E8")
        assert result["status"] == status and word in result["detail"], result
        assert result["dtcs"] == []


def test_write_outcomes_are_told_apart():
    def write(reply, **kwargs):
        elm = FakeElm([FakeModule("7E0", replies={"2EF19041": reply})], **kwargs)
        address_module(elm, 0x7E0)
        return uds.write_did(elm, 0xF190, "41", expect_header="7E8")

    assert write("6EF190")["status"] == "ok"
    assert write("7F2E78")["status"] == "pending", "pending is not a refusal"
    refused = write("7F2E33")
    assert refused["status"] == "negative" and "locked" in refused["nrc_text"], refused
    assert write(None)["status"] == "no_response"
    assert write("6EF191")["status"] == "unexpected"
    assert write("6EF190", reject=["2E"])["status"] == "not_sent"
    elm = FakeElm([FakeModule("7E0", replies={"2EF19041": ["7E9 03 6E F1 90"]})])
    address_module(elm, 0x7E0)
    assert uds.write_did(elm, 0xF190, "41", expect_header="7E8")["status"] == "wrong_responder"


def test_padded_text_is_still_text():
    assert uds.ascii_payload("62F190" + FAKE_VIN.encode().hex() + "0000", "62F190") == FAKE_VIN


def test_ctrl_c_during_a_write_is_not_an_error_and_unplugging_is():
    import errno
    import termios

    from pacifica_obd.elm import Elm327, Elm327Error

    class Port:
        def __init__(self, *failures):
            self.failures, self.written = list(failures), []

        def write(self, data):
            self.written.append(data)

        def flush(self):
            if self.failures:
                raise termios.error(self.failures.pop(0), "from tcdrain")

    elm = Elm327.__new__(Elm327)
    elm.ser = Port(errno.EINTR, errno.EINTR)
    elm._write(b"22F190\r")
    assert elm.ser.written == [b"22F190\r"], "an interrupted wait must not send again"
    elm.ser = Port(errno.EIO)
    try:
        elm._write(b"22F190\r")
    except Elm327Error:
        return
    raise AssertionError("an unplugged adapter must be reported as an adapter error")


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all transport checks passed")
