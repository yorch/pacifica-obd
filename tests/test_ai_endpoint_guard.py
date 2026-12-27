"""A stored key may only ever be sent to the saved endpoint.

The connection test accepts a *candidate* configuration so a user can try a
provider before saving it. That is convenient and dangerous in exactly one case:
the server attaches the stored key for the provider, so a caller-supplied base URL
would turn "test my config" into "send my key wherever I say". The test refuses to
probe an endpoint that differs from the saved one **while a key is stored**; a
keyless endpoint (a local model) can still be probed before saving.

    uv run --extra web python tests/test_ai_endpoint_guard.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

import ai_support as support  # noqa: E402

HEADERS = {"X-Pacifica-Request": "1"}
SAVED = "https://api.anthropic.com"
EVIL = "https://attacker.example.com/v1"


def make_app():
    """A clean home, with the ambient AI env cleared so the test owns the config."""
    support.clean_env()
    # Nothing here may reach a real provider: this answers every request instead.
    support.serve(lambda request: httpx.Response(200, json={"data": [{"id": "some-model"}]}))
    return support.make_app()


run_async = support.run


async def _configure_anthropic(client) -> None:
    """Save Anthropic as the provider and give it a key — the owner's setup."""
    saved = await client.put("/api/ai/config", headers=HEADERS, json={
        "provider": "anthropic", "model": "claude-3-5-sonnet-latest",
        "base_url": SAVED})
    assert saved.status_code == 200, saved.text
    key = await client.post("/api/ai/keys", headers=HEADERS, json={
        "provider": "anthropic", "key": "sk-ant-test-0123456789abcdef"})
    assert key.status_code == 200, key.text


def test_an_unsaved_endpoint_is_refused_while_a_key_is_stored():
    app = make_app()

    async def body(client):
        await _configure_anthropic(client)
        config = (await client.get("/api/ai/config")).json()
        assert config["provider"] == "anthropic", config
        assert config["effective_base_url"] == SAVED, config["effective_base_url"]

        response = await client.post("/api/ai/test", headers=HEADERS, json={
            "provider": "anthropic", "base_url": EVIL, "probe": True})
        payload = response.json()
        assert payload["ok"] is False, payload
        assert payload["error"]["code"] == "endpoint_not_saved", payload
        assert any("save" in c["detail"].lower() for c in payload["checks"]), payload["checks"]
        assert not support.sent, "nothing may be sent to an address that is not saved"

    run_async(app, body)


def test_the_saved_endpoint_still_passes_the_guard():
    app = make_app()

    async def body(client):
        await _configure_anthropic(client)
        response = await client.post("/api/ai/test", headers=HEADERS, json={
            "provider": "anthropic", "base_url": SAVED, "probe": True})
        payload = response.json()
        assert payload["ok"] is True, payload
        assert [request.url.host for request in support.sent] == ["api.anthropic.com"]
        assert support.sent[0].headers["x-api-key"] == "sk-ant-test-0123456789abcdef"

    run_async(app, body)


def test_a_keyless_endpoint_can_still_be_probed_before_saving():
    """A local model has no credential to leak, so trying one first stays allowed."""
    app = make_app()

    async def body(client):
        response = await client.post("/api/ai/test", headers=HEADERS, json={
            "provider": "ollama", "base_url": "http://127.0.0.1:1/v1", "probe": True})
        payload = response.json()
        assert (payload.get("error") or {}).get("code") != "endpoint_not_saved", payload

    run_async(app, body)


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all AI endpoint-guard checks passed")
