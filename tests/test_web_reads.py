"""What a read reports when things go wrong, and what is stored about it.

    uv run --extra web python tests/test_web_reads.py

The rule behind all of it: a read that failed must never look like a healthy car, in
the response, in the stored session, in a report, or in a comparison.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover
    print("the [web] extra is required: uv run --extra web python tests/test_web_reads.py")
    raise SystemExit(2)

from pacifica_obd.adapter import AdapterError  # noqa: E402
from pacifica_obd.elm import Elm327Error  # noqa: E402
from pacifica_obd.web import reports  # noqa: E402
from pacifica_obd.web.app import create_app  # noqa: E402
from pacifica_obd.web.bus import FAKE_VIN  # noqa: E402
from pacifica_obd.web.settings import Settings  # noqa: E402


def run_async(fn):
    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    app = create_app(Settings(demo=True))

    async def wrapper():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                               headers={"X-Pacifica-Request": "1"}) as client:
            try:
                return await fn(app, client)
            finally:
                app.state.worker.stop()

    return asyncio.run(wrapper())


async def post(client, path, body=None, status=200):
    response = await client.post(path, json=body or {})
    assert response.status_code == status, (path, response.status_code, response.text[:300])
    return response.json()


async def newest_session(client):
    return (await client.get("/api/db/sessions?limit=1")).json()["rows"][0]


def test_the_demo_tells_one_story_on_every_screen():
    async def body(app, client):
        assert (await client.get("/api/health")).json()["demo"] is True
        assert (await client.get("/api/status")).json()["demo"] is True
        discovery = await post(client, "/api/uds/modules", {"bus": "both"})
        found = {(m["bus"], m["request_id"]) for m in discovery["modules"]}
        assert ("can-c", "75A") in found and ("can-ihs", "783") in found, found
        assert discovery["cancelled"] is False and all(m["name"] for m in discovery["modules"])

        dtcs = await post(client, "/api/uds/dtc-all", {"bus": "both"})
        by_id = {m["request_id"]: m for m in dtcs["modules"]}
        assert by_id["7E0"]["dtcs"][0]["state"] == "active"
        assert by_id["7E2"]["status"] == "no_response"
        assert by_id["742"]["dtcs"][0]["state"] == "history"
        assert dtcs["total_dtcs"] == 1 and dtcs["incomplete"] is True

        generic = (await client.get("/api/obd/dtc")).json()
        assert generic["total"] == 1 and set(generic["read"].values()) == {"ok"}, generic
        assert generic["permanent"][0]["code"] == "P0300"
        scan = await post(client, "/api/obd/scan")
        assert scan["read"] == generic["read"] and scan["stored"] == generic["stored"]
        readiness = (await client.get("/api/obd/readiness")).json()
        assert readiness["mil"] is True
        assert (await client.get("/api/obd/freeze")).json()["dtc"] == "P0300"

        verdict = await post(client, "/api/pretrip/verdict", {
            "discovery": discovery, "dtcs": dtcs, "generic": generic, "readiness": readiness})
        assert verdict["level"] == "DO_NOT_DRIVE" and any("7E2" in m for m in verdict["missing"])

    run_async(body)


def test_the_verdict_never_touches_the_bus_and_needs_real_reads():
    async def body(app, client):
        nothing = await post(client, "/api/pretrip/verdict")
        assert nothing["level"] == "INCOMPLETE" and nothing["missing"], nothing
        assert app.state.worker.backend._adapter.commands == []
        await post(client, "/api/pretrip/verdict", {"dtcs": {"modules": ["x"]}}, status=400)

    run_async(body)


def test_a_silent_car_is_an_error_and_not_zero_codes():
    async def body(app, client):
        conn = app.state.worker.backend._conn
        conn.supported_commands = []        # python-OBD says connected, nothing answered
        for path in ("/api/obd/dtc", "/api/obd/live", "/api/obd/readiness"):
            response = await client.get(path)
            assert response.status_code == 503, (path, response.text)
            assert response.json()["error"]["code"] == "vehicle_not_answering", response.text
        assert (await newest_session(client))["status"] == "error"

    run_async(body)


def test_a_dying_adapter_is_a_clear_error_and_not_a_crash():
    async def body(app, client):
        adapter = app.state.worker.backend._adapter

        def unplugged(command, wait=None):
            raise Elm327Error("device not configured")

        adapter.cmd = unplugged
        for path, payload in (("/api/uds/read-did", {"module": "7E0", "dids": ["F190"]}),
                              ("/api/uds/module-info", {"module": "7E0"}),
                              ("/api/uds/modules", {}), ("/api/uds/dtc-all", {}),
                              ("/api/battery/read", {})):
            error = (await post(client, path, payload, status=503))["error"]
            assert "device not configured" in error["message"], (path, error)
            assert (await newest_session(client))["status"] == "error", path
        partial = await post(client, "/api/uds/capture", {"bus": "can-c"})
        assert "device not configured" in partial["aborted"]
        assert (await newest_session(client))["status"] == "error"

    run_async(body)


def test_a_typed_vin_that_the_car_contradicts_stops_the_capture():
    async def body(app, client):
        await post(client, "/api/uds/capture", {"vin": "TOO SHORT"}, status=400)
        other = "2C4RC1BG0MR000002"
        body_ = {"bus": "can-c", "start": "7E0", "end": "7E1", "vin": other}
        stopped = await post(client, "/api/uds/capture", body_)
        assert stopped["vin_mismatch"]["reported"] == FAKE_VIN and stopped["aborted"], stopped
        assert (await newest_session(client))["vin"] is None
        refused = await post(client, "/api/reports/dump", body_, status=409)
        assert refused["error"]["code"] == "vin_mismatch"
        # One the app filled in simply gives way to what the car says.
        body_ = {**body_, "vin": None, "assumed_vin": other}
        assert (await post(client, "/api/uds/capture", body_))["vin"] == FAKE_VIN

    run_async(body)


def test_a_bad_report_format_is_refused_before_the_scan():
    async def body(app, client):
        error = await post(client, "/api/reports/dump", {"formats": ["json", "pdf"]}, status=400)
        assert error["error"]["code"] == "bad_format"
        assert app.state.worker.backend._adapter.commands == [], "the car was scanned first"

    run_async(body)


def test_a_dump_can_be_rebuilt_from_what_it_stored():
    async def body(app, client):
        live = await post(client, "/api/reports/dump", {"bus": "both"})
        session = await newest_session(client)
        assert session["command"] == "dump" and session["read_codes"] is True
        assert session["vin"] == FAKE_VIN
        again = await post(client, "/api/reports/from-session", {"session_id": session["id"]})
        assert again["totals"]["dtcs"] == live["totals"]["dtcs"], (live, again)
        assert again["totals"]["modules"] == live["totals"]["modules"] == 8
        assert again["totals"]["unread_modules"] == live["totals"]["unread_modules"] == 1
        assert again["captured_at"][:16] == session["started_at"][:16]
        assert len(again["id"]) == 32

        for meta in (live, again):
            html = (await client.get(f"/api/reports/{meta['id']}/html")).text
            assert "Not read:" in html and "the module did not answer" in html
            assert "codes not read" in html and "Past codes, not active now" in html
            assert "Permanent trouble codes" in html and "Pending" in html

    run_async(body)


def test_an_old_session_report_carries_its_own_date():
    async def body(app, client):
        first = (await client.get("/api/db/sessions/1")).json()["session"]
        meta = await post(client, "/api/reports/from-session", {"session_id": 1})
        assert meta["captured_at"] == first["started_at"] != meta["created"]
        html = (await client.get(f"/api/reports/{meta['id']}/html")).text
        assert first["started_at"] in html

    run_async(body)


def _dump(modules, vin=FAKE_VIN):
    return {"vehicle": {"vin": vin}, "generic": {}, "totals": {"dtcs": None}, "modules": [
        {"bus": bus, "request_id": rid, "dtc_status": status, "identification": {},
         "dtcs": [{"code": code, "failure_type": "00", "state": state} for code, state in codes]}
        for bus, rid, status, codes in modules]}


def test_compare_only_judges_modules_that_were_read_both_times():
    before = _dump([("can-c", "7E0", "ok", [("P0300", "active"), ("P0420", "stored")]),
                    ("can-c", "744", "ok", [("B0001", "active")])])
    after = _dump([("can-c", "7E0", "ok", [("P0300", "history")]),
                   ("can-c", "744", "no_response", [])])
    diff = reports.compare_sessions(before, after)
    assert diff["comparable"] is True and "744" in diff["reason"], diff
    assert [row["code"] for row in diff["dtcs"]["cleared"]] == ["P0420"], diff["dtcs"]
    changed = diff["dtcs"]["changed"]
    assert [(r["code"], r["before"], r["after"]) for r in changed] == [
        ("P0300", "active", "history")]
    assert diff["totals_delta"] == {}  # unknown minus unknown is not zero

    nothing = reports.compare_sessions(before, _dump([("can-c", "7E0", "no_response", [])]))
    assert nothing["comparable"] is False and nothing["reason"], nothing
    assert nothing["dtcs"]["cleared"] == []
    other_bus = reports.compare_sessions(before, _dump([("can-ihs", "7E0", "ok", [])]))
    assert other_bus["comparable"] is False
    other_car = reports.compare_sessions(before, {**after, "vehicle": {"vin": "2" * 17}})
    assert other_car["comparable"] is False and "different cars" in other_car["reason"]


def test_a_cancelled_scan_is_stored_as_cancelled():
    async def body(app, client):
        worker = app.state.worker
        adapter = worker.backend._adapter
        original = adapter.cmd

        def cancel_during_scan(command, wait=None):
            if command.startswith("ATSH"):
                worker.active.cancel.set()
            return original(command, wait=wait)

        adapter.cmd = cancel_during_scan
        result = await post(client, "/api/uds/modules", {})
        assert result["cancelled"] is True
        assert (await newest_session(client))["status"] == "cancelled"

    run_async(body)


def test_connect_failure_does_not_make_an_empty_report():
    async def body(app, client):
        def missing():
            raise AdapterError("no serial port found (is the adapter plugged in?)")

        app.state.worker.backend.obd = app.state.worker.backend.uds = missing
        error = await post(client, "/api/reports/dump", {}, status=503)
        assert "no serial port" in error["error"]["message"]
        assert (await client.get("/api/reports")).json()["reports"] == []

    run_async(body)


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all read-honesty checks passed")
