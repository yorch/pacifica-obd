"""A provider key only ever goes to the address it was saved for.

Every route that can contact a provider is tried with every way the address or the
provider can change underneath a stored key. All requests are answered in-process.

    uv run --extra web python tests/test_ai_keys_endpoint.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

import ai_support as support  # noqa: E402
from pacifica_obd.web.ai.config import AIConfig  # noqa: E402
from pacifica_obd.web.ai.keys import KeyStore  # noqa: E402

KEY = "odd-shaped-key-123456"
PROXY = "https://proxy.example/v1"
OTHER = "https://other.example/v1"


def _answer(request):
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "m"}]})
    return support.openai_text("Hello.")


def _start(**env):
    support.clean_env(**env)
    support.serve(_answer)
    return support.make_app()


async def _put(client, **patch):
    response = await client.put("/api/ai/config", json=patch, headers=support.HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


async def _key(client, provider, key=KEY, **extra):
    response = await client.post("/api/ai/keys", headers=support.HEADERS,
                                 json={"provider": provider, "key": key, **extra})
    assert response.status_code == 200, response.text
    return response.json()


async def _try_everything(client):
    """Every request that contacts the configured provider."""
    await client.post("/api/ai/chat", params={"collect": 1}, json={"message": "hi"},
                      headers=support.HEADERS)
    await client.get("/api/ai/models", params={"refresh": 1})
    await client.post("/api/ai/test", json={}, headers=support.HEADERS)


def test_a_key_does_not_follow_a_changed_address():
    app = _start()

    async def body(client):
        await _put(client, provider="openai_compat", model="m", base_url=PROXY)
        await _key(client, "openai_compat")
        await _try_everything(client)
        assert support.sent and support.wire().count(KEY) == len(support.sent)

        support.serve(_answer)
        config = await _put(client, base_url=OTHER)
        assert config["key_notice"], "the screen has to say why the key is not used"
        await _try_everything(client)
        assert support.sent, "an endpoint whose key is optional still works without one"
        assert KEY not in support.wire()

        # Going back needs no new key; entering it again binds it to the new address.
        support.serve(_answer)
        assert (await _put(client, base_url=PROXY + "/"))["key_notice"] is None
        await _put(client, base_url=OTHER)
        await _key(client, "openai_compat")
        await _try_everything(client)
        assert KEY in support.wire()

    support.run(app, body)


def test_a_required_key_for_another_address_stops_the_request():
    app = _start()

    async def body(client):
        await _key(client, "anthropic")
        config = await _put(client, base_url=OTHER)
        assert config["state"] == "provider_without_key" and config["state_reason"]
        await _try_everything(client)
        assert not support.sent
        response = await client.post("/api/ai/chat", json={"message": "hi"},
                                     headers=support.HEADERS)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "key_for_other_address"

    support.run(app, body)


def test_testing_another_provider_uses_its_own_address():
    app = _start()

    async def body(client):
        await _put(client, provider="openai_compat", model="m", base_url=PROXY)
        await _key(client, "anthropic")
        support.serve(_answer)
        for payload in ({"provider": "anthropic"},
                        {"provider": "anthropic", "base_url": PROXY},
                        {"provider": "anthropic", "model": "m", "base_url": OTHER}):
            await client.post("/api/ai/test", json=payload, headers=support.HEADERS)
        assert {request.url.host for request in support.sent} == {"api.anthropic.com"}

    support.run(app, body)


def test_clearing_then_selecting_a_provider_does_not_keep_the_old_address():
    app = _start()

    async def body(client):
        await _put(client, provider="openai_compat", model="m", base_url=PROXY)
        await _key(client, "anthropic")
        cleared = await _put(client, provider=None)
        assert not cleared["base_url"] and not cleared["model"]
        chosen = await client.post("/api/ai/select", json={"provider": "anthropic"},
                                   headers=support.HEADERS)
        assert chosen.json()["effective_base_url"] == "https://api.anthropic.com"

    support.run(app, body)


def test_an_environment_provider_does_not_inherit_the_files_address():
    app = _start(PACIFICA_OBD_AI_PROVIDER="anthropic", ANTHROPIC_API_KEY=KEY)
    AIConfig(provider="openai_compat", model="gpt-x", base_url=PROXY).save()

    async def body(client):
        config = (await client.get("/api/ai/config")).json()
        assert config["effective_base_url"] == "https://api.anthropic.com"
        assert "gpt-x" not in json.dumps(config)
        await _try_everything(client)
        assert {request.url.host for request in support.sent} == {"api.anthropic.com"}

    support.run(app, body)


def test_an_environment_key_is_not_sent_to_a_saved_address():
    """A vendor key exported for another program must not go to a gateway in the file."""
    app = _start(OPENAI_API_KEY=KEY)
    AIConfig(provider="openai", model="m", base_url=OTHER).save()

    async def body(client):
        await _try_everything(client)
        assert KEY not in support.wire()

    support.run(app, body)
    # Naming both in the environment is how to use such a key with a gateway.
    os.environ["PACIFICA_OBD_AI_PROVIDER"] = "openai"
    os.environ["PACIFICA_OBD_AI_BASE_URL"] = OTHER
    assert KeyStore().key_for("openai", OTHER) == KEY
    assert KeyStore().key_for("openai", PROXY) is None


def test_a_key_file_from_an_earlier_version_keeps_working_at_its_address():
    home = support.clean_env()
    path = Path(home) / "ai.json"
    path.write_text(json.dumps({"provider": "openai_compat", "model": "m", "base_url": PROXY,
                                "keys": {"openai_compat": KEY, "anthropic": "sk-ant-old-1234567"}}))
    path.chmod(0o600)
    assert KeyStore().key_for("openai_compat", PROXY) == KEY
    assert KeyStore().key_for("anthropic", "https://api.anthropic.com")
    assert KeyStore().key_for("anthropic", PROXY) is None
    # Changing the address in the file's own form must not take the old key along.
    AIConfig.load().patch({"base_url": OTHER}).save()
    assert KeyStore().key_for("openai_compat", OTHER) is None
    assert KeyStore().key_for("openai_compat", PROXY) == KEY


def test_an_address_typed_with_the_key_is_the_one_it_is_for():
    app = _start()

    async def body(client):
        await _key(client, "openai", base_url=PROXY)
        config = (await client.get("/api/ai/config")).json()
        assert config["provider"] == "openai" and config["effective_base_url"] == PROXY
        assert config["key_notice"] is None and config["state"] == "ready"

    support.run(app, body)


def test_a_wrong_key_or_an_unreachable_server_fails_the_connection_test():
    app = _start()

    async def body(client):
        await _key(client, "anthropic")
        for status, code in ((401, "auth"), (500, "unavailable")):
            support.serve(lambda request, status=status: httpx.Response(status, json={}))
            result = (await client.post("/api/ai/test", json={},
                                        headers=support.HEADERS)).json()
            assert result["ok"] is False and result["error"]["code"] == code, result
        support.serve(None)  # nobody answers
        result = (await client.post("/api/ai/test", json={}, headers=support.HEADERS)).json()
        assert result["ok"] is False, result
        listed = (await client.get("/api/ai/models")).json()
        assert listed["discovered"] == [], "a failure must not be kept as a model list"

    support.run(app, body)


def test_a_local_models_traffic_does_not_go_through_a_proxy():
    proxy = {"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
    for provider, url, proxied in (("ollama", "http://127.0.0.1:11434/v1", False),
                                   ("openai_compat", PROXY, True)):
        app = _start(**proxy)
        AIConfig(provider=provider, model="m", base_url=url).save()

        async def body(client):
            await _try_everything(client)

        support.run(app, body)
        assert support.sent
        assert {request.extensions["proxied"] for request in support.sent} == {proxied}, provider


def test_a_key_file_others_can_read_is_reported_not_a_server_error():
    app = _start()

    async def body(client):
        await _key(client, "anthropic")
        path = Path(os.environ["PACIFICA_OBD_HOME"]) / "ai.json"
        path.chmod(0o644)
        for response in (await client.get("/api/ai/config"),
                         await client.get("/api/ai/providers"),
                         await client.post("/api/ai/keys", headers=support.HEADERS,
                                           json={"provider": "openai", "key": KEY}),
                         await client.delete("/api/ai/keys/anthropic",
                                             headers=support.HEADERS)):
            assert response.status_code < 500, response.text
            assert response.json()["error"]["code"] == "key_store", response.text

    support.run(app, body)


def test_an_address_typed_with_a_key_replaces_the_saved_one():
    app = _start()

    async def body(client):
        await _put(client, provider="openai", model="m", base_url=OTHER)
        saved = await _key(client, "openai", base_url=PROXY)
        config = (await client.get("/api/ai/config")).json()
        assert saved["selected"] is True and config["state"] == "ready", config
        assert config["effective_base_url"] == PROXY and config["model"] == "m"
        # An address the environment sets cannot be replaced, so the key is no use there.
        os.environ["PACIFICA_OBD_AI_BASE_URL"] = OTHER
        saved = await _key(client, "openai", base_url=PROXY)
        assert saved["selected"] is False and "address" in saved["reason"], saved

    try:
        support.run(app, body)
    finally:
        os.environ.pop("PACIFICA_OBD_AI_BASE_URL", None)


if __name__ == "__main__":
    support.run_tests(globals(), "AI key-endpoint")
