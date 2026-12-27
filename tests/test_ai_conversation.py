"""A whole assistant turn: memory, evidence, the tool loop and how an answer ends.

The provider is an in-process stand-in, so these checks see exactly what is sent.

    uv run --extra web python tests/test_ai_conversation.py
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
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
