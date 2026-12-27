"""Shared pieces of the AI checks: an isolated app, and transports that stay in-process.

Importing this module makes a real network request impossible for the whole test
process, so that no check can ever reach a provider: :func:`serve` answers instead.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402

from pacifica_obd.store import Store  # noqa: E402
from pacifica_obd.uds import dtc_state  # noqa: E402
from pacifica_obd.web.ai import providers  # noqa: E402
from pacifica_obd.web.app import create_app  # noqa: E402
from pacifica_obd.web.bus import BusWorker  # noqa: E402
from pacifica_obd.web.demo import demo_backend  # noqa: E402
from pacifica_obd.web.deps import default_store_factory  # noqa: E402
from pacifica_obd.web.settings import Settings  # noqa: E402

BASE = "http://127.0.0.1:8765"
HEADERS = {"X-Pacifica-Request": "1"}
VIN = "2C4RC1BG7MR000001"  # synthetic
OTHER_VIN = "2C4RC1BG7MR000002"

#: Every request a provider sent, as ``httpx.Request``.
sent: list[httpx.Request] = []
_handler = None


async def _in_process(self, request):
    if _handler is None:
        raise httpx.ConnectError("tests never use the network", request=request)
    request.extensions["proxied"] = "Proxy" in type(self._pool).__name__
    sent.append(request)
    return _handler(request)


httpx.AsyncHTTPTransport.handle_async_request = _in_process


# No check needs to sit out the pause before a retry.
providers.retry_backoff = lambda error, attempt: 0.0


def serve(handler) -> None:
    """Answer every provider request with ``handler(request) -> httpx.Response``."""
    global _handler
    _handler = handler
    sent.clear()


def bodies() -> list[dict]:
    """The JSON of every request that was sent."""
    return [json.loads(request.content) for request in sent if request.content]


def wire() -> str:
    """Everything that left the process: addresses, headers and bodies."""
    return "\n".join(f"{request.url} {dict(request.headers)} {request.content.decode()}"
                     for request in sent)


def sse(*chunks) -> bytes:
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()


def openai_text(*texts, finish="stop", usage=True) -> httpx.Response:
    """A streamed chat completion of an OpenAI-compatible server."""
    chunks = [{"choices": [{"index": 0, "delta": {"content": text}}]} for text in texts]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage:
        chunks.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    return httpx.Response(200, content=sse(*chunks) + b"data: [DONE]\n\n",
                          headers={"content-type": "text/event-stream"})


def openai_call(name: str, args: dict, call_id="call_1") -> httpx.Response:
    chunks = [{"choices": [{"index": 0, "delta": {"tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]
    return httpx.Response(200, content=sse(*chunks) + b"data: [DONE]\n\n",
                          headers={"content-type": "text/event-stream"})


def clean_env(**extra) -> str:
    """A new private home and no AI setting from the developer's machine."""
    for key in list(os.environ):
        if key.startswith("PACIFICA_OBD_") or key.endswith(("_API_KEY", "_PROXY", "_proxy")):
            os.environ.pop(key)
    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    os.environ.update(extra)
    return os.environ["PACIFICA_OBD_HOME"]


def make_app(**settings):
    """The app over a simulated car, without the demo's history: it starts empty."""
    worker = BusWorker(demo_backend(), bus="can-c")
    worker.store_factory = default_store_factory
    return create_app(Settings(**settings), worker=worker)


def run(app, fn):
    async def wrapper():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=BASE, timeout=30) as client:
            try:
                return await fn(client)
            finally:
                app.state.worker.stop()

    return asyncio.run(wrapper())


async def ask(client, path="/api/ai/chat", **payload) -> tuple[dict, dict, str, list]:
    """``(meta, done, answer, events)`` of one turn."""
    response = await client.post(path, params={"collect": 1}, json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert events[0]["event"] == "meta" and events[-1]["event"] == "done", events
    return events[0]["data"], events[-1]["data"], response.json()["answer"], events


def codes(*rows) -> list[dict]:
    """Module codes from ``(code, status byte)`` pairs."""
    return [{"code": code, "failure_type": "00", "status": status, "state": dtc_state(status),
             "flags": []} for code, status in rows]


def generic_codes(**lists) -> dict:
    """The result of a generic read; a list that is left out was not read."""
    kinds = ("stored", "pending", "permanent")
    return {**{kind: None if lists.get(kind) is None else
               [{"code": code, "description": None} for code in lists[kind]] for kind in kinds},
            "read": {kind: "no_response" if lists.get(kind) is None else "ok" for kind in kinds}}


def scan(modules=None, *, vin=VIN, generic=None, command="dtc-all") -> int:
    """Store one session; returns its id.

    ``modules`` maps a request id to ``(code, status byte)`` pairs, or to a status
    word when the read failed. ``generic`` holds the lists the generic read returned.
    """
    store = Store()
    try:
        session_id = store.start_session(command)
        if vin:
            store.upsert_vehicle(vin, make="Chrysler", model="Pacifica", year=2021)
        for rid, found in (modules or {}).items():
            failed = isinstance(found, str)
            store.add_module(session_id, vin, "can-c", {
                "request_id": rid, "response_id": "%03X" % (int(rid, 16) + 8),
                "kind": "positive"})
            store.add_dtcs(session_id, vin, "can-c", rid, [] if failed else codes(*found),
                           read_status=found if failed else "ok")
        if generic is not None:
            store.add_generic_codes(session_id, vin, generic_codes(**generic))
        store.finish_session(session_id, "ok", vin)
        return session_id
    finally:
        store.close()


def run_tests(namespace: dict, label: str) -> None:
    for name, func in sorted(namespace.items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print(f"all {label} checks passed")
