"""Live streams: they stop at once, end when nobody watches, and keep their errors.

    uv run --extra web python tests/test_web_live.py
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover
    print("the [web] extra is required: uv run --extra web python tests/test_web_live.py")
    raise SystemExit(2)

from pacifica_obd.elm import Elm327Error  # noqa: E402
from pacifica_obd.web.app import create_app  # noqa: E402
from pacifica_obd.web.bus import FAKE_VIN  # noqa: E402
from pacifica_obd.web.routes import live  # noqa: E402
from pacifica_obd.web.settings import Settings  # noqa: E402


def run_async(fn, prepare=None):
    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    app = create_app(Settings(demo=True))
    if prepare:
        prepare(app)

    async def wrapper():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                               headers={"X-Pacifica-Request": "1"}) as client:
            try:
                return await fn(app, client)
            finally:
                app.state.worker.stop()

    return asyncio.run(wrapper())


async def start(client, **body):
    response = await client.post("/api/live/watch/start",
                                 json={"source": "pid", "values": ["RPM", "SPEED"], **body})
    assert response.status_code == 200, response.text
    return response.json()["stream_id"]


async def ended(app, stream_id, within=5.0):
    job = app.state.worker.get(stream_id)
    deadline = time.monotonic() + within
    while job.finished is None and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert job.finished is not None, "the stream is still running"
    return job


def with_limit(name, value):
    """Shorten one of the stream limits for one check."""
    def decorate(fn):
        def wrapper():
            before = getattr(live, name)
            setattr(live, name, value)
            try:
                fn()
            finally:
                setattr(live, name, before)
        wrapper.__name__ = fn.__name__
        return wrapper
    return decorate


def test_stop_frees_the_bus_at_once_even_with_a_slow_interval():
    async def body(app, client):
        stream_id = await start(client, interval_ms=60_000)
        await asyncio.sleep(0.1)
        began = time.monotonic()
        stopped = (await client.post("/api/live/watch/stop",
                                     json={"stream_id": stream_id})).json()
        assert stopped["finished"] is True and time.monotonic() - began < 2.0, stopped
        # No waiting: the next click works.
        assert (await client.get("/api/obd/dtc")).status_code == 200

    run_async(body)


@with_limit("ORPHAN_S", 0.3)
def test_a_stream_that_nobody_watches_ends_by_itself():
    async def body(app, client):
        job = await ended(app, await start(client, interval_ms=50))
        assert job.result["reason"] == "no_viewers", job.result
        assert (await client.get("/api/obd/dtc")).status_code == 200

    run_async(body)


@with_limit("ORPHAN_S", 0.2)
def test_a_watched_stream_and_a_recording_go_on():
    async def body(app, client):
        stream_id = await start(client, interval_ms=50)
        channel = app.state.worker.get(stream_id).channel
        subscription, _queue = channel.subscribe(asyncio.get_running_loop())
        await asyncio.sleep(0.5)
        assert app.state.worker.get(stream_id).finished is None, "stopped while being watched"
        channel.unsubscribe(subscription)
        await ended(app, stream_id)

        stream_id = await start(client, interval_ms=50, store=True)
        await asyncio.sleep(0.5)
        status = (await client.get("/api/status")).json()["streams"]
        assert status and status[0]["recording"], "a running recording must be visible"
        await client.post("/api/live/watch/stop", json={"stream_id": stream_id})

    run_async(body)


@with_limit("RECORDING_LIMIT_S", 0.3)
def test_a_forgotten_recording_ends_at_its_limit():
    async def body(app, client):
        job = await ended(app, await start(client, interval_ms=50, store=True))
        assert job.result["reason"] == "recording_limit", job.result

    run_async(body)


def test_a_stream_that_fails_at_once_still_tells_a_late_viewer_why():
    def prepare(app):
        def unplugged():
            raise Elm327Error("device not configured")
        app.state.worker.backend.obd = unplugged

    async def body(app, client):
        stream_id = await start(client)
        await ended(app, stream_id)
        text = (await client.get(f"/api/live/watch/stream/{stream_id}")).text
        assert re.search(r'event: error\ndata: \{"error": \{"code": "elm"', text), text
        assert text.rstrip().splitlines()[-2] == "event: done", text
        listed = (await client.get("/api/live/streams")).json()["streams"][0]
        assert listed["state"] == "error"
        assert "device not configured" in listed["error"]["message"], listed

    run_async(body, prepare)


def test_a_recording_is_filed_under_the_connected_car_with_one_time_per_cycle():
    async def body(app, client):
        # Another car was seen more recently than the one that is connected.
        app.state.worker.store().upsert_vehicle("2C4RC1BG0MR000002")
        stream_id = await start(client, interval_ms=50, store=True)
        await asyncio.sleep(0.4)
        await client.post("/api/live/watch/stop", json={"stream_id": stream_id})
        session = (await client.get("/api/db/sessions?limit=1")).json()["rows"][0]
        assert session["vin"] == FAKE_VIN and session["status"] == "ok", session
        assert session["sample_count"] >= 4 and session["read_codes"] is False, session
        rows = (await client.get(
            f"/api/db/samples?session_id={session['id']}&dir=asc")).json()["rows"]
        assert {row["vin"] for row in rows} == {FAKE_VIN}
        assert rows[0]["ts"] == rows[1]["ts"] != rows[2]["ts"], [r["ts"] for r in rows[:3]]
        assert re.search(r"\.\d{3}\+00:00$", rows[0]["ts"]), rows[0]["ts"]

    run_async(body)


def test_monitor_samples_have_the_documented_shape():
    async def body(app, client):
        response = await client.post("/api/uds/monitor/start", json={
            "module": "7E7", "dids": ["F40D"], "interval_ms": 50})
        stream_id = response.json()["stream_id"]
        await asyncio.sleep(0.3)
        await client.post("/api/uds/monitor/stop", json={"stream_id": stream_id})
        text = (await client.get(f"/api/uds/monitor/stream/{stream_id}")).text
        assert '"7E7:F40D": {' in text and '"unit": null' in text, text[:600]
        assert re.search(r'"t": "\d{4}-\d\d-\d\dT[\d:]+\.\d{3}\+00:00"', text), text[:600]

    run_async(body)


def test_a_recording_that_cannot_be_saved_does_not_start():
    async def refused(app, client):
        response = await client.post("/api/live/watch/start",
                                     json={"source": "pid", "values": ["RPM"], "store": True})
        error = response.json()["error"]
        assert response.status_code == 409 and error["code"] == "recording_unavailable", error
        await start(client)            # watching alone still works

    def no_log(app):
        os.environ["PACIFICA_OBD_NO_LOG"] = "1"

    try:
        run_async(refused, prepare=no_log)
    finally:
        os.environ.pop("PACIFICA_OBD_NO_LOG", None)

    async def failed(app, client):
        job = await ended(app, await start(client, store=True))
        assert job.error["code"] == "recording_unavailable", job.error
        assert not any(data.get("recording") for _seq, _event, data in job.channel._history)

    run_async(failed, prepare=lambda app: setattr(app.state.worker, "store", lambda: None))


@with_limit("ORPHAN_S", 0.8)
def test_a_reload_during_a_slow_cycle_does_not_end_the_stream():
    async def body(app, client):
        stream_id = await start(client, interval_ms=1500)
        job = app.state.worker.get(stream_id)
        subscription, _queue = job.channel.subscribe(asyncio.get_running_loop())
        await asyncio.sleep(1.35)
        job.channel.unsubscribe(subscription)
        await asyncio.sleep(0.4)       # the next cycle starts while nobody is there
        assert job.finished is None, "nobody was away for as long as the limit"
        subscription, _queue = job.channel.subscribe(asyncio.get_running_loop())
        job.channel.unsubscribe(subscription)
        await ended(app, stream_id)

    run_async(body)


def test_a_demo_stopped_by_a_signal_leaves_nothing_behind():
    with tempfile.TemporaryDirectory() as temporary:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-m", "pacifica_obd.web", "--demo", "--port", str(port)],
            env={**os.environ, "TMPDIR": temporary}, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True)
        try:
            for line in process.stderr:
                if "running on" in line:
                    break
            assert os.listdir(temporary), "the demo has a folder of its own"
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=20)
            assert os.listdir(temporary) == []
        finally:
            process.kill()


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all live-stream checks passed")
