"""The CLI from argv to exit code, against a fake adapter on a pseudo-terminal.

`cli.main()` runs unchanged: python-OBD, pyserial and the raw transport all talk to
`tests/fake_elm.py`, which hides replies the real adapter would hide.

    uv run python tests/test_cli_commands.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from fake_elm import FAKE_VIN, FakeCar, FakeElm, FakeModule, serve_pty

os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()

from rich.console import Console  # noqa: E402

from pacifica_obd import cli  # noqa: E402
from pacifica_obd.elm import Elm327, Elm327Error  # noqa: E402

OTHER_VIN = "2C4TESTPAC1F1CA99"  # synthetic
SILENT = {"0100": None, "0120": None, "0140": None, "0101": None, "03": None, "07": None,
          "0A": None, "0902": None, "04": None, "020200": None}


@contextlib.contextmanager
def car(modules=(), generic=None, **kwargs):
    """Yield ``(elm, port)`` for a fake car behind a pseudo-terminal."""
    elm = FakeElm(modules, generic, **kwargs)
    port, stop = serve_pty(elm)
    try:
        yield elm, port
    finally:
        stop()


def run(*argv, stdin: str = "", home: str | None = None):
    """``(exit code, stdout, stderr)`` of one CLI run."""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    env = {"PACIFICA_OBD_HOME": home or tempfile.mkdtemp()}
    with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO(stdin)), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli.main([str(arg) for arg in argv])
        except SystemExit as exc:
            code = exc.code or 0
    return code, out.getvalue(), err.getvalue()


def run_json(*argv, **kwargs):
    code, out, err = run("--json", *argv, **kwargs)
    return code, json.loads(out) if out.strip() else None, err


def rows(home: str, sql: str):
    with contextlib.closing(sqlite3.connect(Path(home) / "pacifica.db")) as conn:
        return conn.execute(sql).fetchall()


def faults(module: FakeModule, service: str) -> list[str]:
    return [request for request in module.received if request.startswith(service)]


# --------------------------------------------------------------------------- #
# generic OBD-II
# --------------------------------------------------------------------------- #
def test_ignition_off_is_never_reported_as_no_codes():
    with car(generic=FakeCar(obd=SILENT)) as (_elm, port):
        for command in ("dtc", "scan", "readiness", "freeze", "live"):
            code, out, err = run("--port", port, "--json", command)
            assert code == 2, (command, code, out)
            assert out == "", (command, out)
            assert "ignition" in err, (command, err)
        code, out, err = run("--port", port, "dtc")
        assert code == 2 and "none" not in out, out
        code, info, _err = run_json("info", "--port", port)
        assert code == 0 and info["link"] == "adapter" and info["vin"] is None, info


def test_missing_port_is_an_error_not_a_quiet_car():
    for command in ("dtc", "scan", "info", "modules", "dump"):
        code, out, err = run("--port", "/dev/nope", "--json", command)
        assert code == 2 and out == "", (command, code, out)
        assert "/dev/nope" in err, (command, err)
    with mock.patch("obd.scan_serial", return_value=["/dev/cu.Bluetooth-Incoming-Port"]):
        code, _out, err = run("dtc")  # never open some unrelated serial port
    assert code == 2 and "No adapter found" in err, err


def test_dtc_reads_all_three_lists_and_records_them():
    home = tempfile.mkdtemp()
    with car(generic=FakeCar(stored=["P0171"], permanent=["P0420"])) as (_elm, port):
        code, data, _err = run_json("dtc", "--port", port, home=home)
        text_code, out, _err = run("dtc", "--port", port)
    assert code == text_code == 0
    assert [c["code"] for c in data["stored"]] == ["P0171"]
    assert data["pending"] == [] and data["permanent"][0]["code"] == "P0420"
    assert data["total"] == 2 and data["cleared"] is False
    assert "Pending codes (mode 07): none" in out and "P0420" in out, out
    assert rows(home, "SELECT code, state FROM dtcs") == [("P0171", "stored"),
                                                         ("P0420", "permanent")]


def test_a_refused_code_read_says_not_read():
    with car(generic=FakeCar(obd={"03": "7F0322"})) as (_elm, port):
        code, data, _err = run_json("dtc", "--port", port)
        assert code == 3 and data["stored"] is None and data["read"]["stored"] == "negative"
        code, out, _err = run("scan", "--port", port)
        assert code == 3 and "Stored codes (mode 03): not read" in out, out


STANDING = {"010C": "410C0000"}  # engine off; the fake car already stands still


def test_clear_only_succeeds_when_the_car_confirms():
    with car(generic=FakeCar(stored=["P0171"], obd={**STANDING, "04": "7F0422"})) as (elm, port):
        code, data, _err = run_json("dtc", "--clear", "--force", "--port", port)
        assert code == 3 and data["cleared"] is False and data["clear"]["reason"], data
        assert [c for c in elm.sent if c.startswith("04")] == ["04"], elm.sent
    with car(generic=FakeCar(stored=["P0171"], obd=STANDING)) as (elm, port):
        code, _out, err = run("dtc", "--clear", "--port", port, stdin="")  # stdin closed
        assert code == 2 and "nothing was cleared" in err, err
        assert "04" not in elm.sent
        code, _out, _err = run("dtc", "--clear", "--json", "--port", port)
        assert code == 2 and "04" not in elm.sent
        code, out, _err = run("dtc", "--clear", "--port", port, stdin="yes\n")
        assert code == 0 and "confirmed" in out, out


def test_clear_checks_the_car_even_with_force():
    clear = ("dtc", "--clear", "--force", "--port")
    for car_state, status, code in (
            (FakeCar(stored=["P0171"]), "not_standing", 3),  # the engine runs
            (FakeCar(stored=["P0171"], obd={**STANDING, "010D": "410D05"}), "not_standing", 3),
            (FakeCar(stored=["P0171"], obd={"010C": None}), "not_standing", 3),
            (FakeCar(obd={**STANDING, "03": "7F0322"}), "codes_unread", 3),
            (FakeCar(obd={**STANDING, "07": "7F0722"}), "codes_unread", 3),
            (FakeCar(permanent=["P0420"], obd=STANDING), "nothing_to_clear", 0),
            (FakeCar(obd=STANDING), "nothing_to_clear", 0)):
        with car(generic=car_state) as (elm, port):
            got, data, _err = run_json(*clear, port)
            assert (got, data["clear"]["status"]) == (code, status), data
            assert data["cleared"] is False and data["clear"]["reason"], data
            assert "04" not in elm.sent, elm.sent


def test_a_clear_without_an_answer_is_not_called_refused():
    home = tempfile.mkdtemp()
    silent = FakeCar(stored=["P0171"], obd={**STANDING, "04": None})
    with car(generic=silent) as (elm, port):
        code, _out, err = run("dtc", "--clear", "--force", "--port", port, home=home)
        assert code == 3 and "may have been cleared" in err and "Not cleared" not in err, err
        code, data, _err = run_json("dtc", "--clear", "--force", "--port", port)
        assert data["clear"]["outcome"] == "unknown" and data["clear"]["sent"] is True, data
    assert '"unknown"' in rows(home, "SELECT detail FROM events WHERE kind = 'clear-codes' "
                                     "ORDER BY id DESC")[0][0]


def test_codes_that_changed_or_vanished_during_the_question_are_not_cleared():
    for later, text in (({"03": "4301" + "0300"}, "changed since"),
                        ({"07": "7F0722"}, "could not be read again")):
        fake = FakeCar(stored=["P0171"], obd=STANDING)

        def answer(_prompt, fake=fake, later=later):
            fake.obd.update(later)
            return "yes"

        with car(generic=fake) as (elm, port), mock.patch("builtins.input", answer):
            code, _out, err = run("dtc", "--clear", "--port", port)
        assert code == 3 and text in " ".join(err.split()), err
        assert "04" not in elm.sent


def test_ctrl_c_during_a_send_says_that_the_outcome_is_unknown():
    real = cli.guarded.execute_write_did
    home = tempfile.mkdtemp()
    module = FakeModule("742", replies={"2EF1A001": "6EF1A0"}, dids={0xF1A0: "00"})

    def interrupted(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt

    with car([module]) as (_elm, port), \
            mock.patch.object(cli.guarded, "execute_write_did", interrupted):
        code, _out, err = run("write-did", "--module", "742", "--did", "F1A0", "--data", "01",
                              "--confirm", "--port", port, home=home)
    assert code == 130 and "do not repeat it" in " ".join(err.split()), err
    assert '"unknown"' in rows(home, "SELECT detail FROM events WHERE kind = 'write-did'")[0][0]

    clear = cli.obd_generic.clear_codes

    def stopped(*args, **kwargs):
        clear(*args, **kwargs)
        raise KeyboardInterrupt

    with car(generic=FakeCar(stored=["P0171"], obd=STANDING)) as (_elm, port), \
            mock.patch.object(cli.obd_generic, "clear_codes", stopped):
        code, _out, err = run("dtc", "--clear", "--force", "--port", port, home=home)
    assert code == 130 and "Do not send it again" in " ".join(err.split()), err


def test_what_clearing_erases_is_saved_first():
    home = tempfile.mkdtemp()
    clear = ("dtc", "--clear", "--force", "--port")
    with car(generic=FakeCar(stored=["P0171"], obd=STANDING)) as (elm, port):
        code, data, _err = run_json(*clear, port, home=home)
        assert code == 0 and data["clear"]["before"]["freeze"], data
        events = [json.loads(row[0])["detail"] for row in rows(
            home, "SELECT detail FROM events WHERE kind = 'clear-codes'")]
        assert [event["status"] for event in events] == ["previewed", "ok"], events
        assert events[0]["codes"]["stored"][0]["code"] == "P0171" and events[0]["readiness"]
        assert rows(home, "SELECT vin FROM sessions") == [(FAKE_VIN,)]
        assert set(rows(home, "SELECT vin FROM dtcs")) == {(FAKE_VIN,)}

        elm.sent.clear()
        blocked = Path(tempfile.mkdtemp()) / "file"
        blocked.write_text("")
        code, data, _err = run_json(*clear, port, "--db", str(blocked / "x.db"))
        assert code == 3 and data["clear"]["status"] == "not_saved", data
        assert "04" not in elm.sent, elm.sent
        assert run(*clear, port, "--no-log")[0] == 0 and "04" in elm.sent


def test_vin_is_whole_everywhere_and_history_still_works():
    home = tempfile.mkdtemp()
    with car(generic=FakeCar()) as (_elm, port):
        assert run_json("vin", "--port", port, home=home)[:2] == (0, {"vin": FAKE_VIN})
        assert run_json("info", "--port", port)[1]["vin"] == FAKE_VIN
        assert run_json("scan", "--port", port, home=home)[1]["vin"] == FAKE_VIN
    assert rows(home, "SELECT vin FROM vehicles") == [(FAKE_VIN,)]
    with contextlib.closing(sqlite3.connect(Path(home) / "pacifica.db")) as conn:
        conn.execute("UPDATE sessions SET vin = ? WHERE id = 1", (b"C4\xff",))  # old versions
        conn.commit()
    code, out, _err = run("history", home=home)
    assert code == 0 and "scan" in out, out


def test_vin_falls_back_to_the_modules():
    with car([FakeModule("742")], FakeCar(vin=None)) as (_elm, port):
        assert run_json("vin", "--port", port)[:2] == (0, {"vin": FAKE_VIN})


def test_freeze_shows_the_snapshot_values():
    with car(generic=FakeCar(stored=["P0171"])) as (_elm, port):
        code, data, _err = run_json("freeze", "--port", port)
    assert code == 0 and data["dtc"] == "P0171"
    assert {p["name"]: p["value"] for p in data["params"]} == {
        "Engine RPM": 1726, "Coolant temp": 83}


def test_watch_validates_before_it_starts():
    with car(generic=FakeCar()) as (elm, port):
        missing = os.path.join(tempfile.mkdtemp(), "no", "x.csv")
        assert run("watch", "--csv", missing, "--port", port)[0] == 2
        assert run("watch", "--interval", "-1", "--port", port)[0] == 2
        assert run("watch", "--pids", "CLEAR_DTC", "--port", port)[0] == 2
        assert elm.sent == []  # none of these needed the car
        sleep = time.sleep

        def stop_polling(seconds):  # python-OBD sleeps too, while it connects
            if seconds == 0.123:
                raise KeyboardInterrupt
            sleep(seconds)

        with mock.patch.object(cli.time, "sleep", side_effect=stop_polling):
            poll = ("watch", "--interval", "0.123", "--json", "--port", port)
            code, out, err = run(*poll)
            assert code == 0 and "Skipping" not in err, err  # the defaults are all fine
            assert "ELM_VOLTAGE" in json.loads(out)["values"]
            code, out, err = run(*poll, "--pids", "rpm,SPED")
            assert list(json.loads(out)["values"]) == ["RPM"] and "SPED" in err, err


# --------------------------------------------------------------------------- #
# module reads
# --------------------------------------------------------------------------- #
def test_dtc_all_reads_modules_that_do_not_answer_at_plus_8():
    home = tempfile.mkdtemp()
    modules = [FakeModule("742", dtcs=[("B1234", 0x11, 0x09), ("U0100", 0, 0x08),
                                       ("C0001", 0, 0x20), ("P0300", 0, 0x50)]),
               FakeModule("7E0", dtcs=[("P0300", 0, 0x09)])]
    with car(modules) as (_elm, port):
        code, data, _err = run_json("dtc-all", "--start", "740", "--end", "7E1", "--port", port,
                                    "--timeout-ms", "1", home=home)
        assert code == 0 and data["incomplete"] is False, data
        assert {m["request_id"]: m["response_id"] for m in data["modules"]} == {
            "742": "4C2", "7E0": "7E8"}
        assert data["total_dtcs"] == 3  # history and never-tested are kept, not counted
        assert len(data["modules"][0]["dtcs"]) == 4
        code, out, _err = run("dtc-all", "--module", "742", "--port", port)
        assert code == 0 and "B1234" in out and "2 DTC(s)" in out, out
        assert "C0001" in out.split("not counted")[1] and "P0300" not in out, out
        assert "P0300" in run("dtc-all", "--module", "742", "--all", "--port", port)[1]
    assert rows(home, "SELECT module, status FROM dtc_reads") == [("742", "ok"), ("7E0", "ok")]


def test_refused_and_silent_modules_are_not_clean():
    refusing = FakeModule("7E0", replies={"1902FF": "7F1922"})
    with car([refusing]) as (_elm, port):
        code, data, _err = run_json("dtc-all", "--module", "7E0", "--port", port)
        assert code == 3 and data["total_dtcs"] is None and data["incomplete"] is True, data
        code, out, _err = run("dtc-all", "--module", "7E0", "--port", port)
        assert "not read" in out and "none" not in out, out
        code, data, err = run_json("dtc-all", "--module", "7E1", "--port", port)
        assert code == 1 and data["modules"][0]["status"] == "no_response", data
        assert "No module answered" in err
        assert run("modules", "--start", "701", "--end", "702", "--port", port)[0] == 1
        code, data, _err = run_json("read-did", "F190", "FD01", "--module", "7E0", "--port", port)
        assert code == 3 and [d["status"] for d in data["dids"]] == ["ok", "negative"], data


def test_an_unplugged_adapter_is_an_error_not_an_empty_scan():
    with mock.patch.object(cli, "open_elm") as opened:
        fake = FakeElm([FakeModule("7E0")], fail_after=9)
        opened.return_value.__enter__.return_value = fake
        for command in ("dtc-all", "modules", "module-info"):
            fake.sent.clear()
            code, out, err = run("--json", command, "--start", "7E0", "--end", "7E3")
            assert code == 2 and out == "" and "disconnected" in err, (command, code, out, err)


def test_monitor_hears_a_module_outside_plus_8():
    home = tempfile.mkdtemp()
    modules = [FakeModule("742", dids={0xFD01: "0102"})]
    with car(modules) as (_elm, port), \
            mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt):
        for target in (["--module", "742"], ["--start", "741", "--end", "743"]):
            code, out, _err = run("monitor", *target, "--did", "FD01", "F190", "--json",
                                  "--port", port, home=home)
            assert code == 0, target
            values = json.loads(out)["values"]
            assert [(v["did"], v["status"], v["num"]) for v in values] == [
                ("FD01", "ok", 0x0102), ("F190", "ok", None)], values
    stamps = rows(home, "SELECT ts, COUNT(*) FROM samples GROUP BY ts")
    assert [count for _ts, count in stamps] == [2, 2], stamps  # one time per cycle


def test_modules_only_probes_with_reads():
    module = FakeModule("7E0")
    with car([module]) as (elm, port):
        for session in ("1002", "1082", "14FFFFFF", "1101", "2EF19001"):
            code, _out, err = run("modules", "--session", session, "--confirm", "--port", port)
            assert code == 2 and "refused" in err, (session, code)
        assert elm.sent == []
        code, data, _err = run_json("modules", "--start", "7E0", "--end", "7E1", "--identify",
                                    "--port", port)
        assert code == 0 and data["modules"][0]["vin"] == FAKE_VIN, data


def test_capture_and_a_vin_that_does_not_match():
    home = tempfile.mkdtemp()
    span = ("--start", "742", "--end", "743")
    with car([FakeModule("742", dtcs=[("B1234", 0, 0x09)])]) as (_elm, port):
        code, data, _err = run_json("capture", *span, "--port", port, home=home)
        assert code == 0 and data["vin"] == FAKE_VIN and data["dtcs"][0]["status"] == "ok"
        assert rows(home, "SELECT DISTINCT vin FROM dtcs") == [(FAKE_VIN,)]
        for command in ("capture", "module-info", "dump"):
            other = tempfile.mkdtemp()
            code, _out, err = run(command, *span, "--vin", OTHER_VIN, "--port", port,
                                  *(["--no-generic"] if command == "dump" else []), home=other)
            assert code == 2 and FAKE_VIN in err, (command, code, err)
            assert rows(other, "SELECT vin FROM vehicles") == [], command
            assert rows(other, "SELECT vin FROM sessions") == [(None,)], command
        code, data, _err = run_json("capture", *span, "--vin", OTHER_VIN,
                                    "--allow-vin-mismatch", "--port", port)
        assert code == 0 and data["vin"] == OTHER_VIN


def test_dump_covers_both_passes_and_checks_options_first():
    out_dir = Path(tempfile.mkdtemp()) / "report"
    span = ("--start", "742", "--end", "743", "--bus", "can-c")
    with car([FakeModule("742", dtcs=[("B1234", 0, 0x09)])], FakeCar(stored=["P0171"])) \
            as (elm, port):
        for bad in (["--formats", "pdf"], ["--out", __file__ + "/x"],
                    ["--no-generic", "--no-uds"]):
            assert run("dump", *bad, "--port", port)[0] == 2, bad
        assert elm.sent == []
        code, data, _err = run_json("dump", *span, "--out", out_dir, "--formats", "json,html",
                                    "--port", port)
    assert code == 0 and data["totals"]["dtcs"] == 2, data
    dump = json.loads((out_dir / "vehicle.json").read_text())
    assert dump["vehicle"]["vin"] == FAKE_VIN and dump["adapter"]["voltage"] == "12.4 volt"
    assert dump["generic"]["live"]["RPM"] and dump["modules"][0]["dtc_status"] == "ok"


# --------------------------------------------------------------------------- #
# unlock, write, routine
# --------------------------------------------------------------------------- #
def _provider(key: int = 0xABCD) -> str:
    path = Path(tempfile.mkdtemp()) / "provider.py"
    path.write_text(f"def key_for(seed, **ctx):\n    return {key}\n")
    return str(path)


def test_unlock_and_write_share_one_session():
    module = FakeModule("742", dids={0xF1A0: "00"})
    home = tempfile.mkdtemp()
    with car([module]) as (_elm, port):
        code, data, err = run_json(
            "write-did", "--module", "742", "--did", "F1A0", "--data", "01", "--confirm",
            "--unlock", "--provider", _provider(), "--port", port, home=home)
        assert code == 0 and data["status"] == "ok" and data["unlock"]["unlocked"], data
        assert data["current"] == "00" and data["request"] == "2EF1A001", data
        saved = [json.loads(row[0])["detail"] for row in rows(
            home, "SELECT detail FROM events WHERE kind = 'write-preview'")]
        assert saved[0]["current"] == "00", saved  # the way back is on record
        assert module.written == {0xF1A0: "01"}
        assert module.received == ["1003", "2701", "2702ABCD", "22F1A0", "22F1A0",
                                   "2EF1A001"], module.received
        assert "not been verified on a vehicle" in " ".join(err.split()), err
        module.received.clear()
        code, data, _err = run_json(
            "routine", "--module", "742", "--rid", "0203", "--confirm", "--unlock",
            "--provider", _provider(), "--port", port)
        assert code == 0 and faults(module, "31") == ["31010203"], data
        assert len(faults(module, "2701")) == 1


def test_a_refused_write_or_key_fails_in_both_modes():
    module = FakeModule("742", dids={0xF1A0: "00"})
    write = ("write-did", "--module", "742", "--did", "F1A0", "--data", "01", "--confirm")
    with car([module]) as (_elm, port):
        for mode in ([], ["--json"]):
            code, out, _err = run(*write, *mode, "--port", port)
            assert code == 3 and "security access denied" in out, out
            code, out, _err = run("security", "--module", "742", "--unlock", "--confirm",
                                  "--provider", _provider(0x1111), *mode, "--port", port)
            assert code == 3 and "rejected" in out and "invalid key" in out, out
        module.received.clear()
        code, data, _err = run_json(*write, "--unlock", "--provider", _provider(0x1111),
                                    "--port", port)
        assert code == 3 and data["status"] == "not_sent" and not data["unlock"]["unlocked"]
        assert faults(module, "2E") == [] and module.written == {}


def test_an_adapter_lost_after_a_write_leaves_the_outcome_unknown():  # SAFE-12
    module = FakeModule("742", replies={"2EF1A001": "6EF1A0"}, dids={0xF1A0: "00"})
    home = tempfile.mkdtemp()
    with car([module]) as (elm, port):
        real = Elm327.cmd

        def cmd(self, command, *args, **kwargs):
            reply = real(self, command, *args, **kwargs)
            if command.startswith("2E"):
                raise Elm327Error("serial read failed")
            return reply

        with mock.patch.object(Elm327, "cmd", cmd):
            code, _out, err = run("write-did", "--module", "742", "--did", "F1A0", "--data", "01",
                                  "--confirm", "--port", port, home=home)
    assert code == 2 and "do not repeat it" in " ".join(err.split()), (code, err)
    assert faults(module, "2E") == ["2EF1A001"], module.received
    saved = [detail for (detail,) in rows(home, "SELECT detail FROM events")
             if detail and '"unknown"' in detail]
    assert saved, "the event log does not say the outcome is unknown"


def test_a_write_needs_a_known_and_unchanged_current_value():
    write = ("write-did", "--module", "742", "--did", "F1A0", "--data", "01", "--confirm")
    unreadable = FakeModule("742", replies={"2EF1A001": "6EF1A0"})
    with car([unreadable]) as (_elm, port):
        code, _out, err = run(*write, "--port", port)
        assert code == 2 and "refusing a blind write" in " ".join(err.split()), err
        readable = unreadable
        readable.dids[0xF1A0] = "00"  # but now it cannot be saved
        blocked = Path(tempfile.mkdtemp()) / "file"
        blocked.write_text("")
        code, _out, err = run(*write, "--port", port, "--db", blocked / "x.db")
        assert code == 2 and "could not be saved" in " ".join(err.split()), err
        code, _out, err = run(*write[:-2], "0" * 9000, "--confirm", "--port", port)
        assert code == 2 and "data bytes fit" in " ".join(err.split()), err
    assert faults(unreadable, "2E") == [], unreadable.received

    class Drifting(FakeModule):
        def answer(self, request, now):
            if request == "22F1A0":
                self.dids[0xF1A0] = "%02X" % (int(self.dids[0xF1A0], 16) + 1)
            return super().answer(request, now)

    drifting = Drifting("742", replies={"2EF1A001": "6EF1A0"}, dids={0xF1A0: "00"})
    with car([drifting]) as (_elm, port):
        code, data, _err = run_json(*write, "--port", port)
    assert code == 3 and data["status"] == "confirm_stale" and data["sent"] is False, data
    assert faults(drifting, "2E") == [], drifting.received


def test_a_person_types_the_module_after_seeing_the_current_value():
    for answer, code, sent in ((b"742\n", 0, True), (b"yes\n", 2, False)):
        module = FakeModule("742", replies={"2EF1A001": "6EF1A0"}, dids={0xF1A0: "55"})
        port, stop = serve_pty(FakeElm([module], clock=time.monotonic))
        master, slave = pty.openpty()
        try:
            process = _spawn("write-did", "--module", "742", "--did", "F1A0", "--data", "01",
                             "--port", port, stdin=slave, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
            _wait_for(lambda module=module: "22F1A0" in module.received)
            time.sleep(0.5)
            assert not faults(module, "2E"), "sent before it was confirmed"
            os.write(master, answer)
            out, err = process.communicate(timeout=20)
        finally:
            stop()
            os.close(master)
            os.close(slave)
        assert process.returncode == code, (out, err)
        assert b"current value: 55" in out and b"will send: 2EF1A001" in out, out
        assert bool(faults(module, "2E")) is sent, module.received


def test_a_partial_code_list_is_shown_as_partial():  # SAFE-3
    codes = {"stored": [{"code": "P0301", "description": "x"}], "pending": [], "permanent": None,
             "read": {"stored": "no_response", "pending": "ok", "permanent": "negative"}}
    out = io.StringIO()
    with mock.patch.object(cli, "console", Console(file=out)):
        cli._render_codes(codes, "stored", "Stored codes")
    assert "P0301" in out.getvalue() and "may be more" in out.getvalue(), out.getvalue()


def test_state_changes_need_confirmation_and_one_known_module():
    module = FakeModule("742")
    write = ("write-did", "--did", "F1A0", "--data", "01", "--port")
    with car([module, FakeModule("7E0")]) as (elm, port):
        assert run(*write, port, "--module", "742")[0] == 2
        assert run(*write, port, "--module", "742", "--conf")[0] == 2  # no abbreviations
        assert run(*write, port, "--module", "742", "--confirm", "--data", "0")[0] == 2
        # Nobody can answer a prompt here, so --unlock alone is not enough.
        assert run("security", "--module", "742", "--unlock", "--provider", _provider(),
                   "--port", port)[0] == 2
        assert run("security", "--module", "742", "--level", "2", "--port", port)[0] == 2
        assert elm.sent == []
        code, _out, err = run(*write, port, "--module", "7DF", "--confirm")
        assert code == 2 and "refusing" in err, err
        assert elm.bus_log == []


def test_a_seed_read_sends_no_key():
    module = FakeModule("742")
    with car([module]) as (elm, port):
        code, data, _err = run_json("security", "--module", "742", "--port", port)
        assert code == 0 and data["status"] == "no_key_provider" and data["seed"] == "1234", data
        assert module.received == ["1003", "2701"], module.received
        assert not [c for c in elm.sent if c.startswith("ATFC") and c != "ATFCSM0"], elm.sent


# --------------------------------------------------------------------------- #
# raw
# --------------------------------------------------------------------------- #
def test_raw_header_cannot_smuggle_or_miss_its_target():
    modules = [FakeModule("742"), FakeModule("7E0")]
    with car(modules) as (elm, port):
        for bad in (["--header", "7E0\r14FFFFFF"], ["--header", "XYZ"], ["--protocol", "6\r04"]):
            assert run("raw", "0100", *bad, "--port", port)[0] == 2, bad
        assert elm.sent == []
        assert run("raw", "14FFFFFF", "--header", "0x7E0", "--force", "--port", port)[0] == 0
        assert elm.bus_log == [("7E0", "14FFFFFF")], elm.bus_log
        code, data, _err = run_json("raw", "22 F1 87", "--header", "742", "--headers",
                                    "--port", port)
        assert code == 0 and data["results"][0]["response"] == ["4C2 03 7F 22 31"], data
    with car(modules, reject=("ATSH",)) as (elm, port):
        assert run("raw", "14FFFFFF", "--header", "7E0", "--force", "--port", port)[0] == 2
        assert elm.bus_log == []  # it would have gone to every module


# --------------------------------------------------------------------------- #
# arguments, logging, history
# --------------------------------------------------------------------------- #
def test_global_options_work_on_both_sides():
    parser = cli.build_parser()
    for argv in (["--port", "/dev/x", "--baud", "9600", "--db", "d", "--no-log", "vin"],
                 ["vin", "--port", "/dev/x", "--baud", "9600", "--db", "d", "--no-log"]):
        args = parser.parse_args(argv)
        assert (args.port, args.baud, args.db, args.no_log) == ("/dev/x", 9600, "d", True), argv
        assert args.timeout == 1.0
    args = parser.parse_args(["--port", "/dev/x", "web", "--port", "9000", "--read-only"])
    assert (args.port, args.web_port) == ("/dev/x", 9000)
    assert parser.parse_args(["web", "--serial-port", "/dev/y"]).port == "/dev/y"
    for bad in (["--baud", "-5", "ports"], ["--timeout", "0", "ports"],
                ["web", "--read-only", "--allow-writes"], ["modules", "--vin", "foo"],
                ["security", "--module", "742", "--variant", "zz"]):
        assert run(*bad)[0] == 2, bad


def test_help_documents_the_exit_codes():
    for argv in (["--help"], ["dtc", "--help"]):
        code, out, _err = run(*argv)
        assert code == 0 and "exit codes:" in out and re.search(r"^  130 ", out, re.M), argv


def test_the_web_token_is_never_logged():
    home = tempfile.mkdtemp()
    with mock.patch("pacifica_obd.web.__main__.run_server") as server:
        assert run("web", "--token", "HUNTER2SECRET", home=home)[0] == 0
    assert server.call_args.kwargs["token"] == "HUNTER2SECRET"
    files = [path for path in Path(home).rglob("*") if path.is_file()]
    assert files
    for path in files:
        assert b"HUNTER2SECRET" not in path.read_bytes(), path


def test_storage_and_port_options_reach_the_web_and_tui():
    options = ("--no-log", "--db", "/x/other.db", "--port", "/dev/x")
    wanted = {"no_log": True, "db": "/x/other.db"}
    for target, command, port in (
            ("pacifica_obd.web.__main__.run_server", "web", {"serial_port": "/dev/x",
                                                              "port": 8765}),
            ("pacifica_obd.tui.run", "tui", {"port": "/dev/x"})):
        home = tempfile.mkdtemp()
        with mock.patch(target, autospec=True) as launched:  # autospec: they must accept them
            assert run(*options, command, home=home)[0] == 0
        kwargs = launched.call_args.kwargs
        assert {**kwargs, **wanted, **port} == kwargs, (command, kwargs)
        assert os.listdir(home) == [], command


def test_show_history_and_vehicles_say_when_there_is_nothing():
    for argv in (["show", "--vin", FAKE_VIN], ["history"], ["vehicles"]):
        code, out, err = run(*argv)
        assert code == 1 and out == "" and "No local database" in err, (argv, code, out, err)
    home = tempfile.mkdtemp()
    with car(generic=FakeCar(stored=["P0171"])) as (_elm, port):
        run("scan", "--port", port, home=home)
    code, _out, err = run("show", "--vin", OTHER_VIN, home=home)
    assert code == 1 and "No records" in err, err
    code, out, _err = run("show", "--vin", FAKE_VIN, home=home)
    assert code == 0 and "P0171" in out, out


def test_sweep_json_stays_pure_and_a_missing_preset_fails():
    with car([FakeModule("7E7")]) as (_elm, port):
        path = os.path.join(tempfile.mkdtemp(), "p.json")
        code, data, err = run_json("did-sweep", "--module", "7E7", "--start", "F190", "--end",
                                   "F191", "--save-preset", path, "--port", port)
    assert code == 3 and data["saved_preset"] is None and "Not saving" in err, (code, data)


# --------------------------------------------------------------------------- #
# a person at a terminal (separate process)
# --------------------------------------------------------------------------- #
def _spawn(*argv, **kwargs):
    env = {**os.environ, "PACIFICA_OBD_HOME": tempfile.mkdtemp(), "COLUMNS": "200"}
    return subprocess.Popen([sys.executable, "-c", "from pacifica_obd import main; main()",
                             *map(str, argv)], env=env, **kwargs)


def _wait_for(condition, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_ctrl_c_keeps_what_was_read():
    out_dir = tempfile.mkdtemp()
    module = FakeModule("701", dtcs=[("B1234", 0, 0x09)])
    with car([module]) as (elm, port):
        for command, extra in (("capture", []),
                               ("dump", ["--no-generic", "--formats", "json", "--out", out_dir])):
            elm.sent.clear()
            process = _spawn("--json", command, "--port", port, *extra,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            _wait_for(lambda: "ATSH 705" in elm.sent)
            process.send_signal(signal.SIGINT)
            out, err = process.communicate(timeout=20)
            assert process.returncode == 130 and "Traceback" not in err, (command, err)
            data = json.loads(out)
            assert data["aborted"] == "cancelled", data
    assert json.loads((Path(out_dir) / "vehicle.json").read_text())["modules"][0]["dtcs"]


def test_a_person_reviews_the_key_and_one_seed_is_used():
    for answer, code, sent in ((b"send\n", 0, True), (b"no\n", 2, False)):
        module = FakeModule("742", dids={0xF1A0: "00"})
        elm = FakeElm([module], clock=time.monotonic)  # the session really can lapse
        port, stop = serve_pty(elm)
        master, slave = pty.openpty()
        try:
            process = _spawn("write-did", "--module", "742", "--did", "F1A0", "--data", "01",
                             "--confirm", "--unlock", "--provider", _provider(), "--port", port,
                             stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _wait_for(lambda module=module: "2701" in module.received)
            time.sleep(5.5 if sent else 0.5)  # longer than the 5 s session timeout
            assert not faults(module, "2702"), "the key went out before it was confirmed"
            os.write(master, answer)
            out, err = process.communicate(timeout=20)
        finally:
            stop()
            os.close(master)
            os.close(slave)
        assert process.returncode == code, (out, err)
        assert b"2702ABCD" in out, out  # shown before it is sent
        assert faults(module, "2701") == ["2701"] and faults(module, "10") == ["1003"]
        assert bool(module.written) is sent, module.received


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all CLI command checks passed")
