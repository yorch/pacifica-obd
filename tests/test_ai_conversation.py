"""A whole assistant turn: memory, evidence, the tool loop and how an answer ends.

The provider is an in-process stand-in, so these checks see exactly what is sent.

    uv run --extra web python tests/test_ai_conversation.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

import ai_support as support  # noqa: E402
from ai_support import OTHER_VIN, VIN, ask, scan  # noqa: E402
from pacifica_obd.store import Store, db_path  # noqa: E402
from pacifica_obd.web.ai.backend import CacheToolBackend  # noqa: E402
from pacifica_obd.web.ai.config import AIConfig, estimate_cost  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"
REMOTE = "https://proxy.example/v1"


def _start(handler=None, *, url=LOCAL, **config):
    support.clean_env()
    AIConfig(provider="openai_compat", model="m", base_url=url, **config).save()
    support.serve(handler or (lambda request: support.openai_text("Fine.")))
    return support.make_app()


def _scripted(*responses):
    """Answer the first request with the first response, and so on."""
    waiting = list(responses)
    return lambda request: waiting.pop(0)


def _pack(body: dict) -> str:
    return "\n".join(message["content"] or "" for message in body["messages"]
                     if message["role"] == "user" and "EVIDENCE PACK" in message["content"])


def _item(body: dict, label: str) -> dict:
    """The data of one evidence item, as the model gets it."""
    text = _pack(body).split(f"[{label}] ", 1)[1].split("\n")
    return json.loads(text[2])


# --------------------------------------------------------------------------- #
# memory
# --------------------------------------------------------------------------- #
def test_a_follow_up_question_reaches_the_model_with_the_earlier_turns():
    app = _start(lambda request: support.openai_text("The second code is the pump."))

    async def body(client):
        meta, done, _answer, _events = await ask(client, message="List my codes")
        assert meta["conversation_id"] == done["conversation_id"]
        meta2, done2, _answer, _events = await ask(
            client, message="And the second one?", conversation_id=meta["conversation_id"])
        assert meta2["conversation_id"] == meta["conversation_id"]
        assert meta2["conversation_reset"] is False and meta2["history_messages"] == 2
        plain = [(message["role"], message["content"])
                 for message in support.bodies()[1]["messages"]
                 if message["role"] != "system" and "EVIDENCE PACK" not in message["content"]]
        assert plain == [("user", "List my codes"),
                         ("assistant", "The second code is the pump."),
                         ("user", "And the second one?")]
        # The cap is per conversation; what one turn used is not counted twice.
        assert done2["conversation_tokens"] == done["total_tokens"] + done2["total_tokens"]
        store = Store()
        used = store.query("SELECT input_tokens, output_tokens FROM ai_usage ORDER BY id")
        store.close()
        assert [row["input_tokens"] for row in used] == [10, 10]

    support.run(app, body)


def test_the_client_cannot_invent_a_conversation():
    app = _start()

    async def body(client):
        meta, _done, _answer, _events = await ask(client, message="hi", conversation_id="nope")
        assert meta["conversation_reset"] is True and meta["conversation_id"] != "nope"
        assert meta["history_messages"] == 0

    support.run(app, body)


def test_a_stored_conversation_is_kept_whole_and_continues_after_a_restart():
    app = _start(persist_conversations=True)
    found = {}

    async def first(client):
        meta, _done, _answer, _events = await ask(client, message=f"One, my VIN is {VIN}")
        found["id"] = meta["conversation_id"]
        await ask(client, message="Two", conversation_id=found["id"])
        stored = (await client.get(f"/api/ai/conversations/{found['id']}")).json()
        assert [row["role"] for row in stored["messages"]] == ["user", "assistant"] * 2
        listing = await client.get("/api/ai/conversations")
        assert VIN not in json.dumps(stored) + listing.text

    support.run(app, first)

    async def later(client):
        meta, _done, _answer, _events = await ask(client, message="Three",
                                                  conversation_id=found["id"])
        assert meta["history_messages"] == 4 and meta["conversation_reset"] is False
        # Deleting the history also forgets what is still in memory.
        await client.delete("/api/ai/conversations", headers=support.HEADERS)
        meta, _done, _answer, _events = await ask(client, message="Four",
                                                  conversation_id=found["id"])
        assert meta["conversation_reset"] is True and meta["history_messages"] == 0

    support.run(support.make_app(), later)


def test_a_reopened_conversation_keeps_its_dates_and_what_stood_beside_an_answer():
    app = _start(lambda request: support.openai_text("Your car is safe to drive."),
                 persist_conversations=True)
    scan({"747": [("C0031", "8B")]})
    found = {}

    async def first(client):
        meta, _done, _answer, events = await ask(client, message="Is it fine?")
        assert any(event["data"].get("code") == "verdict_conflict" for event in events)
        found["id"] = meta["conversation_id"]
        with sqlite3.connect(db_path()) as conn:
            conn.execute("UPDATE ai_messages SET ts = '2020-01-01T00:00:00+00:00'")
            conn.execute("UPDATE ai_conversations SET title = 'My title'")

    support.run(app, first)

    async def later(client):
        AIConfig(provider="openai_compat", model="m", base_url=LOCAL,
                 persist_conversations=True).save()
        path = f"/api/ai/conversations/{found['id']}"
        await ask(client, message="And now?", conversation_id=found["id"])
        stored = (await client.get(path)).json()
        assert [row["ts"][:4] == "2020" for row in stored["messages"]] == [True, True, False, False]
        assert stored["conversation"]["title"] == "My title"
        beside = stored["messages"][1]["meta"]
        assert beside["verdict"]["level"] == "DO_NOT_DRIVE" and beside["show_verdict"] is True
        assert beside["conflict"]["level"] == "DO_NOT_DRIVE" and beside["truncated"] is False
        assert beside["evidence"]["sources"] and VIN not in json.dumps(stored)
        assert stored["messages"][0]["meta"] is None

        # Saving is off now: it can still be continued, and nothing is added to it.
        AIConfig(provider="openai_compat", model="m", base_url=LOCAL).save()
        app_now = await ask(client, message="Not saved", conversation_id=found["id"])
        assert app_now[0]["conversation_reset"] is False
        # The next question would continue that turn too, so it is shown, as not saved.
        shown = (await client.get(path)).json()["messages"]
        assert [row["unsaved"] for row in shown] == [False] * 4 + [True] * 2
        AIConfig(provider="openai_compat", model="m", base_url=LOCAL,
                 persist_conversations=True).save()
        await ask(client, message="Saved again", conversation_id=found["id"])
        store = Store()
        kept = [row["content"] for row in store.ai_get_conversation(found["id"])["messages"]]
        store.close()
        assert len(kept) == 6 and "Not saved" not in kept and "Saved again" in kept

    support.run(support.make_app(), later)

    async def saving_off(client):
        meta, *_rest = await ask(client, message="Again", conversation_id=found["id"])
        assert meta["conversation_reset"] is False and meta["history_messages"] == 6
        # After a restart it is not known what the user saw, so the danger is shown again.
        assert meta["verdict"]["level"] == "DO_NOT_DRIVE" and meta["show_verdict"] is True

    support.run(support.make_app(), saving_off)


def test_one_conversation_can_be_deleted_for_good():
    app = _start(persist_conversations=True)

    async def body(client):
        ids = [(await ask(client, message=text))[0]["conversation_id"] for text in ("A", "B")]

        async def listed():
            rows = (await client.get("/api/ai/conversations")).json()["conversations"]
            return {row["id"] for row in rows}

        # While an answer is being written: that turn must not bring it back.
        def answer(request):
            memory = app.state.ai_memory
            running.append(memory.get(ids[0]))
            memory.forget(ids[0])
            store = Store()
            store.ai_delete_conversation(ids[0])
            store.close()
            return support.openai_text("Late.")

        running = []
        support.serve(answer)
        await ask(client, message="More", conversation_id=ids[0])
        assert running[0] and await listed() == {ids[1]}

        gone = await client.delete(f"/api/ai/conversations/{ids[1]}", headers=support.HEADERS)
        assert gone.status_code == 200 and await listed() == set()
        assert (await client.get(f"/api/ai/conversations/{ids[1]}")).status_code == 404
        store = Store()
        assert store.query("SELECT * FROM ai_messages") == []
        store.close()

    support.run(app, body)


def test_a_delete_reaches_a_turn_that_is_starting():
    from pacifica_obd.web.ai import evidence

    app = _start(persist_conversations=True)
    gather = evidence.gather

    async def body(client):
        first = (await ask(client, message="A"))[0]["conversation_id"]
        app.state.ai_memory = None                          # as after a restart
        path = f"/api/ai/conversations/{first}"
        for target, payload in ((path, {"conversation_id": first}),
                                ("/api/ai/conversations", {})):
            waiting = asyncio.Event()
            loop = asyncio.get_running_loop()

            def slow(*args, loop=loop, waiting=waiting, **kwargs):
                loop.call_soon_threadsafe(waiting.set)
                time.sleep(0.4)
                return gather(*args, **kwargs)

            evidence.gather = slow
            turn = asyncio.ensure_future(ask(client, message="B", **payload))
            await waiting.wait()
            assert (await client.delete(target, headers=support.HEADERS)).status_code == 200
            await turn
            listing = (await client.get("/api/ai/conversations")).json()
            assert listing["conversations"] == [], target

    try:
        support.run(app, body)
    finally:
        evidence.gather = gather


def test_a_danger_is_shown_until_an_answer_with_it_was_kept():
    app = _start(lambda request: httpx.Response(400, json={"error": {"message": "no"}}),
                 persist_conversations=True)
    scan({"747": [("C0031", "8B")]})

    async def body(client):
        meta, *_rest = await ask(client, message="Fine?")
        assert meta["show_verdict"] is True
        again = {"conversation_id": meta["conversation_id"]}
        support.serve(lambda request: support.openai_text("See the codes [E99]."))
        assert (await ask(client, message="Fine?", **again))[0]["show_verdict"] is True
        assert (await ask(client, message="Sure?", **again))[0]["show_verdict"] is False
        stored = (await client.get(f"/api/ai/conversations/{again['conversation_id']}")).json()
        beside = stored["messages"][1]["meta"]
        assert beside["show_verdict"] is True and beside["invalid_citations"] == ["E99"]
        assert "ago)" not in json.dumps([row["content"] for row in stored["messages"]]
                                        + [beside["verdict"]]), stored
        # Another car with another danger is news.
        scan({"747": [("C0040", "8B")]}, vin=OTHER_VIN)
        meta, *_rest = await ask(client, message="And this one?", **again)
        assert meta["show_verdict"] is True and "C0040" in json.dumps(meta["verdict"])

    support.run(app, body)


def test_a_failed_delete_takes_nothing_away_and_a_title_holds_no_part_of_a_vin():
    app = _start(persist_conversations=True, redact_vin=False)

    async def body(client):
        meta, *_rest = await ask(client, message="x" * 50 + " " + VIN)
        found = meta["conversation_id"]
        listing = (await client.get("/api/ai/conversations")).json()["conversations"]
        assert VIN[:6] not in listing[0]["title"], listing
        remove, Store.ai_delete_conversation = Store.ai_delete_conversation, lambda *_args: None
        try:
            failed = await client.delete(f"/api/ai/conversations/{found}", headers=support.HEADERS)
        finally:
            Store.ai_delete_conversation = remove
        assert failed.status_code == 503
        meta, *_rest = await ask(client, message="More", conversation_id=found)
        assert meta["conversation_reset"] is False
        assert len((await client.get(f"/api/ai/conversations/{found}")).json()["messages"]) == 4

    support.run(app, body)


def test_a_conversation_of_an_older_version_still_opens():
    app = _start()
    Store().close()
    with sqlite3.connect(db_path()) as conn:
        conn.execute("ALTER TABLE ai_messages DROP COLUMN meta")
        conn.execute("INSERT INTO ai_conversations VALUES ('old', '2024', '2024', 'Hello')")
        conn.executemany("INSERT INTO ai_messages (conversation_id, ts, role, content)"
                         " VALUES ('old', '2024', ?, ?)",
                         [("user", "Hello"), ("assistant", "Hi.")])

    async def body(client):
        stored = (await client.get("/api/ai/conversations/old")).json()
        assert [row["content"] for row in stored["messages"]] == ["Hello", "Hi."]
        assert stored["messages"][1]["meta"] is None
        meta, *_rest = await ask(client, message="Go on", conversation_id="old")
        assert meta["history_messages"] == 2

    support.run(app, body)


def test_earlier_answers_about_the_car_need_the_same_consent_as_its_data():
    app = _start(lambda request: support.openai_text("Your P0300 is a misfire."))
    scan({"7E0": [("P0300", "8B")]})

    async def body(client):
        meta, _done, _answer, _events = await ask(client, message="hello")
        support.serve(lambda request: support.openai_text("Hi."))
        AIConfig(provider="openai_compat", model="m", base_url=REMOTE).save()
        meta, _done, _answer, _events = await ask(client, message="more",
                                                  conversation_id=meta["conversation_id"])
        assert meta["history_withheld"] is True and meta["context"] == "withheld"
        assert "P0300" not in support.wire()

    support.run(app, body)


# --------------------------------------------------------------------------- #
# evidence
# --------------------------------------------------------------------------- #
def test_evidence_is_the_newest_session_that_read_codes():
    app = _start()
    codes = scan({"7E0": [("P0300", "8B")], "747": "no_response"})
    scan(command="pids")  # opening the live screen makes a newer, empty session

    async def body(client):
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/diagnose")
        assert meta["evidence"]["session_id"] == codes and meta["evidence"]["started_at"]
        found = _item(support.bodies()[0], "E5")
        assert found["codes_total"] == 1
        assert found["module_codes"][0]["code"] == "P0300"
        assert found["module_codes"][0]["state"] == "active"
        assert [row["module"] for row in found["modules_not_read"]] == ["747"]
        response = await client.post("/api/ai/tasks/diagnose", json={"session_id": 999},
                                     headers=support.HEADERS)
        assert response.status_code == 404

    support.run(app, body)


#: A finished scan of both networks in which every vital module is clean.
CLEAN = {"7E0": [], "744": [], "747": [], "75A": []}


def _set(session: int, *, days: float | None = None, **columns) -> None:
    """Change how a stored session was made: its age, its arguments, its VIN."""
    if days is not None:
        columns["started_at"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = sqlite3.connect(db_path())
    for name, value in columns.items():
        value = json.dumps(value) if isinstance(value, dict) else value
        conn.execute(f"UPDATE sessions SET {name} = ? WHERE id = ?", (value, session))
    conn.commit()
    conn.close()


def test_an_engine_read_does_not_hide_the_module_scan():
    app = _start(lambda request: support.openai_text("See above."))
    full = scan({**CLEAN, "747": [("C0031", "8B")]}, vin=None)   # the web scan stores no VIN
    _set(full, days=3, args={"bus": "both", "start": "700", "end": "7FF"})
    engine = scan(generic={"stored": ["P0171"], "pending": [], "permanent": []}, command="dtc")

    async def body(client):
        meta, _done, answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        assert meta["verdict"]["level"] == "DO_NOT_DRIVE" and "C0031" in answer
        used = {row["what"]: row for row in meta["evidence"]["sources"]}
        assert used["Module codes"]["session_id"] == full
        assert used["Module codes"]["age"] == "3 days ago" and not used["Module codes"]["gaps"]
        assert used["Engine codes"]["session_id"] == engine
        assert any("3 days ago" in note for note in meta["evidence"]["notes"])
        assert any("which car" in note for note in meta["evidence"]["notes"])
        assert "3 days ago" in answer, "an old scan was presented as current"
        request = support.bodies()[-1]
        found = _item(request, "E5")
        assert found["codes_total"] == 2 and found["generic_obd_codes"][0]["code"] == "P0171"
        assert found["module_codes"][0]["code"] == "C0031"
        assert "3 days ago" in json.dumps(_item(request, "E3"))
        await ask(client, "/api/ai/tasks/report")
        assert len(_item(support.bodies()[-1], "E8")["modules"]) == 4
        # A session the user names is used as it is.
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip",
                                                  session_id=engine)
        assert [row["what"] for row in meta["evidence"]["sources"]] == ["Engine codes"]
        assert meta["verdict"]["level"] == "ATTENTION"

    support.run(app, body)
    # The tools of the model see the same reads.
    tools = CacheToolBackend()
    assert tools.call("read_generic_dtcs", {})["session_id"] == engine
    assert tools.call("read_module_dtcs", {"module": "747"})["codes_total"] == 1


def test_two_cars_are_never_mixed():
    app = _start()
    scan({"747": [("C0031", "8B")]})
    scan(generic={"stored": []}, vin=OTHER_VIN, command="dtc")

    async def body(client):
        meta, _done, _answer, _events = await ask(client, message="codes?")
        assert "C0031" not in _pack(support.bodies()[-1])
        assert [row["what"] for row in meta["evidence"]["sources"]] == ["Engine codes"]
        assert any("not read" in gap for gap in meta["verdict"]["missing"])
        # Without a VIN, between two cars, it is not known whose scan it is.
        scan(generic={"stored": []}, command="dtc")
        scan({"747": [("C0031", "8B")]}, vin=None)
        scan(generic={"stored": []}, vin=OTHER_VIN, command="dtc")
        meta, _done, _answer, _events = await ask(client, message="codes?")
        assert "C0031" not in _pack(support.bodies()[-1])
        assert any("not known which car" in note for note in meta["evidence"]["notes"])

    support.run(app, body)


def test_a_narrower_scan_does_not_hide_an_older_problem():
    app = _start()
    first = scan({**CLEAN, "747": [("C0031", "8B")]})
    _set(first, days=2, args={"bus": "both"})
    second = scan({"7E0": []})
    _set(second, args={"bus": "can-c", "module": "7E0"})

    async def body(client):
        meta, _done, answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        assert meta["verdict"]["level"] == "DO_NOT_DRIVE"
        assert "Not read again since" in answer and "2 days ago" in answer
        used = meta["evidence"]["sources"][0]
        assert used["session_id"] == second
        assert "only the main network (can-c) was scanned" in used["gaps"]
        assert "only module 7E0 was read" in used["gaps"]
        assert _item(support.bodies()[-1], "E7")[0]["module_codes"][0]["code"] == "C0031"
        # A scan that was stopped says so; a whole one replaces what was known.
        third = scan(CLEAN)
        _set(third, args={"bus": "both"}, status="cancelled")
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        assert meta["verdict"]["level"] == "INCOMPLETE"
        assert "did not finish" in meta["evidence"]["sources"][0]["gaps"][0]
        # One in which nothing answered does not replace anything, but is mentioned.
        scan({"7E0": "no_response"})
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        assert meta["evidence"]["session_id"] == third
        assert any("could not read any module" in note for note in meta["evidence"]["notes"])

    support.run(app, body)


def test_an_engine_read_from_before_a_module_scan_is_not_current():
    app = _start()
    engine = scan(generic={"stored": ["P0300"], "pending": [], "permanent": []}, command="dtc")
    full = scan(CLEAN)

    async def level(client):
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        return meta["verdict"]

    async def body(client):
        assert (await level(client))["level"] == "DO_NOT_DRIVE", "both are from the same visit"
        _set(engine, days=5)
        found = await level(client)
        assert found["level"] == "INCOMPLETE"
        assert any("5 days ago" in gap for gap in found["missing"]), (found, full)

    support.run(app, body)


def test_comparing_skips_reads_of_the_engine_only():
    app = _start()
    first = scan({"747": [("C0031", "8B")]}, vin=None)
    scan(generic={"stored": []}, command="dtc")
    last = scan({"747": []}, vin=None)
    scan(generic={"stored": []}, command="dtc")

    async def body(client):
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/compare")
        compared = meta["evidence"]["compared"]
        assert (compared["before"]["session_id"], compared["after"]["session_id"]) == (first, last)
        diff = _item(support.bodies()[-1], "E6")
        assert [row["code"] for row in diff["dtcs"]["cleared"]] == ["C0031"]

    support.run(app, body)


def test_codes_that_were_not_read_are_unknown_not_zero():
    app = _start()
    scan({"7E0": "no_response"})

    async def body(client):
        await ask(client, "/api/ai/tasks/diagnose")
        assert _item(support.bodies()[0], "E5")["codes_total"] is None

    support.run(app, body)


def test_a_big_scan_reaches_the_model_whole():
    app = _start()
    ids = ["7E0", "7E1", "7E2", "7E7", "744", "747", "75A", "742", "7BE", "760"]
    scan({rid: [(f"U{number:04X}", "8B") for number in range(index * 6, index * 6 + 6)]
          for index, rid in enumerate(ids)})

    async def body(client):
        await ask(client, "/api/ai/tasks/report")
        found = _item(support.bodies()[0], "E5")
        assert found["codes_total"] == 60 and len(found["module_codes"]) == 60
        assert len(_item(support.bodies()[0], "E8")["modules"]) == len(ids)

    support.run(app, body)


def test_comparing_defaults_to_the_last_two_scans_and_only_what_both_read():
    app = _start()
    scan({"7E0": [("P0171", "8B")]}, vin=OTHER_VIN)

    async def body(client):
        response = await client.post("/api/ai/tasks/compare", json={}, headers=support.HEADERS)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "nothing_to_compare"
        assert not support.sent

        first = scan({"7E0": [("P0300", "8B")], "747": [("C0040", "8B")]})
        scan({"7E0": [("P0171", "8B")]}, vin=OTHER_VIN)  # another car in between
        last = scan({"7E0": [("P0301", "8B")], "747": "no_response"})
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/compare")
        assert meta["evidence"]["session_id"] == last
        diff = _item(support.bodies()[0], "E6")
        assert diff["before"]["session_id"] == first and diff["after"]["session_id"] == last
        assert [row["code"] for row in diff["dtcs"]["cleared"]] == ["P0300"]
        assert [row["code"] for row in diff["dtcs"]["appeared"]] == ["P0301"]
        # The brake module did not answer the second time: that is not "cleared".
        assert [row["module"] for row in diff["not_compared"]] == ["747"]
        for payload in ({"a": first}, {"a": first, "b": 999}):
            response = await client.post("/api/ai/tasks/compare", json=payload,
                                         headers=support.HEADERS)
            assert response.status_code in (400, 404), response.text

    support.run(app, body)


def test_the_preview_shows_what_is_really_sent():
    app = _start()
    scan({"7E0": [("P0300", "8B")]})

    def comparable(messages):
        # The fence's nonce is new for every request, on purpose.
        return [(message["role"], re.sub(r'nonce="\w+"', "", message["content"]))
                for message in messages if message["role"] != "system"]

    async def body(client):
        meta, _done, _answer, _events = await ask(client, message="first")
        query = {"message": "second", "conversation_id": meta["conversation_id"]}
        preview = (await client.get("/api/ai/what-will-be-sent", params=query)).json()
        await ask(client, **query)
        assert comparable(preview["messages"]) == comparable(support.bodies()[-1]["messages"])
        assert "P0300" in preview["context_pack"] and preview["evidence"]["session_id"]
        assert preview["tools"] == []
        with_tools = (await client.get("/api/ai/what-will-be-sent",
                                       params={**query, "tools": True})).json()
        assert len(with_tools["tools"]) == 22
        AIConfig(provider="openai_compat", model="m", base_url=REMOTE).save()
        withheld = (await client.get("/api/ai/what-will-be-sent",
                                     params={"message": "x", "tools": True})).json()
        assert withheld["context_pack"] is None and withheld["tools"] == []

    support.run(app, body)


def test_no_vin_leaves_on_any_path():
    """The pack, a tool result and the history, with the VIN stored in several forms."""
    pairs = VIN.encode().hex(" ").upper()
    app = _start(_scripted(
        support.openai_call("search_db", {"table": "readings"}),
        support.openai_call("search_db", {"table": "events"}),
        support.openai_text(f"The VIN is {VIN.lower()}."), support.openai_text("Bye.")),
        url=REMOTE, send_bus_data_to_remote=True)
    session = scan({"7E0": [("P0300", "8B")]})
    store = Store()
    store.add_reading(session, VIN, "can-c", "7E0", "F190", "VIN", pairs, VIN, "ok",
                      f"7E8 10 14 62 F1 90 {pairs[:8]}\n7E8 21 {pairs[9:29]}\n"
                      f"7E8 22 {pairs[30:]}")
    store.event(session, "raw", "22F190", {"lines": [f"7E8 21 {pairs[9:29]}",
                                                     f"7E8 22 {pairs[30:]}"]})
    store.close()

    async def body(client):
        meta, _done, answer, _events = await ask(client, message=f"My VIN is {VIN}", tools=True)
        await ask(client, message="bye", conversation_id=meta["conversation_id"])
        assert VIN.lower() not in answer.lower()
        assert len(support.sent) == 4
        out = support.wire().upper()
        for part in (VIN, VIN[-6:], pairs[-17:], pairs[9:29],
                     pairs.replace(" ", "")[-12:]):
            assert part not in out, part

    support.run(app, body)


def test_the_model_can_use_the_name_it_was_given_for_the_vin():
    asked = {}

    def handler(request):
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            asked["result"] = messages[-1]["content"]
            return support.openai_text("Done.")
        name = json.loads(request.content)["messages"][1]["content"]
        start = name.index("VIN-")
        return support.openai_call("list_sessions", {"vin": name[start:start + 14]})

    app = _start(handler)
    scan({"7E0": []})

    async def body(client):
        await ask(client, message="sessions?", tools=True)
        assert "dtc-all" in asked["result"] and VIN not in asked["result"]

    support.run(app, body)


# --------------------------------------------------------------------------- #
# the pre-trip verdict
# --------------------------------------------------------------------------- #
def test_the_pretrip_verdict_is_computed_and_the_model_cannot_soften_it():
    app = _start(lambda request: support.openai_text("Verdict: READY. It is safe to drive."))
    scan({"7E0": [("P0300", "8B")]})

    async def body(client):
        meta, done, answer, events = await ask(client, "/api/ai/tasks/pretrip")
        assert meta["verdict"]["level"] == done["verdict"]["level"] == "DO_NOT_DRIVE"
        assert answer.startswith("**Verdict: DO NOT DRIVE**")
        assert "verdict_conflict" in [event["data"].get("code") for event in events]
        # It is there even if the model fails.
        support.serve(lambda request: httpx.Response(401, json={}))
        _meta, done, answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        assert answer.startswith("**Verdict: DO NOT DRIVE**")
        assert done["finish_reason"] == "error" and done["truncated"] is True

    support.run(app, body)


def test_the_pretrip_check_is_never_ready_on_missing_reads():
    app = _start()

    async def level(client, **payload):
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip", **payload)
        return meta["verdict"]["level"]

    async def body(client):
        assert await level(client) == "INCOMPLETE"          # nothing was ever read
        scan({"7E0": "no_response"})
        assert await level(client) == "INCOMPLETE"          # it was tried and failed
        scan({"7E0": [], "744": [], "747": [], "75A": []},
             generic={"stored": [], "pending": [], "permanent": []})
        assert await level(client) == "INCOMPLETE"          # readiness is not stored
        scan({"7BE": [("B1473", "8B")]})
        assert await level(client) != "DO_NOT_DRIVE"        # a speaker is not an airbag
        checks = {"dtcs": {"modules": [{"request_id": "7E0", "status": "ok",
                                        "dtcs": support.codes(("P0300", "8B"))}]}}
        assert await level(client, checks=checks) == "DO_NOT_DRIVE"
        response = await client.post("/api/ai/tasks/pretrip", headers=support.HEADERS,
                                     json={"checks": {"dtcs": {"modules": [1, 2]}}})
        assert response.status_code == 400

    support.run(app, body)


def test_an_old_code_of_a_module_that_cannot_report_any_more_is_not_forgotten():
    app = _start()
    first = scan({**CLEAN, "7BF": [("B1473", "8B")]})
    _set(first, days=2, args={"bus": "both"})
    replies = [{"bus": "can-c", "request_id": rid, "status": "ok", "dtcs": []} for rid in CLEAN]
    radio = {"bus": "can-ihs", "request_id": "7BF", "status": "not_supported", "raw": "7F1911",
             "dtcs": []}
    clean = {"generic": {"stored": [], "pending": [], "permanent": []},
             "readiness": {"available": True, "mil": False, "monitors": []}}

    async def level(client, modules):
        found = {"modules": modules, "buses": ["can-c", "can-ihs"], "range": ["700", "7FF"]}
        meta, _done, answer, _events = await ask(client, "/api/ai/tasks/pretrip", checks={
            **clean, "discovery": found, "dtcs": found},
            checks_at=datetime.now(timezone.utc).isoformat())
        return meta["verdict"]["level"], answer

    async def body(client):
        assert (await level(client, [*replies, {**radio, "status": "ok"}]))[0] == "READY"
        # The check stores its own scan, which is a whole one, before it is judged.
        for _ in range(2):
            found, answer = await level(client, [*replies, radio])
            assert found == "ATTENTION" and "B1473" in answer, answer
            _set(scan({**CLEAN, "7BF": "not_supported"}), args={"bus": "both"})
        # Once the radio was read without a code, the old one is over.
        _set(scan({**CLEAN, "7BF": []}), args={"bus": "both"})
        assert (await level(client, [*replies, radio]))[0] == "READY"

    support.run(app, body)


def _conflicts(events: list) -> list[dict]:
    return [event["data"] for event in events if event["data"].get("code") == "verdict_conflict"]


def test_a_follow_up_cannot_take_the_verdict_back():
    app = _start(lambda request: support.openai_text("Your car is safe to drive."),
                 persist_conversations=True)
    scan({**CLEAN, "747": [("C0031", "8B")]})

    async def body(client):
        meta, _done, _answer, _events = await ask(client, "/api/ai/tasks/pretrip")
        again = {"conversation_id": meta["conversation_id"]}
        for path in ("/api/ai/chat", "/api/ai/tasks/diagnose"):
            meta, done, answer, events = await ask(client, path, message="So I can go?", **again)
            assert _conflicts(events)[0]["level"] == done["verdict"]["level"] == "DO_NOT_DRIVE"
            assert "C0031" in _conflicts(events)[0]["reasons"][0]
            assert not answer.startswith("**Verdict") and meta["show_verdict"] is False
        assert _item(support.bodies()[-1], "E9")["level"] == "DO_NOT_DRIVE"
        # A new conversation starts with a question: the verdict is news, so it is shown.
        meta, _done, answer, events = await ask(client, message="Can I go?")
        assert meta["show_verdict"] is True and _conflicts(events)
        # Reading one other module does not take the brake fault back.
        _set(scan({"7E0": []}), args={"bus": "can-c", "module": "7E0"})
        _meta, _done, _answer, events = await ask(client, message="And now?", **again)
        assert _conflicts(events)[0]["level"] == "DO_NOT_DRIVE"
        # Nor does withholding the car's data, also after a restart.
        AIConfig(provider="openai_compat", model="m", base_url=REMOTE,
                 persist_conversations=True).save()
        for _ in range(2):
            meta, _done, _answer, events = await ask(client, message="And now?", **again)
            assert meta["context"] == "withheld" and "C0031" not in support.wire().split(REMOTE)[-1]
            assert _conflicts(events)[0]["level"] == "DO_NOT_DRIVE"
            app.state.ai_memory.clear()
        # A new scan of the whole car does.
        AIConfig(provider="openai_compat", model="m", base_url=LOCAL).save()
        _set(scan(CLEAN), args={"bus": "both"})
        meta, _done, _answer, events = await ask(client, message="And now?", **again)
        assert meta["verdict"]["level"] == "INCOMPLETE"  # the self-tests are not stored

    support.run(app, body)


def test_a_verdict_does_not_pass_to_another_car():
    """Not a clean bill for a car with a brake fault, nor the fault for a clean car."""
    from pacifica_obd.web.ai import backend, evidence

    scan({**CLEAN, "747": [("C0031", "8B")]}, vin=OTHER_VIN)
    faulty = Store()
    bad_id = faulty.sessions(1)[0]["id"]

    def verdict_of(**kwargs):
        cache = backend.CacheToolBackend(AIConfig(provider="fake", model="fake-1"))
        return evidence.gather(cache, faulty, None, **kwargs)

    danger = verdict_of().verdict
    assert danger["level"] == "DO_NOT_DRIVE", danger
    scan(CLEAN)
    now = verdict_of(earlier=danger).verdict
    assert now["level"] == "INCOMPLETE" and "C0031" not in str(now), now
    ready = {"level": "READY", "reasons": [], "missing": [], "full": True,
             "at": "2999-01-01T00:00:00+00:00", "session_id": faulty.sessions(1)[0]["id"]}
    assert verdict_of(earlier=ready, session_id=bad_id).verdict["level"] == "DO_NOT_DRIVE"
    faulty.close()


def test_a_safety_flag_outweighs_a_ready_verdict():
    from pacifica_obd.web.ai.chat import ChatEngine
    from pacifica_obd.web.ai.fake import FakeProvider

    engine = ChatEngine(FakeProvider(), config=AIConfig(provider="fake", model="fake-1"),
                        verdict={"level": "READY", "reasons": []}, flags=["brake fault"])
    assert engine.conflict("Your car is safe to drive.")
    engine.flags = []
    assert not engine.conflict("Your car is safe to drive.")


def test_a_check_and_a_scan_are_judged_by_their_dates():
    app = _start(lambda request: support.openai_text("Your car is safe to drive."))
    clean = {"modules": [{"request_id": rid, "bus": "can-c", "status": "ok", "dtcs": []}
                         for rid in CLEAN], "buses": ["can-c", "can-ihs"], "cancelled": False}
    checks = {"discovery": clean, "dtcs": clean, "readiness": {"available": True, "monitors": []},
              "generic": support.generic_codes(stored=[], pending=[], permanent=[])}
    now = datetime.now(timezone.utc)

    async def body(client):
        async def pretrip(**payload):
            return await ask(client, "/api/ai/tasks/pretrip", checks=checks, **payload)

        _set(scan(CLEAN, vin=None), args={"bus": "both"}, days=0.1)
        meta, _done, _answer, events = await pretrip(checks_at=now.isoformat())
        assert meta["verdict"]["level"] == "READY" and not _conflicts(events)
        # Nothing new was read since: the follow-up is still about that check.
        meta, _done, _answer, events = await ask(client, message="Sure?",
                                                 conversation_id=meta["conversation_id"])
        assert meta["verdict"]["level"] == "READY" and not _conflicts(events)
        # A scan that is newer than the check, or may be, is not hidden by it.
        scan({"747": [("C0031", "8B")]}, vin=None)
        again = {"conversation_id": meta["conversation_id"]}
        _meta, _done, _answer, events = await ask(client, message="Sure?", **again)
        assert _conflicts(events)[0]["level"] == "DO_NOT_DRIVE"
        for payload in ({"checks_at": now.isoformat()}, {}):
            meta, _done, _answer, _events = await pretrip(**payload)
            assert meta["verdict"]["level"] == "DO_NOT_DRIVE", payload
        # The same for the engine codes the Dashboard reads by itself.
        later = (datetime.now(timezone.utc)).isoformat()
        meta, _done, _answer, _events = await pretrip(checks_at=later)
        assert meta["verdict"]["level"] == "READY"
        scan(generic={"stored": ["P0300"], "pending": [], "permanent": []}, command="dtc")
        meta, _done, _answer, _events = await pretrip(checks_at=later)
        assert meta["verdict"]["level"] == "DO_NOT_DRIVE"

    support.run(app, body)


# --------------------------------------------------------------------------- #
# how a turn ends
# --------------------------------------------------------------------------- #
def test_the_tool_loop_always_ends_with_an_answer():
    def handler(request):
        body = json.loads(request.content)
        if body.get("tool_choice") == "none":
            return support.openai_text("Here is what I found.")
        return support.openai_call("list_sessions", {}, call_id=f"c{len(support.sent)}")

    app = _start(handler)

    async def body(client):
        _meta, done, answer, _events = await ask(client, message="look", tools=True)
        assert answer == "Here is what I found." and done["finish_reason"] == "stop"
        assert len(support.sent) == 4, "three rounds of tools, then the answer"
        for message in support.bodies()[-1]["messages"]:
            assert message.get("content") or message.get("tool_calls"), "an empty turn"

    support.run(app, body)


def test_a_cut_off_answer_says_so():
    broken = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=support.sse(
        {"choices": [{"index": 0, "delta": {"content": "do not drive if"}}]}))
    cases = ((support.openai_text("All of it."), "stop", False),
             (support.openai_text("do not drive if", finish="length"), "length", True),
             (broken, "incomplete", True))
    for response, reason, truncated in cases:
        app = _start(lambda request, response=response: response)

        async def body(client, reason=reason, truncated=truncated):
            _meta, done, _answer, _events = await ask(client, message="hi")
            assert (done["finish_reason"], done["truncated"]) == (reason, truncated), done

        support.run(app, body)


def test_a_stopped_turn_is_still_counted_and_remembered():
    from types import SimpleNamespace

    from pacifica_obd.web.ai.config import AIConfig as Config
    from pacifica_obd.web.ai.keys import KeyStore
    from pacifica_obd.web.routes import ai as routes

    app = _start(lambda request: support.openai_text("One two ", "three four " * 40))

    async def connected():
        return False

    async def body(_client):
        request = SimpleNamespace(app=app, is_disconnected=connected)
        config, store, asked = Config.load(), KeyStore(), routes._Question(message="count")
        turn = await routes._prepare(request, config, store, asked,
                                     routes._provider_or_400(config, store))
        events = routes._run_turn(request, config, store, asked, turn)
        async for event, _data in events:
            if event == "token":
                break  # the user presses Stop: the server closes the stream
        await events.aclose()
        kept = routes._memory(request).get(turn.conversation.id)
        assert kept.messages[0]["content"] == "count" and kept.messages[1]["content"]
        assert kept.tokens > 0
        db = Store()
        assert len(db.query("SELECT id FROM ai_usage")) == 1
        db.close()

    support.run(app, body)


def test_costs_are_per_model_and_unknown_is_not_free():
    assert estimate_cost("gpt-4o-mini", 1000, 1000) < estimate_cost("gpt-4o", 1000, 1000)
    assert estimate_cost("some-unknown-model", 1000, 1000) is None
    assert estimate_cost("anything", 1000, 1000, local=True) == 0.0
    app = _start(lambda request: support.openai_text("Hi.", usage=False), url=REMOTE)

    async def body(client):
        _meta, done, _answer, _events = await ask(client, message="hi")
        assert done["usd_estimate"] is None
        assert done["input_tokens"] > 0 and done["output_tokens"] > 0  # estimated

    support.run(app, body)


def test_without_a_provider_the_error_says_so_first():
    support.clean_env()

    async def body(client):
        response = await client.post("/api/ai/tasks/diagnose", json={}, headers=support.HEADERS)
        assert response.json()["error"]["code"] == "no_provider"

    support.run(support.make_app(), body)


def test_the_preview_with_check_results_shows_what_is_really_sent():
    app = _start()
    scan({"7E0": [("P0300", "8B")]})

    def comparable(messages):
        return [(message["role"], re.sub(r'nonce="\w+"', "", message["content"]))
                for message in messages if message["role"] != "system"]

    # Unlike the stored scan, the check just found a brake code and read everything else.
    checks = {"discovery": {"modules": [{"request_id": "747", "bus": "can-c"}]},
              "dtcs": {"modules": [{"request_id": "747", "bus": "can-c", "status": "ok",
                                    "dtcs": support.codes(("C0035", "8B"))}]},
              "generic": support.generic_codes(stored=[], pending=[], permanent=[]),
              "readiness": None}

    async def body(client):
        payload = {"message": "Can I go?", "checks": checks}
        preview = (await client.post("/api/ai/what-will-be-sent", headers=support.HEADERS,
                                     json={**payload, "task": "pretrip"})).json()
        assert not support.bodies(), "a preview contacted the provider"
        await ask(client, "/api/ai/tasks/pretrip", **payload)
        assert comparable(preview["messages"]) == comparable(support.bodies()[-1]["messages"])
        assert "DO_NOT_DRIVE" in preview["context_pack"] and "C0035" in preview["context_pack"]
        assert preview["problem"] is None
        broken = (await client.post("/api/ai/what-will-be-sent", headers=support.HEADERS,
                                    json={"task": "pretrip", "checks": {"dtcs": "x"}})).json()
        assert "checks" in broken["problem"], broken["problem"]
        # What would be refused says so.
        AIConfig(provider="openai_compat", model="m", base_url=REMOTE).save()
        refused = (await client.post("/api/ai/what-will-be-sent", headers=support.HEADERS,
                                     json={**payload, "task": "pretrip"})).json()
        assert refused["context_pack"] is None and "remote" in refused["problem"]

    support.run(app, body)


def test_a_database_with_byte_vins_serves_the_assistant_and_leaks_nothing():
    app = _start()
    part = VIN[1:]                     # an older version stored it as bytes, cut short
    scan({"7E0": [("P0300", "8B")]}, vin=part, command="scan")
    conn = sqlite3.connect(db_path())
    for table in ("vehicles", "sessions", "modules", "dtcs", "dtc_reads"):
        conn.execute(f"UPDATE {table} SET vin = CAST(vin AS BLOB)")
    conn.commit()
    conn.close()

    async def body(client):
        _meta, _done, _answer, _events = await ask(client, message="hello")
        assert part not in support.wire()
        report = await client.post("/api/reports/from-session", headers=support.HEADERS,
                                   json={"session_id": 1})
        assert report.status_code == 200, report.text
        for tool, args in (("list_sessions", {}), ("search_db", {"table": "vehicles"}),
                           ("search_db", {"table": "dtcs"}), ("get_session", {"session_id": 1})):
            result = CacheToolBackend().call(tool, args)
            assert part not in str(result) and "<VIN:redacted" in str(result), tool

    support.run(app, body)
    # Starting the server again brings the rows up to date for every screen.
    support.make_app().state.worker.stop()
    store = Store(readonly=True)
    assert len(store.vehicle_summary(part)["dtcs"]) == 1
    store.close()


def test_nothing_is_stored_with_recording_off():
    app = _start(persist_conversations=True)
    os.environ["PACIFICA_OBD_NO_LOG"] = "1"

    async def body(client):
        assert (await client.get("/api/ai/config")).json()["recording"] is False
        await ask(client, message="hello")
        listing = (await client.get("/api/ai/conversations")).json()
        assert listing["conversations"] == []
        deleted = await client.delete("/api/ai/conversations", headers=support.HEADERS)
        assert deleted.status_code == 200
        assert not db_path().exists(), "--no-log means nothing is recorded"

    support.run(app, body)


if __name__ == "__main__":
    support.run_tests(globals(), "AI conversation")
