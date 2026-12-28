"""Repairs: the before/after comparison, and the guarded clear inside one.

    uv run --extra web python tests/test_web_repairs.py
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
    print("the [web] extra is required: uv run --extra web python tests/test_web_repairs.py")
    raise SystemExit(2)

from pacifica_obd.adapter import AdapterError  # noqa: E402
from pacifica_obd.web import repairs  # noqa: E402
from pacifica_obd.web.app import create_app  # noqa: E402
from pacifica_obd.web.demo import DEMO_VIN  # noqa: E402
from pacifica_obd.web.settings import Settings  # noqa: E402

BASE = "http://127.0.0.1:8765"
HEADERS = {"X-Pacifica-Request": "1"}
OTHER_VIN = "1C4TESTPAC1F1CA22"  # not a real vehicle


# -- the comparison (pure) ------------------------------------------------- #
def dump(modules, generic=None, aborted=None):
    """``modules``: request ID -> {code: state}, or None for "could not be read"."""
    rows = [{"bus": "can-c", "request_id": rid, "dtc_status": "no_response" if codes is None
             else "ok", "dtcs": [{"code": code, "state": state}
                                 for code, state in (codes or {}).items()]}
            for rid, codes in modules.items()]
    lists = {kind: None for kind in ("stored", "pending", "permanent")}
    read = {kind: "not_read" for kind in lists}
    for kind, codes in (generic or {}).items():
        lists[kind], read[kind] = [{"code": code} for code in codes], "ok"
    return {"modules": rows, "generic": {"dtcs": {**lists, "read": read}}, "aborted": aborted}


def judged(before, after, **kwargs):
    result = repairs.assess(before, after, **kwargs)
    return result, {(row["module"], row["code"]): row["category"] for row in result["rows"]}


def test_each_outcome_is_told_apart():
    before = dump({"744": {"B0001": "active", "B0002": "stored", "B0003": "active",
                           "B0005": "history"}, "747": {"C0031": "active"}})
    after = dump({"744": {"B0001": "active", "B0003": "history", "B0004": "pending",
                          "B0005": "active", "B0006": "not_tested"}, "747": None})
    result, rows = judged(before, after)
    assert rows == {("744", "B0001"): "still_there", ("744", "B0002"): "gone",
                    ("744", "B0003"): "not_active", ("744", "B0004"): "new",
                    ("744", "B0005"): "new", ("747", "C0031"): "cant_tell"}, rows
    assert result["not_compared"] == [{"bus": "can-c", "module": "747"}]
    assert result["headline"] == "1 code still there, and 2 new"


def test_an_engine_fault_is_one_fault_although_it_is_reported_twice():
    before = dump({"7E0": {"P0300": "active"}}, {"stored": ["P0300"], "permanent": ["P0300"]})
    _result, rows = judged(before, dump({"7E0": {}}, {"stored": [], "permanent": []}))
    assert rows == {("7E0", "P0300"): "gone"}
    # The permanent list still names it, so it is not gone, whatever the module says.
    result, rows = judged(before, dump({"7E0": {}}, {"stored": [], "permanent": ["P0300"]}))
    assert rows == {("7E0", "P0300"): "still_there"} and "by itself" in result["rows"][0]["note"]
    # A list that named it and was not read again may still hold it.
    _result, rows = judged(before, dump({"7E0": {}}, {"stored": []}))
    assert rows == {("7E0", "P0300"): "cant_tell"}


def test_a_shared_code_does_not_hide_which_module_has_it():
    stored = {"stored": ["P0700"]}
    both = {"7E0": {"P0700": "stored"}, "7E1": {"P0700": "stored"}}
    one = {"7E0": {"P0700": "stored"}, "7E1": {}}
    _result, rows = judged(dump(one, stored), dump(both, stored))
    assert rows == {("7E0", "P0700"): "still_there", ("7E1", "P0700"): "new"}, rows
    _result, rows = judged(dump(both, stored), dump(one, stored))
    assert rows == {("7E0", "P0700"): "still_there", ("7E1", "P0700"): "gone"}, rows
    other = {"7E0": {}, "7E1": {"P0700": "stored"}}
    _result, rows = judged(dump(both, stored), dump(other, stored))
    assert rows == {("7E0", "P0700"): "gone", ("7E1", "P0700"): "still_there"}, rows


def test_a_code_whose_test_has_not_run_is_neither_gone_nor_new():
    active, untested = dump({"744": {"B0001": "active"}}), dump({"744": {"B0001": "not_tested"}})
    result, rows = judged(active, untested)
    assert rows == {("744", "B0001"): "cant_tell"} and "Too early" in result["headline"]
    assert "ignition" not in " ".join(result["next_steps"])
    _result, rows = judged(untested, active)
    assert rows == {("744", "B0001"): "cant_tell"}
    assert judged(untested, untested)[1] == {}


def test_a_code_from_a_module_that_was_silent_before_is_not_called_new():
    _result, rows = judged(dump({"744": {}, "747": None}),
                           dump({"744": {}, "747": {"C0031": "active"}}))
    assert rows == {("747", "C0031"): "cant_tell"}


def test_gone_is_never_called_fixed():
    before, after = dump({"744": {"B0001": "active"}}), dump({"744": {}})
    readiness = {"monitors": [{"name": "CATALYST", "complete": False}]}
    for cleared in (False, True):
        result, _rows = judged(before, after, cleared=cleared, readiness=readiness)
        text = " ".join([result["headline"], *result["next_steps"]])
        assert "fixed" not in text and "not proof" in text and "check again" in text
        assert result["unfinished"] == ["CATALYST"] and result["tone"] != "ok"
    assert repairs.assess(before, after, same_car=None)["warnings"]
    assert repairs.assess(before, dump({"747": {}}))["comparable"] is False
    partial = repairs.assess(before, dump({"744": {}, "747": {}}, aborted="stopped"))
    assert partial["headline"] == "Not everything could be compared"


# -- the web app ----------------------------------------------------------- #
def make_app(read_only=False, **overrides):
    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    return create_app(Settings(demo=True, read_only=read_only, **overrides))


def run(app, check):
    async def main():
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE,
                               headers=HEADERS) as client:
            try:
                await check(client)
            finally:
                app.state.worker.stop()
    asyncio.run(main())


def backend(app):
    return app.state.worker.backend


def sent(app):
    return backend(app)._conn.queried.count("CLEAR_DTC")


async def call(client, path, body=None, status=200):
    response = await client.post("/api" + path, json=body or {})
    assert response.status_code == status, response.text
    data = response.json()
    return data if status == 200 else data["error"]


async def started(client, scan=True):
    repair = await call(client, "/repairs", {"title": "Misfire"})
    if scan:
        done = await call(client, f"/repairs/{repair['id']}/scan", {"kind": "before"})
        assert done["added"], done
        repair = done["repair"]
    return repair


def test_a_repair_from_start_to_result():
    app = make_app()

    async def check(client):
        repair = await started(client, scan=False)
        rid = repair["id"]
        assert repair["stage"] == "needs_before"
        early = await call(client, f"/repairs/{rid}/scan", {"kind": "after"}, 409)
        assert early["code"] == "no_before"
        done = await call(client, f"/repairs/{rid}/scan", {"kind": "before"})
        repair = done["repair"]
        assert repair["stage"] == "working" and repair["vin"] == DEMO_VIN
        assert repair["steps"][0]["detail"]["freeze"]["dtc"] == "P0300"

        preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
        assert sent(app) == 0 and preview["codes"]["total"] and preview["freeze"]["params"]
        body = {"confirm_token": preview["confirm_token"], "acknowledgement": "yes"}
        wrong = await call(client, "/writes/clear-codes/confirm", body, 409)
        assert wrong["status"] == "acknowledgement" and sent(app) == 0
        body["acknowledgement"] = "clear"
        cleared = await call(client, "/writes/clear-codes/confirm", body)
        assert cleared["status"] == "ok" and sent(app) == 1
        again = await call(client, "/writes/clear-codes/confirm", body, 409)
        assert again["status"] == "consumed" and sent(app) == 1
        step = cleared["repair"]["steps"][-1]
        assert step["kind"] == "clear" and step["detail"]["codes"]["total"]  # the evidence

        fixed = await call(client, f"/repairs/{rid}/scan", {"kind": "before"}, 409)
        assert fixed["code"] == "before_fixed"
        done = await call(client, f"/repairs/{rid}/scan", {"kind": "after"})
        result = done["repair"]["result"]
        rows = {row["code"]: row for row in result["rows"]}
        assert rows["P0300"]["category"] == "still_there" and rows["P0300"]["after"] == "permanent"
        assert result["unfinished"] and not result["outdated"]

        closed = await call(client, f"/repairs/{rid}/close")
        assert closed["stage"] == "closed"
        assert (await call(client, "/writes/clear-codes", {"repair_id": rid}, 409))["code"] \
            == "repair_closed"
        assert (await call(client, f"/repairs/{rid}/reopen"))["stage"] == "checked"
        listed = (await client.get("/api/repairs")).json()
        assert [row["title"] for row in listed["repairs"]] == ["Misfire"]

    run(app, check)


def test_clearing_is_refused_without_every_precondition():
    app = make_app()

    async def refused(client, rid, code):
        assert (await call(client, "/writes/clear-codes", {"repair_id": rid}, 409))["code"] == code

    async def check(client):
        empty = await started(client, scan=False)
        await refused(client, empty["id"], "no_before")
        rid = (await started(client))["id"]
        conn = backend(app)._conn
        real = conn.query

        def answering(name, payload):
            from pacifica_obd.web.bus import _FakeResp
            conn.query = lambda command, force=False: _FakeResp(None, payload) \
                if getattr(command, "name", "") == name else real(command, force)

        for name, payload in (("ENGINE_SPEED_CHECK", "410C0C80"), ("ENGINE_SPEED_CHECK", None),
                              ("VEHICLE_SPEED_CHECK", "410D05"), ("VEHICLE_SPEED_CHECK", None)):
            answering(name, payload)
            await refused(client, rid, "not_standing")
        answering("GET_DTC", None)
        await refused(client, rid, "codes_unread")
        conn.query = real
        conn.vin = OTHER_VIN
        await refused(client, rid, "different_car")
        conn.vin = DEMO_VIN
        assert sent(app) == 0

    run(app, check)


def test_what_changed_after_the_preview_stops_the_clear():
    app = make_app()

    async def check(client):
        rid = (await started(client))["id"]
        conn = backend(app)._conn

        async def confirm(change, status, undo=lambda: None):
            preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
            change()
            error = await call(client, "/writes/clear-codes/confirm", {
                "confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"}, 409)
            assert status in (error["status"], error["code"]), error
            assert sent(app) == 0
            undo()

        codes = conn.values["GET_DTC"]
        await confirm(lambda: conn.values.update(GET_DTC=[*codes, ("P0420", "")]),
                      "precondition_changed", lambda: conn.values.update(GET_DTC=codes))
        await confirm(lambda: setattr(conn, "vin", OTHER_VIN), "different_car",
                      lambda: setattr(conn, "vin", DEMO_VIN))
        await confirm(lambda: setattr(backend(app), "generation", 99), "generation_mismatch")
        # The evidence cannot be saved, so nothing may be erased.
        store = app.state.worker.store()
        real = store.add_repair_step
        await confirm(lambda: setattr(store, "add_repair_step", lambda *_a, **_k: None),
                      "not_saved", lambda: setattr(store, "add_repair_step", real))
        repair = (await client.get(f"/api/repairs/{rid}")).json()
        assert [step["kind"] for step in repair["steps"]] == ["before"]

    run(app, check)


def test_an_unclear_answer_is_never_reported_as_cleared():
    from pacifica_obd.web.bus import _FakeResp

    def lost():
        raise AdapterError("unplugged")

    for reply, http, status in ((lambda: _FakeResp(None), 200, "unknown"),
                                (lambda: _FakeResp(None, "7F0422"), 200, "refused"),
                                (lost, 502, "unknown")):
        app = make_app()

        async def check(client, app=app, reply=reply, http=http, status=status):
            rid = (await started(client))["id"]
            conn = backend(app)._conn
            real = conn.query
            conn.query = lambda command, force=False: reply() \
                if getattr(command, "name", "") == "CLEAR_DTC" else real(command, force)
            preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
            body = {"confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"}
            answer = await call(client, "/writes/clear-codes/confirm", body, http)
            assert http != 200 or answer["status"] == status, answer
            repair = (await client.get(f"/api/repairs/{rid}")).json()
            assert repair["steps"][-1]["detail"]["status"] == status, repair["steps"][-1]
            # Nobody knows what is there now, so it is not sent again before a new scan.
            conn.query = real
            if status == "unknown":
                error = await call(client, "/writes/clear-codes", {"repair_id": rid}, 409)
                assert error["code"] == "check_first"
                await call(client, f"/repairs/{rid}/scan", {"kind": "after"})
            await call(client, "/writes/clear-codes", {"repair_id": rid})

        run(app, check)


def test_one_unread_answer_among_refusals_is_unknown():
    from pacifica_obd import obd_generic
    from pacifica_obd.web.bus import FakeOBD, _FakeResp

    class Two(FakeOBD):
        def query(self, command, force=False):
            if command.name != "CLEAR_DTC":
                return super().query(command, force)
            answer = _FakeResp(None, "7F0422")
            answer.messages += _FakeResp(None, self.second).messages
            return answer

    conn = Two()
    for conn.second, status in (("7F0478", "no_response"), ("7F0422", "negative")):
        result = obd_generic.clear_codes(conn)
        assert result["status"] == status and not result["cleared"], (conn.second, result)


def test_a_confirmed_clear_stays_confirmed_when_the_adapter_is_lost():
    app = make_app()

    async def check(client):
        rid = (await started(client))["id"]
        preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
        conn = backend(app)._conn
        real = conn.query

        def query(command, force=False):
            if sent(app):
                raise AdapterError("unplugged")
            return real(command, force)

        conn.query = query
        answer = await call(client, "/writes/clear-codes/confirm", {
            "confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"})
        assert answer["status"] == "ok" and answer["after"] is None

    run(app, check)


def test_a_clear_counts_for_every_repair_of_the_car_until_the_engine_is_read():
    app = make_app()

    async def check(client):
        first, second = [(await started(client))["id"] for _ in range(2)]
        preview = await call(client, "/writes/clear-codes", {"repair_id": first})
        await call(client, "/writes/clear-codes/confirm", {
            "confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"})

        async def blocked():
            error = await call(client, "/writes/clear-codes", {"repair_id": second}, 409)
            return error["code"] == "check_first"

        assert await blocked()
        conn = backend(app)._conn
        real = conn.query
        conn.query = lambda command, force=False: real(command, force) \
            if not getattr(command, "name", "").startswith("GET_") else type(real(command))(None)
        await call(client, f"/repairs/{second}/scan", {"kind": "after"})
        assert await blocked(), "a scan that did not read the engine's list settles nothing"
        conn.query = real
        conn.values["GET_PERMANENT_DTC"] = []
        done = await call(client, f"/repairs/{second}/scan", {"kind": "after"})
        assert not await blocked()
        assert "were cleared" in " ".join(done["repair"]["result"]["next_steps"])

    run(app, check)


def test_a_repair_closed_during_a_scan_stays_as_it_was():
    app = make_app()

    async def check(client):
        rid = (await started(client))["id"]
        store = app.state.worker.store()
        real = store.add_generic_codes
        store.add_generic_codes = lambda *args: (store.close_repair(rid), real(*args))
        error = await call(client, f"/repairs/{rid}/scan", {"kind": "after"}, 409)
        assert error["code"] == "repair_closed"
        repair = (await client.get(f"/api/repairs/{rid}")).json()
        assert [step["kind"] for step in repair["steps"]] == ["before"]

    run(app, check)


def test_a_car_that_names_itself_only_over_uds_can_be_cleared():
    app = make_app()

    async def check(client):
        conn = backend(app)._conn
        conn.vin = None
        rid = (await started(client))["id"]
        preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
        assert preview["vin"] == DEMO_VIN
        backend(app)._adapter.vin = "0" * 17
        await call(client, "/writes/clear-codes", {"repair_id": rid}, 409)
        assert sent(app) == 0
        answer = await call(client, "/writes/clear-codes/confirm", {
            "confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"})
        assert answer["status"] == "ok"

    run(app, check)


def test_a_repair_stays_with_one_car():
    app = make_app()

    async def check(client):
        rid = (await started(client))["id"]
        backend(app)._conn.vin = backend(app)._adapter.vin = OTHER_VIN
        error = await call(client, f"/repairs/{rid}/scan", {"kind": "after"}, 409)
        assert error["code"] == "different_car"
        repair = (await client.get(f"/api/repairs/{rid}")).json()
        assert len(repair["steps"]) == 1 and repair["vin"] == DEMO_VIN

    run(app, check)


def test_an_earlier_scan_can_be_the_first_one():
    app = make_app()

    async def check(client):
        rows = (await client.get("/api/db/sessions")).json()["rows"]
        capture = next(row["id"] for row in rows if row["command"] == "capture")
        drive = next(row["id"] for row in rows if row["command"] == "watch")
        await call(client, "/repairs", {"title": "x", "session_id": drive}, 400)
        await call(client, "/repairs", {"title": "x", "session_id": 9999}, 404)
        repair = await call(client, "/repairs", {"title": "x", "session_id": capture})
        assert repair["stage"] == "working" and repair["steps"][0]["detail"]["earlier"]
        done = await call(client, f"/repairs/{repair['id']}/scan", {"kind": "after"})
        assert done["repair"]["result"]["comparable"]

        # As the command line stores them: numbers, and perhaps one module only.
        store = app.state.worker.store()
        for args, whole in (({"bus": "both", "start": 0x700, "end": 0x7FF}, True),
                            ({"bus": "can-c", "module": 0x744}, False)):
            session = store.start_session("dtc-all", args)
            store.add_dtcs(session, DEMO_VIN, "can-c", "744", [], read_status="ok")
            store.finish_session(session, "ok", DEMO_VIN)
            repair = await call(client, "/repairs", {"title": "x", "session_id": session})
            assert repair["steps"][0]["detail"]["whole"] is whole
            if not whole:
                error = await call(client, "/writes/clear-codes", {"repair_id": repair["id"]}, 409)
                assert error["code"] == "no_before"
            await call(client, f"/repairs/{repair['id']}/scan", {"kind": "after"})

    run(app, check)


def test_a_read_only_server_has_no_clear():
    app = make_app(read_only=True)

    async def check(client):
        rid = (await started(client))["id"]
        for path in ("/writes/clear-codes", "/writes/clear-codes/confirm"):
            assert (await client.post("/api" + path, json={"repair_id": rid})).status_code == 403
        assert sent(app) == 0

    run(app, check)


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}", flush=True)
    print("all repair checks passed")
