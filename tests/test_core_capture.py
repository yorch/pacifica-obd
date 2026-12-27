"""Snapshot, storage and report: failed reads stay failed all the way to the page.

    uv run python tests/test_core_capture.py
"""
from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import threading
from pathlib import Path

from fake_elm import FAKE_VIN, FakeElm, FakeModule
from pacifica_obd import capture, report
from pacifica_obd.obd_generic import unread_codes
from pacifica_obd.store import Store

OTHER_VIN = "2C4TESTPAC2F2CA32"
MISFIRE = ("P0300", 0x00, 0x09)


def bench_modules():
    """7E0 is fine, 744 refuses, 788 exists on both buses, 747 never sends codes."""
    return [
        FakeModule("7E0", dtcs=[MISFIRE, ("U0100", 0x00, 0x50), ("B1A00", 0, 0x20)]),
        FakeModule("744", replies={"1902FF": "7F1922"}),
        FakeModule("747", replies={"1902FF": None}),
        FakeModule("788", dids={0xF187: b"PART-C".hex()}, dtcs=[("C0035", 0, 0x09)]),
        FakeModule("788", bus="can-ihs", dids={0xF187: b"PART-IHS".hex()}),
    ]


def temp_store() -> Store:
    folder = Path(tempfile.mkdtemp())
    return Store(folder / "t.db", folder / "t.jsonl")


def full_capture(store=None, modules=None, **kwargs):
    session = store.start_session("capture") if store else None
    elm = FakeElm(modules if modules is not None else bench_modules(),
                  fail_after=kwargs.pop("fail_after", None))
    options = {"bus": "both", "start": 0x740, "end": 0x7FF, "store": store,
               "session_id": session, **kwargs}
    return capture.capture_snapshot(elm, **options), session


def test_modules_are_joined_by_bus_and_id():
    snapshot, _ = full_capture()
    dump = capture.assemble_dump(snapshot=snapshot)
    parts = {(m["bus"], m["request_id"]): m for m in dump["modules"]}
    assert len(parts) == 5, sorted(parts)
    c, ihs = parts["can-c", "788"], parts["can-ihs", "788"]
    assert c["identification"]["F187"]["ascii"] == "PART-C"
    assert ihs["identification"]["F187"]["ascii"] == "PART-IHS"
    assert len(c["dtcs"]) == 1 and ihs["dtcs"] == [] and ihs["dtc_status"] == "ok"
    assert dump["vehicle"]["vin"] == FAKE_VIN and dump["vehicle"]["make"] == "Chrysler"
    assert dump["totals"]["dtcs"] == 2, ("untested/past codes were counted", dump["totals"])
    assert dump["totals"]["unread_modules"] == 2, dump["totals"]
    empty = capture.assemble_dump()
    assert empty["totals"]["dtcs"] is None and empty["generic"]["dtcs"]["stored"] is None


def test_the_report_tells_not_read_from_none():
    snapshot, _ = full_capture()
    page = report.dump_to_html(capture.assemble_dump(snapshot=snapshot))
    assert page.count("No trouble codes.") == 1, "only the module that was read and clean"
    assert "the module refused the request (conditions not correct)" in page
    assert "Modules not read" in page and "codes not read" in page
    assert ">None.<" not in page, "generic codes were never read in this dump"
    assert "Past codes, not active now" in page
    generic = {"dtcs": {**unread_codes(), "stored": [], "read": {"stored": "ok",
                                                              "pending": "no_response"}}}
    page = report.dump_to_html(capture.assemble_dump(generic=generic))
    assert page.count(">None.<") == 1 and "Not read (no answer)" in page


def test_a_stored_session_rebuilds_the_same_dump():
    store = temp_store()
    snapshot, session = full_capture(store)
    store.add_generic_codes(session, None, {
        "stored": [{"code": "P0300"}], "pending": [], "permanent": None,
        "read": {"stored": "ok", "pending": "ok", "permanent": "not_supported"}})
    store.finish_session(session)
    live = capture.assemble_dump(snapshot=snapshot)
    again = capture.dump_from_session(store, session)

    def shape(dump):
        return [(m["bus"], m["request_id"], m["dtc_status"],
                 [(d["code"], d["state"]) for d in m["dtcs"]], m["identification"])
                for m in dump["modules"]]

    assert shape(again) == shape(live)
    assert again["vehicle"]["vin"] == FAKE_VIN
    codes = again["generic"]["dtcs"]
    assert codes["stored"][0]["code"] == "P0300" and codes["pending"] == []
    assert codes["permanent"] is None and codes["read"]["permanent"] == "not_supported"
    assert codes["total"] == 1 and capture.dump_from_session(store, 999) is None
    # a module read twice shows its latest state only
    store.add_dtcs(session, None, "can-c", "7E0", [], None, read_status="ok")
    engine = next(m for m in capture.dump_from_session(store, session)["modules"]
                  if m["request_id"] == "7E0")
    assert engine["dtcs"] == [] and engine["dtc_status"] == "ok", engine


def test_an_adapter_failure_keeps_what_was_read():
    snapshot, _ = full_capture(fail_after=190)
    assert "disconnected" in snapshot["aborted"] and snapshot["modules"], snapshot
    stop = threading.Event()
    stop.set()
    snapshot, _ = full_capture(cancel=stop)
    assert snapshot["cancelled"] and snapshot["aborted"] == "cancelled"
    scan = capture.scan_codes(FakeElm([]), start=0x7E0, end=0x7E1)
    assert scan["total_dtcs"] is None and scan["incomplete"], "nothing answered is not 0 codes"


def test_the_cars_own_vin_beats_an_assumed_one():
    store = temp_store()
    snapshot, session = full_capture(store, assumed_vin=OTHER_VIN)
    assert snapshot["vin"] == FAKE_VIN
    assert {r["vin"] for r in store.session_rows(session, "dtcs")} == {FAKE_VIN}
    snapshot, session = full_capture(store, vin=OTHER_VIN)
    assert snapshot["vin_mismatch"]["reported"] == FAKE_VIN and snapshot["vin"] is None
    assert "different VIN" in snapshot["aborted"] and FAKE_VIN not in snapshot["aborted"]
    assert {r["vin"] for r in store.session_rows(session, "readings")} == {None}
    snapshot, session = full_capture(store, vin=OTHER_VIN, allow_vin_mismatch=True)
    assert snapshot["vin"] == OTHER_VIN and snapshot["aborted"] is None
    assert len(snapshot["modules"]) == 5


def test_the_uds_vin_is_found_behind_a_session():
    elm = FakeElm([FakeModule("742", needs_session=True)])
    assert capture.read_uds_vin(elm) == FAKE_VIN
    assert capture.read_uds_vin(FakeElm([])) is None


def test_sessions_know_whether_they_read_codes():
    store = temp_store()
    _snapshot, read = full_capture(store)
    failed = store.start_session("dtc-all")
    store.add_dtcs(failed, None, "can-c", "7E0", [], None, read_status="no_response")
    sampled = store.start_session("web")
    store.add_samples(sampled, None, [
        {"bus": "can-c", "module": "7E7", "did": "F2%02X" % i, "value_num": i}
        for i in range(200)])
    rows = {row["id"]: row for row in store.sessions()}
    assert rows[read]["read_codes"] is True and rows[failed]["read_codes"] is False, rows
    assert rows[sampled]["sample_count"] == 200 and rows[sampled]["read_codes"] is False
    assert store.latest_session_with_codes()["id"] == read
    assert store.latest_session_with_codes("NOPE") is None
    stamps = {r["ts"] for r in store.query("SELECT ts FROM samples")}
    assert len(stamps) == 1 and "." in stamps.pop(), "one cycle, one millisecond timestamp"
    try:
        store.query("DELETE FROM samples")
    except ValueError:
        pass
    else:
        raise AssertionError("query() ran a write")


def test_files_are_private():
    previous = os.umask(0o022)
    old_home = os.environ.get("PACIFICA_OBD_HOME")
    try:
        home = Path(tempfile.mkdtemp()) / "data"
        home.mkdir(mode=0o755)
        (home / "events.jsonl").write_text("")
        os.environ["PACIFICA_OBD_HOME"] = str(home)
        store = Store()
        store.event(store.start_session("x"), "note")
        store.close()
        out = home / "report"
        report.write_dump(capture.assemble_dump(), out, "json,html")
        for path in (home, out):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
        for path in (home / "pacifica.db", home / "events.jsonl", *out.iterdir()):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    finally:
        os.umask(previous)
        if old_home is None:
            del os.environ["PACIFICA_OBD_HOME"]
        else:
            os.environ["PACIFICA_OBD_HOME"] = old_home


def test_logging_never_fails_a_command():
    store = temp_store()
    session = store.start_session("x", {"a": object()}, port="/dev/tty\udcff")
    assert session is not None
    for value in (2 ** 70, "\udcff", object(), b"x"):
        store.add_sample(session, None, "can-c", "7E0", "F190", "n", value, None)
        store.add_reading(session, None, "can-c", "7E0", "F190", value, None, None, "ok")
        store.event(session, "k", "n", {"v": value})
    store.add_samples(session, None, [{"bus": "can-c", "module": "7E7", "did": "F200",
                                       "value_num": value} for value in (1, object(), 2)])
    kept = store.query("SELECT value_num FROM samples WHERE did = 'F200' ORDER BY id")
    assert [row["value_num"] for row in kept] == [1.0, None, 2.0], kept
    store.upsert_vehicle(b"1C4TESTPAC1F1CA21")
    assert store.vehicles() == [], "a bytes VIN would be a second, unreadable vehicle"
    store.event(session, "still", "works")
    assert store.query("SELECT 1 AS x FROM events WHERE kind = 'still'") == [{"x": 1}]


def test_an_older_database_still_opens():
    folder = Path(tempfile.mkdtemp())
    conn = sqlite3.connect(folder / "old.db")
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT,"
        " command TEXT, args TEXT, port TEXT, vin TEXT, status TEXT);"
        "CREATE TABLE dtcs (id INTEGER PRIMARY KEY, session_id INTEGER, ts TEXT, vin TEXT,"
        " bus TEXT, module TEXT, code TEXT, failure_type TEXT, status TEXT, flags TEXT, raw TEXT);"
        "INSERT INTO sessions VALUES (1, '2024-01-01T00:00:00+00:00', NULL, 'capture', NULL,"
        " NULL, NULL, 'ok');"
        "INSERT INTO dtcs VALUES (1, 1, '2024-01-01T00:00:01+00:00', NULL, 'can-c', '7E0',"
        " 'P0300', '00', '09', '[]', NULL);")
    conn.close()
    store = Store(folder / "old.db", folder / "old.jsonl")
    assert store.session(1)["read_codes"] is True
    assert store.session_rows(1, "dtcs")[0]["state"] == "active"
    dump = capture.dump_from_session(store, 1)
    assert dump["modules"][0]["dtc_status"] == "ok" and dump["totals"]["dtcs"] == 1, dump


def test_an_unfinished_session_rebuilds_as_a_partial_report():
    folder = Path(tempfile.mkdtemp())
    store = Store(folder / "s.db", folder / "s.jsonl")
    for status, partial in (("ok", False), ("error", True), ("exit 3", True),
                            ("interrupted", True), ("cancelled", True)):
        session = store.start_session("capture", {})
        store.finish_session(session, status)
        assert bool(capture.dump_from_session(store, session)["aborted"]) is partial, status


def test_an_unknown_ai_price_is_not_stored_as_free():
    folder = Path(tempfile.mkdtemp())
    store = Store(folder / "s.db", folder / "s.jsonl")
    store.ai_record_usage("custom", "model", 10, 5, None)
    store.ai_record_usage("local", "model", 10, 5, 0.0)
    costs = [row["cost_est"] for row in store.query("SELECT cost_est FROM ai_usage ORDER BY id")]
    assert costs == [None, 0.0], costs


def test_formats_are_checked_before_work():
    assert report.check_formats("JSON, html,") == ["json", "html"]
    for bad in ("pdf", "json,pdf", "", []):
        try:
            report.check_formats(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all capture, store and report checks passed")
