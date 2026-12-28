"""The one-page summary for a mechanic: what it says, and what it must not leave out.

    uv run --extra web python tests/test_web_summary.py
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_web_repairs import DEMO_VIN, backend, call, dump, make_app, run, started  # noqa: E402

from pacifica_obd.web import repairs, summary  # noqa: E402

ALL_READ = {"stored": [], "pending": [], "permanent": []}
CLEAN = {"744": {}, "747": {}, "75A": {}, "7E0": {}}


def text_of(page: str) -> str:
    body = re.sub(r"<style>.*?</style>", "", page, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", body).split())


def test_a_clean_car_and_an_unread_car_look_different():
    clean = text_of(summary.render(dump(CLEAN, ALL_READ)))
    assert "No trouble codes in what was read (4 modules read)" in clean, clean
    assert "could not be read" not in clean and "not known which networks" in clean
    nothing = text_of(summary.render(dump({})))
    assert "No trouble codes were read." in nothing and "Did not answer" in nothing
    assert "No trouble codes in" not in nothing
    part = text_of(summary.render(dump({**CLEAN, "747": None}, {"stored": []}, "stopped")))
    for words in ("could not be read from", "(747)", "pending and permanent", "did not finish"):
        assert words in part, (words, part)


def test_the_worst_codes_come_first_and_none_is_dropped():
    many = {"P%04d" % number: "history" for number in range(1000, 1014)}
    page = text_of(summary.render(dump({"7E0": {**many, "P0300": "active"},
                                        "747": {"C0031": "active"}}, ALL_READ)))
    assert page.index("C0031") < page.index("P0300") < page.index("P1000")
    assert "9 more codes. Past fault:" in page
    assert all(code in page for code in many)
    assert "2 codes, 14 past codes" in page


def test_a_half_read_engine_list_still_shows_its_codes():
    half = dump(CLEAN, {**ALL_READ, "stored": ["P0301"]})
    half["generic"]["dtcs"]["read"]["stored"] = "no_response"
    page = text_of(summary.render(half))
    assert "P0301" in page and "No trouble codes" not in page and "stored codes" in page
    whole, none = dump(CLEAN, {**ALL_READ, "stored": ["P0301"]}), dump(CLEAN, ALL_READ)
    assert [r["category"] for r in repairs.assess(whole, half)["rows"]] == ["still_there"]
    assert [r["category"] for r in repairs.assess(half, none)["rows"]] == ["gone"]
    half["generic"]["dtcs"]["stored"] = []  # and a half list never proves a code gone
    assert [r["category"] for r in repairs.assess(whole, half)["rows"]] == ["cant_tell"]


def repaired(before, after):
    return text_of(summary.render(after, repair={
        "title": "x", "before_at": None, "after_at": None,
        "result": repairs.assess(before, after)}))


def test_an_unread_module_is_not_a_module_without_the_code():
    fault, silent = dump({**CLEAN, "747": {"C0031": "active"}}), dump({**CLEAN, "747": None})
    assert "Active now Not read Cannot tell" in repaired(fault, silent)
    assert "Not read Active now Cannot tell" in repaired(silent, fault)


def test_codes_below_the_table_say_what_became_of_them():
    codes = {"P%04d" % number: "active" for number in range(100, 109)}
    page = repaired(dump({"7E0": codes}), dump({"7E0": {}}))
    assert "2 more codes. Gone: P0107 (7E0), P0108 (7E0)." in page
    still = {code: "pending" for code in codes}
    page = repaired(dump({"7E0": still, "747": {}}),
                    dump({"7E0": still, "747": {"C0031": "active"}}))
    assert page.index("C0031") < page.index("P0100"), "a new brake fault comes first"


def test_what_the_scan_never_asked_is_said():
    data = dump(CLEAN, ALL_READ)
    data["scope"] = {"bus": "both", "start": "700", "end": "7FF"}
    assert "Not checked" not in text_of(summary.render(data))
    data["scope"] = {"bus": "can-c", "start": "740", "end": "7FF"}
    page = text_of(summary.render(data))
    assert "CAN-IHS) was not scanned" in page and "740 to 7FF" in page
    data = dump({**CLEAN, "747": {"C0031": "not_tested"}}, ALL_READ)
    assert "1 code listed by a module only because" in text_of(summary.render(data))


def test_an_engine_fault_is_listed_once():
    page = text_of(summary.render(dump({"7E0": {"P0300": "active"}}, {"stored": ["P0300"]})))
    assert page.count("P0300") == 1 and "Active now" in page
    page = text_of(summary.render(dump({}, {"stored": ["P0300"]})))
    assert "Engine (OBD-II)" in page and "Stored" in page


def test_a_code_that_is_gone_comes_with_a_caution():
    before, after = dump({"7E0": {"P0300": "active"}}, ALL_READ), dump({"7E0": {}}, ALL_READ)
    page = text_of(summary.render(after, repair={
        "title": "x", "before_at": None, "after_at": None,
        "result": repairs.assess(before, after)}))
    assert "Gone" in page and "is not proof of a repair" in page


def test_everything_typed_or_read_is_escaped():
    bad = "<script>alert(1)</script>"
    data = dump({"744": {bad: "active"}}, {"stored": []})
    data["vehicle"] = {"vin": bad, "make": bad}
    data["generic"].update(
        readiness={"monitors": [{"name": bad, "complete": False}]},
        freeze={"dtc": bad, "params": [{"name": bad, "value": bad, "unit": bad}]})
    page = summary.render(data, notes={"complaint": bad, "odometer": bad}, repair={
        "title": bad, "before_at": bad, "after_at": bad, "notes": [bad],
        "result": {**repairs.assess(data, data), "warnings": [bad]}})
    assert "<script" not in page.lower() and page.count("&lt;script&gt;") >= 12


def test_a_repair_shows_both_scans_and_never_says_fixed():
    app = make_app()

    async def check(client):
        rid = (await started(client, scan=False))["id"]
        assert (await call(client, f"/repairs/{rid}/summary", status=409))["code"] == "no_before"
        await call(client, f"/repairs/{rid}/scan", {"kind": "before"})

        async def page():
            meta = await call(client, f"/repairs/{rid}/summary")
            assert meta["repair"] and meta["demo"]
            response = await client.get(f"/api/reports/{meta['id']}/html?one_page=1")
            assert response.headers["x-frame-options"] == "SAMEORIGIN"
            return text_of(response.text)

        first = await page()
        assert "has not been checked yet" in first and "Freeze frame of P0300" in first
        assert "Check-engine light: on" in first and DEMO_VIN in first and "DEMO" in first
        preview = await call(client, "/writes/clear-codes", {"repair_id": rid})
        await call(client, "/writes/clear-codes/confirm", {
            "confirm_token": preview["confirm_token"], "acknowledgement": "CLEAR"})
        assert "after the scan on this page" in await page()
        backend(app)._conn.values["GET_PERMANENT_DTC"] = []
        await call(client, f"/repairs/{rid}/scan", {"kind": "after"})
        done = await page()
        for words in ("were cleared on", "Before Now Result", "Not tested again yet",
                      "(from the first scan)", "not finished: misfire"):
            assert words in done, (words, done)
        assert "after the scan on this page" not in done and "fixed" not in done.lower()

    run(app, check)


def test_an_adopted_scan_keeps_its_own_date_and_a_repair_its_page():
    app = make_app()

    async def check(client):
        store = app.state.worker.store()
        session = store.start_session("dtc-all", {"bus": "can-c", "start": 0x700, "end": 0x7FF})
        store.add_dtcs(session, DEMO_VIN, "can-c", "744", [], read_status="ok")
        store.finish_session(session, "ok", DEMO_VIN)
        with store._lock:
            store._conn.execute("UPDATE sessions SET started_at='2026-03-05T12:00:00+00:00' "
                                "WHERE id=?", (session,))
            store._conn.commit()
        repair = await call(client, "/repairs", {"title": "x", "session_id": session})
        assert repair["steps"][0]["read_at"].startswith("2026-03-05")
        path = f"/repairs/{repair['id']}"
        meta = await call(client, path + "/summary")
        await call(client, f"/reports/{meta['id']}/notes", {"complaint": "Shakes"})
        page = text_of((await client.get(f"/api/reports/{meta['id']}/html?one_page=1")).text)
        assert "CAN-IHS) was not scanned" in page and "05 Mar 2026" in page
        again = await call(client, path + "/summary")
        assert again["id"] == meta["id"] and again["notes"] == {"complaint": "Shakes"}
        await call(client, path + "/scan", {"kind": "after"})
        newer = await call(client, path + "/summary")
        assert newer["id"] != meta["id"]
        page = text_of((await client.get(f"/api/reports/{newer['id']}/html?one_page=1")).text)
        assert "First scan 05 Mar 2026" in page

    run(app, check)


def test_the_owners_words_stay_on_the_summary_only():
    app = make_app()

    async def check(client):
        meta = await call(client, "/reports/dump", {"bus": "both"})
        path = f"/reports/{meta['id']}"
        noted = await call(client, path + "/notes", {"complaint": " Shakes\n when cold ",
                                                     "odometer": "48,200 miles"})
        assert noted["notes"] == {"complaint": "Shakes when cold", "odometer": "48,200 miles"}
        page = text_of((await client.get(f"/api{path}/html?one_page=1")).text)
        assert "Shakes when cold" in page and "Freeze frame of" in page
        full = text_of((await client.get(f"/api{path}/html")).text)
        assert "Shakes" not in full and "Freeze frame of" in full
        await call(client, path + "/notes", {"complaint": "x" * 301}, 400)
        await call(client, path + "/notes")
        assert "owner notices" not in (await client.get(f"/api{path}/html?one_page=1")).text

    run(app, check)


if __name__ == "__main__":
    for name, func in sorted(list(globals().items())):
        if name.startswith("test_"):
            func()
            print("ok ", name)
    print("all summary checks passed")
