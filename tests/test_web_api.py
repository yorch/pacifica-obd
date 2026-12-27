"""End-to-end HTTP checks for the web API: the error envelope, every read
endpoint, the read-only guarantee, and the localhost/auth hardening.

    uv run --extra web python tests/test_web_api.py

The app is exercised over ASGI with ``httpx`` (no sockets) except for the SSE
stream, which needs a real server and lives in ``test_web_stream.py``.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import httpx  # noqa: F401
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - depends on the optional extra
    print("the [web] extra is required: uv run --extra web python tests/test_web_api.py")
    raise SystemExit(2)

from pacifica_obd.web.app import READ_ONLY, create_app  # noqa: E402
from pacifica_obd.web.settings import Settings  # noqa: E402

BASE = "http://127.0.0.1:8765"
HEADERS = {"X-Pacifica-Request": "1"}  # what the bundled front end sends

# Every documented read endpoint from the design's §4.3 catalogue, minus the
# ones this read-only build deliberately does not ship.
READ_ENDPOINTS = [
    ("GET", "/api/health", None),
    ("GET", "/api/status", None),
    ("GET", "/api/ports", None),
    ("GET", "/api/info", None),
    ("POST", "/api/connect", {}),
    ("POST", "/api/vin", None),
    ("POST", "/api/bus", {"bus": "can-ihs"}),
    ("GET", "/api/jobs", None),
    ("GET", "/api/obd/dtc", None),
    ("GET", "/api/obd/live", None),
    ("GET", "/api/obd/pids", None),
    ("GET", "/api/obd/readiness", None),
    ("GET", "/api/obd/freeze", None),
    ("POST", "/api/obd/scan", None),
    ("POST", "/api/uds/modules", {"bus": "can-c", "start": "7E0", "end": "7E2"}),
    ("POST", "/api/uds/dtc-all", {"bus": "can-c", "start": "7E0", "end": "7E2"}),
    ("POST", "/api/uds/read-did", {"module": "7E0", "dids": ["F190", "F187"]}),
    ("POST", "/api/uds/module-info", {"module": "7E0"}),
    ("POST", "/api/uds/capture", {"bus": "can-c", "start": "7E0", "end": "7E1"}),
    ("GET", "/api/uds/module-map", None),
    ("GET", "/api/uds/modules/known?bus=can-c", None),
    ("GET", "/api/uds/ecus", None),
    ("GET", "/api/uds/dids?ecu=PCM_PN", None),
    ("GET", "/api/uds/adaptations?ecu=PCM_PN", None),
    ("GET", "/api/dataset/info", None),
    ("GET", "/api/live/streams", None),
    ("GET", "/api/db/schema", None),
    ("GET", "/api/db/vehicles", None),
    ("GET", "/api/db/sessions", None),
    ("GET", "/api/db/events", None),
    ("GET", "/api/db/modules", None),
    ("GET", "/api/db/dtcs", None),
    ("GET", "/api/db/readings", None),
    ("GET", "/api/db/samples", None),
    ("GET", "/api/db/samples/series", None),
    ("GET", "/api/db/sessions/1", None),
    ("GET", "/api/reports", None),
]


def make_app(**overrides):
    """A fresh app on an isolated data dir (demo backend, seeded DB)."""
    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    return create_app(Settings(demo=True, **overrides))


async def _with_client(app, fn):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url=BASE, headers=HEADERS) as client:
        try:
            return await fn(client)
        finally:
            app.state.worker.stop()


def run_async(app, fn):
    return asyncio.run(_with_client(app, fn))


def test_read_only_write_commands_are_refused_everywhere():
    """No read endpoint may reach a write command (mode 04 / CLEAR_DTC)."""
    app = make_app()

    async def body(client):
        # The picker must not offer it…
        pids = (await client.get("/api/obd/pids")).json()["pids"]
        assert "CLEAR_DTC" not in {row["name"] for row in pids}
        assert all(row["command"].startswith("01") for row in pids)

        # …a live read must not send it…
        live = (await client.get("/api/obd/live")).json()["pids"]
        assert "CLEAR_DTC" not in {row["name"] for row in live}

        # …and a watch that asks for it is refused before any stream starts.
        response = await client.post("/api/live/watch/start",
                                     json={"source": "pid", "values": ["CLEAR_DTC"]})
        assert response.status_code == 400, response.text
        assert response.json()["error"]["kind"] == "validation"
        assert (await client.post(
            "/api/live/watch/start",
            json={"source": "pid", "values": ["NOPE_NOT_A_PID"]})).status_code == 400
        # Nothing is holding the bus after those refusals.
        assert (await client.get("/api/status")).json()["job"]["busy"] is False

    run_async(app, body)


def test_monitor_start_and_stop_round_trip():
    app = make_app()

    async def body(client):
        started = await client.post("/api/uds/monitor/start",
                                    json={"module": "7E0", "dids": ["F190"], "interval_ms": 100,
                                          "timeout_ms": 100})
        assert started.status_code == 200, started.text
        stream_id = started.json()["stream_id"]
        try:
            assert (await client.post("/api/uds/dtc-all", json={})).status_code == 409
        finally:
            stopped = await client.post("/api/uds/monitor/stop", json={"stream_id": stream_id})
            assert stopped.status_code == 200

    run_async(app, body)


def test_a_refused_connect_does_not_change_the_backend_configuration():
    app = make_app()

    async def body(client):
        worker = app.state.worker
        before = getattr(worker.backend, "requested_port", None)
        started = await client.post("/api/live/watch/start",
                                    json={"source": "pid", "values": ["RPM"], "interval_ms": 100})
        stream_id = started.json()["stream_id"]
        try:
            response = await client.post("/api/connect", json={"port": "/dev/cu.evil"})
            assert response.status_code == 409
            assert getattr(worker.backend, "requested_port", None) == before
        finally:
            await client.post("/api/live/watch/stop", json={"stream_id": stream_id})

    run_async(app, body)


def test_token_resolution_and_remote_bind_guard():
    from pacifica_obd.web.settings import Settings, resolve_token

    generated = resolve_token(True)
    assert isinstance(generated, str) and len(generated) >= 20
    assert resolve_token("literal") == "literal"
    assert resolve_token(None) is None
    os.environ["PACIFICA_OBD_WEB_TOKEN"] = "from-env"
    try:
        assert resolve_token(None) == "from-env"
        assert resolve_token("literal") == "literal"  # an explicit flag still wins
    finally:
        os.environ.pop("PACIFICA_OBD_WEB_TOKEN", None)

    settings = Settings(token="t", port=9000)
    assert settings.auth_required is True
    assert settings.read_only is True
    assert settings.origin.endswith(":9000")
    assert "http://127.0.0.1:9000" in settings.local_origins()
    assert "http://localhost:9000" in settings.local_origins()
    assert not any("evil" in origin for origin in settings.local_origins())


def test_every_read_endpoint_answers():
    app = make_app()

    async def body(client):
        for method, path, payload in READ_ENDPOINTS:
            response = await client.request(method, path, json=payload)
            assert response.status_code < 400, (
                method, path, response.status_code, response.text[:200])
            if response.headers.get("content-type", "").startswith("application/json"):
                response.json()  # must be valid JSON
        health = (await client.get("/api/health")).json()
        assert health["ok"] is True and health["read_only"] is True
        assert health["adapter"]["attached"] is True
        dids = (await client.post("/api/uds/read-did",
                                  json={"module": "7E0", "dids": ["F190"]})).json()
        assert dids["dids"][0]["ascii"].startswith("2C4RC1BG")
        dtcs = (await client.post("/api/uds/dtc-all",
                                  json={"bus": "can-c", "start": "7E0", "end": "7E0"})).json()
        assert dtcs["total_dtcs"] == 1 and dtcs["modules"][0]["dtcs"][0]["code"] == "P0300"

    run_async(app, body)


def test_static_index_is_served():
    app = make_app()

    async def body(client):
        response = await client.get("/")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "pacifica-obd" in response.text
        script = await client.get("/js/app.js")
        assert script.status_code == 200 and "text/javascript" in script.headers["content-type"]
        uplot = await client.get("/vendor/uplot.min.js")
        assert uplot.status_code == 200

    run_async(app, body)


def test_no_write_route_exists_by_default_and_read_only_is_structural():
    """Stage 2 default: the write surface is absent, not merely guarded.

    ``--read-only`` (and the default) must not register ``write-did``, ``routine``
    or a real ``security/unlock`` route at all; a stray request still gets a
    documented 403. The AI routes exist but its registry has no write tool.
    """
    assert READ_ONLY is True
    assert Settings().read_only is True
    app = make_app()
    assert app.state.read_only is True
    try:
        paths = set(app.openapi()["paths"])
        assert "/api/writes/write-did" not in paths
        assert "/api/writes/routine" not in paths
        assert "/api/writes/write-did/confirm" not in paths
        assert "/api/security/unlock" not in paths  # a 403 stub, not a documented route
        # The AI tool registry is read-only by construction.
        from pacifica_obd.web.ai import tools as ai_tools

        assert ai_tools.FORBIDDEN_NAMES.isdisjoint(ai_tools.TOOL_NAMES)
        assert all(spec.read_only and not spec.vehicle_write for spec in ai_tools.TOOLS.values())
    finally:
        app.state.worker.stop()

    async def body(client):
        for path in ("/api/writes/write-did", "/api/writes/routine",
                     "/api/writes/write-did/confirm", "/api/security/unlock"):
            response = await client.post(path, json={}, headers={"X-Pacifica-Request": "1"})
            assert response.status_code == 403, (path, response.status_code)
            assert response.json()["error"]["kind"] == "readonly"
        # Unknown reads still get the not-found envelope.
        assert (await client.post("/api/obd/dtc/clear", json={})).status_code == 404

    app2 = make_app()
    run_async(app2, body)


def test_writes_enabled_registers_the_guarded_routes():
    app = create_app(Settings(demo=True, read_only=False))
    try:
        paths = set(app.openapi()["paths"])
        assert "/api/writes/write-did" in paths
        assert "/api/writes/write-did/confirm" in paths
        assert "/api/writes/routine" in paths
        assert "/api/security/unlock" in paths
        unlock = app.openapi()["paths"]["/api/security/unlock"]
        operations = " ".join(str(value.get("operationId", ""))
                              for value in unlock.values() if isinstance(value, dict))
        assert "disabled" not in operations, operations
    finally:
        app.state.worker.stop()


def test_report_documents_are_capability_addressed_not_token_gated():
    """A generated report document is readable by its unguessable id; everything
    that can act still needs the token."""
    make_app(token="s3cret-token")

    async def body(client):
        headers = {"Authorization": "Bearer s3cret-token"}
        created = await client.post("/api/reports/from-session",
                                    json={"session_id": 1, "formats": ["json", "html", "xml"]},
                                    headers=headers)
        assert created.status_code == 200, created.text
        report_id = created.json()["id"]

        # No Authorization header, but the document opens (its CSP allows framing).
        html = await client.get(f"/api/reports/{report_id}/html")
        assert html.status_code == 200
        assert html.headers["content-security-policy"].startswith("default-src 'none'")
        assert html.headers["x-frame-options"] == "SAMEORIGIN"
        for path in (f"/api/reports/{report_id}/download/html", f"/api/reports/{report_id}/zip"):
            assert (await client.get(path)).status_code == 200
        # A guessed/unknown document id is still a 404, and the listing stays gated.
        assert (await client.get(f"/api/reports/{'0' * 32}/html")).status_code == 404
        # Only a whole 128-bit id opens the gate.
        assert (await client.get(f"/api/reports/{report_id[:12]}/html")).status_code == 401
        assert (await client.get("/api/reports")).status_code == 401

    app2 = make_app(token="s3cret-token")
    run_async(app2, body)


def test_error_envelope_for_bad_input_and_unknown_resources():
    app = make_app()

    async def body(client):
        response = await client.post("/api/uds/read-did", json={"module": "7E0", "dids": ["ZZZZ"]})
        assert response.status_code == 400
        envelope = response.json()
        assert set(envelope) == {"error"}
        error = envelope["error"]
        assert error["kind"] == "validation" and error["code"]
        assert "ZZZZ" in error["message"]
        assert error["status"] is None  # no CLI status for a parse failure

        response = await client.get("/api/db/nope")
        assert response.status_code == 404 and response.json()["error"]["kind"] == "not_found"

        response = await client.get("/api/jobs/does-not-exist")
        assert response.status_code == 404

        response = await client.post("/api/uds/modules", json={"bus": "nope"})
        assert response.status_code == 400
        assert response.json()["error"]["kind"] == "validation"

        response = await client.post("/api/uds/read-did",
                                     json={"module": "7E0", "dids": ["F190"], "timeout_ms": 99999})
        assert response.status_code == 400

    run_async(app, body)


def test_adapter_unknown_is_a_503_envelope():
    from pacifica_obd.adapter import AdapterError
    from pacifica_obd.web.bus import BusWorker
    from pacifica_obd.web.deps import build_backend

    class Unplugged(type(build_backend(Settings()))):
        def obd(self):
            raise AdapterError("no serial port found (is the vLinker FS plugged in?)")

    os.environ["PACIFICA_OBD_HOME"] = tempfile.mkdtemp()
    settings = Settings()
    backend = Unplugged()
    app = create_app(settings, worker=BusWorker(backend))

    async def body(client):
        response = await client.get("/api/info")
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["kind"] == "adapter" and error["status"] == "no_response"
        assert "vLinker" in error["message"]

    run_async(app, body)


def test_bus_busy_is_a_409_envelope_and_the_stream_can_be_stopped():
    app = make_app()

    async def body(client):
        started = await client.post("/api/live/watch/start",
                                    json={"source": "pid", "values": ["RPM"], "interval_ms": 100})
        assert started.status_code == 200
        stream_id = started.json()["stream_id"]
        try:
            response = await client.post("/api/uds/dtc-all",
                                         json={"bus": "can-c", "start": "7E0", "end": "7E0"})
            assert response.status_code == 409
            error = response.json()["error"]
            assert error["kind"] == "bus" and error["code"] == "bus_busy"
            status = (await client.get("/api/status")).json()
            assert status["job"]["busy"] is True
        finally:
            stopped = await client.post("/api/live/watch/stop", json={"stream_id": stream_id})
            assert stopped.status_code == 200
        await asyncio.sleep(0.4)
        assert (await client.get("/api/status")).json()["job"]["busy"] is False

    run_async(app, body)


def test_bearer_token_is_required_and_only_read_from_the_header():
    app = make_app(token="s3cret-token")

    async def body(client):
        for path in ("/api/health", "/api/status"):
            assert (await client.get(path)).status_code == 401
            envelope = (await client.get(path)).json()
            assert envelope["error"]["kind"] == "auth"
        # A ?token= query string is never accepted (it would leak into logs).
        assert (await client.get("/api/health?token=s3cret-token")).status_code == 401
        response = await client.get("/api/health", headers={"Authorization": "Bearer s3cret-token"})
        assert response.status_code == 200
        assert response.json()["auth_required"] is True
        # The static front end is not behind the token; the SPA reads the fragment.
        assert (await client.get("/")).status_code == 200

    run_async(app, body)


def test_foreign_host_and_origin_are_rejected_and_no_cors_is_emitted():
    app = make_app()

    async def body(client):
        response = await client.get("/api/health", headers={"Host": "evil.example"})
        assert response.status_code == 403
        assert response.json()["error"]["kind"] == "auth"

        response = await client.post("/api/bus", json={"bus": "can-c"},
                                     headers={"Origin": "http://evil.example"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "bad_origin"

        response = await client.post("/api/bus", json={"bus": "can-c"},
                                     headers={"Origin": BASE})
        assert response.status_code == 200

        for method, path, payload in (("GET", "/api/health", None),
                                      ("POST", "/api/bus", {"bus": "can-c"})):
            response = await client.request(method, path, json=payload)
            headers = {key.lower() for key in response.headers}
            assert "access-control-allow-origin" not in headers, headers
            assert response.headers["content-security-policy"].startswith("default-src 'self'")
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["x-frame-options"] == "DENY"

    run_async(app, body)


def test_secret_never_appears_in_an_error_body():
    app = make_app(token="top-secret-value")

    async def body(client):
        response = await client.post("/api/uds/read-did",
                                     json={"module": "7E0", "dids": ["top-secret-value"]},
                                     headers={"Authorization": "Bearer top-secret-value"})
        assert response.status_code == 400
        assert "top-secret-value" not in response.text

    run_async(app, body)


def test_every_change_needs_the_request_header():
    """A page elsewhere can submit a form here, but it cannot set this header."""
    app = make_app()

    async def body(client):
        del client.headers["X-Pacifica-Request"]
        spec = app.openapi()["paths"]
        routes = [(method, path) for path, methods in spec.items() for method in methods
                  if method in ("post", "put", "delete", "patch")]
        assert len(routes) > 30, routes
        for method, path in routes:
            response = await client.request(method, path.replace("{", "").replace("}", ""),
                                            json={})
            assert response.status_code == 403, (method, path, response.status_code)
            assert response.json()["error"]["code"] == "missing_request_header", path
        assert app.state.worker.backend._adapter.commands == []

    run_async(app, body)


def test_a_get_from_another_site_cannot_reach_the_car():
    app = make_app()

    async def body(client):
        for site in ("cross-site", "same-site"):
            response = await client.get("/api/obd/dtc", headers={"Sec-Fetch-Site": site})
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "cross_site"
        assert app.state.worker.backend._conn.queried == []
        for site in ("same-origin", "none"):
            assert (await client.get("/api/health",
                                     headers={"Sec-Fetch-Site": site})).status_code == 200
        # Following a link to the app itself still works.
        assert (await client.get("/", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 200

    run_async(app, body)


def test_refusals_carry_the_security_headers_and_odd_tokens_are_just_wrong():
    app = make_app(token="s3cret-token")

    async def body(client):
        for value in (b"Bearer nope", "Bearer t\u00f6ken".encode("latin-1"), b"Bearer "):
            response = await client.get("/api/health", headers={b"Authorization": value})
            assert response.status_code == 401, (value, response.status_code)
            assert response.headers["x-content-type-options"] == "nosniff"
            assert "content-security-policy" in response.headers
        assert (await client.get("/api/docs", headers={
            "Authorization": "Bearer s3cret-token"})).status_code == 404

    run_async(app, body)


def test_remote_access_accepts_its_own_address_and_no_other():
    app = make_app(token="s3cret-token", allow_remote=True, host="0.0.0.0")

    async def body(client):
        async def change(origin, host="192.0.2.7:8765"):
            return await client.post("/api/bus", json={"bus": "both"}, headers={
                "Authorization": "Bearer s3cret-token", "Host": host, "Origin": origin})

        assert (await change("http://192.0.2.7:8765")).status_code == 200
        for origin in ("http://evil.example", "http://192.0.2.7:9999", "null"):
            response = await change(origin)
            assert response.status_code == 403, origin
            assert response.json()["error"]["code"] == "bad_origin"

    run_async(app, body)
    # Without --allow-remote the Host header proves nothing.
    assert Settings().origin_allowed("http://192.0.2.7:8765", "192.0.2.7:8765") is False


def test_a_client_cannot_name_a_database_file_to_open():
    app = make_app()

    async def body(client):
        path = os.path.join(os.environ["PACIFICA_OBD_HOME"], "pacifica.db")
        response = await client.get("/api/uds/module-map", params={"ecu_db": path})
        assert path not in response.text, response.text[-300:]

    run_async(app, body)


def test_an_unusable_key_file_is_a_client_visible_problem_and_not_a_500():
    app = make_app()
    path = os.path.join(os.environ["PACIFICA_OBD_HOME"], "ai.json")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{}")
    os.chmod(path, 0o644)

    async def body(client):
        for route in ("/api/ai/config", "/api/ai/providers"):
            response = await client.get(route)
            assert 400 <= response.status_code < 500, (route, response.text)
            assert "chmod 600" in response.json()["error"]["message"]

    run_async(app, body)


def test_default_bus_setting_accepts_both():
    app = make_app()

    async def body(client):
        saved = await client.put("/api/settings", json={"bus": "both"})
        assert saved.status_code == 200 and saved.json()["bus"] == "both", saved.text
        assert (await client.put("/api/settings", json={"bus": "nope"})).status_code == 400

    run_async(app, body)


def test_the_demo_never_uses_the_data_of_the_user():
    """``--demo`` gets a folder of its own, whatever the environment points at."""
    from pacifica_obd.store import data_dir, db_path
    from pacifica_obd.web.demo import isolate_data

    mine = tempfile.mkdtemp()
    os.environ["PACIFICA_OBD_HOME"] = mine
    os.environ["PACIFICA_OBD_DB"] = os.path.join(mine, "history.db")
    try:
        home = isolate_data()
        assert home != mine and str(data_dir()) == home
        assert os.path.dirname(str(db_path())) == home
        assert os.stat(home).st_mode & 0o077 == 0
    finally:
        os.environ.pop("PACIFICA_OBD_DB", None)
    # Someone who builds the app directly, without choosing a folder, is safe too.
    os.environ.pop("PACIFICA_OBD_HOME")
    app = create_app(Settings(demo=True))
    app.state.worker.stop()
    assert "pacifica-obd-demo-" in os.environ["PACIFICA_OBD_HOME"]
    assert os.listdir(mine) == []


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all web API checks passed")
