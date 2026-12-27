"""Live streaming routes: PID watch and UDS DID monitor (design §3.3, §4.4).

The streams are ordinary jobs on the :class:`BusWorker` thread that publish
events into their :class:`StreamChannel`; the HTTP handler only fans those events
out as SSE. Because the acquisition job *holds the bus*, a concurrent scan is
refused with 409 ``bus_busy`` rather than interleaving on the wire.

A stream nobody watches ends by itself, so a closed tab cannot hold the adapter for
ever. A recording goes on without a viewer, up to :data:`RECORDING_LIMIT_S`.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Callable

from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse

from pacifica_obd import capture
from pacifica_obd.adapter import configure_bus
from pacifica_obd.obd_generic import select_live
from pacifica_obd.profiles import year_from_vin
from pacifica_obd.store import logging_enabled
from pacifica_obd.uds import read_did, read_wait
from pacifica_obd.web import deps, errors, service
from pacifica_obd.web.schemas import MonitorStartRequest, StopRequest, WatchStartRequest

router = APIRouter()

DEFAULT_WATCH = ["RPM", "SPEED", "COOLANT_TEMP", "ENGINE_LOAD", "CONTROL_MODULE_VOLTAGE"]

#: How long an unrecorded stream goes on with nobody watching (a reload is shorter).
ORPHAN_S = 15.0
RECORDING_LIMIT_S = 4 * 3600.0
MIN_INTERVAL_MS, MAX_INTERVAL_MS = 50, 60_000
#: How often to look for viewers while a stream waits for its next cycle.
LOOK_S = 1.0
#: How long Stop waits for the bus to become free before it answers.
STOP_WAIT_S = 3.0

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _now_ms() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _connected_vin(ctx, read_vin: Callable[[], str | None]) -> str | None:
    """The VIN to record under: only what this car reports, never the last one seen."""
    vin = read_vin()
    if vin and ctx.store is not None:
        ctx.store.upsert_vehicle(vin, year=year_from_vin(vin))
    return vin


def _pid_values(conn, commands) -> list[dict]:
    values = []
    for row in service.obd_live_rows(conn, commands):
        entry = {"key": row["name"], "label": row["name"], "module": "PCM", "bus": "can-c",
                 "did": row["command"][2:4] if row["command"].startswith("01") else None,
                 "value": None, "unit": None, "text": None, "status": row["status"]}
        value = row["value"]
        if isinstance(value, dict) and "value" in value:
            entry.update(value=value["value"], unit=value.get("unit"))
        elif value is not None:
            entry["text"] = str(value)
        values.append(entry)
    return values


def _did_value(bus: str, rid: str, record: dict) -> dict:
    text = record.get("hex")
    return {
        "key": f"{rid}:{record['did']}", "label": record.get("name") or record["did"],
        "module": rid, "bus": bus, "did": record["did"],
        # One or two bytes make a number; anything longer is text or a structure.
        "value": int(text, 16) if text and len(text) <= 4 else None,
        "unit": None, "text": record.get("ascii") or text, "status": record["status"],
        "raw": record.get("raw"),
    }


class _Audience:
    """When somebody last watched a stream.

    Looked at often, not once per cycle: with a slow cycle a page reload could fall on
    just that moment and end a stream that was watched all along.
    """

    def __init__(self, channel):
        self._channel = channel
        self._seen = time.monotonic()

    def look(self) -> None:
        if self._channel.subscribers:
            self._seen = time.monotonic()

    def away_s(self) -> float:
        self.look()
        return time.monotonic() - self._seen

    def wait(self, cancel, until: float) -> None:
        """Wait for ``cancel`` until then: Stop must free the bus at once."""
        while not cancel.wait(max(0.0, min(LOOK_S, ORPHAN_S / 4, until - time.monotonic()))):
            self.look()
            if time.monotonic() >= until:
                return


def _recording_off(why: str) -> errors.ApiError:
    return errors.ApiError(
        "recording_unavailable", "validation",
        f"this cannot be saved: {why}. Turn saving off to only watch it", http_status=409)


def _poll(ctx, record, params: dict, read_cycle: Callable[[Callable], list[dict]],
          **about) -> dict:
    """Read, publish and record one cycle after another until something ends it.

    ``record`` is None when the stream is not recorded. ``read_cycle`` gets a function
    to call now and then during a long cycle.
    """
    source, interval = params["source"], params["interval_ms"] / 1000
    common = {"source": source, "requested_ms": params["interval_ms"],
              "recording": record is not None}
    started, audience = time.monotonic(), _Audience(ctx.job.channel)
    count, reason = 0, "stopped"
    ctx.job.recording = record.id if record else None
    ctx.emit("status", {"state": "running", "interval_s": interval, **common, **about})
    while not ctx.cancelled():
        cycle = time.monotonic()
        if record is None and audience.away_s() >= ORPHAN_S:
            reason = "no_viewers"
            break
        if record is not None and cycle - started >= RECORDING_LIMIT_S:
            reason = "recording_limit"
            break
        values, now = read_cycle(audience.look), _now_ms()
        if ctx.cancelled():
            break  # an interrupted cycle is not a full set of values
        count += 1
        if record is not None:
            ctx.store.add_samples(record.id, record.vin, [
                {"bus": v["bus"], "module": v["module"], "did": v["did"] or "?",
                 "name": v["label"], "value_num": v["value"], "value_text": v["text"],
                 "unit": v["unit"], "status": v["status"], "raw": v.get("raw"), "ts": now}
                for v in values])
        rate = round(count / max(1e-6, time.monotonic() - started), 2)
        ctx.emit("sample", {"t": now, "seq": count, "source": source, "values": {
            v["key"]: {name: item for name, item in v.items() if name != "raw"}
            for v in values}})
        ctx.emit("status", {"state": "running", "samples": count, "achieved_hz": rate, **common})
        audience.wait(ctx.cancel, cycle + interval)
    if record is not None:
        record.status = "ok"  # being stopped is how a recording normally ends
    ctx.emit("status", {"state": "stopped", "samples": count, "reason": reason})
    return {"samples": count, "reason": reason}


def _recorded(ctx, name: str, params: dict, run: Callable) -> dict:
    if not params["store"]:
        return run(None)
    with ctx.session(name, params) as record:
        if record.id is None:
            # Never "recording" with nothing behind it: the user would drive for hours.
            raise _recording_off("the database cannot be written")
        return run(record)


def _watch_body(params: dict):
    commands, rejected = select_live(params["values"] or DEFAULT_WATCH)
    if rejected or not commands:
        # A watch must never become the way to send a mode-04 clear.
        raise errors.validation(f"not a read-only PID: {', '.join(rejected)}")

    def job(ctx):
        def run(record):
            conn = ctx.obd()
            service.require_link(conn)
            if record is not None:
                record.vin = _connected_vin(ctx, lambda: service.obd_vin(conn))
            return _poll(ctx, record, params, lambda _look: _pid_values(conn, commands),
                         signals=[command.name for command in commands])

        return _recorded(ctx, "watch", params, run)

    return job


def _monitor_body(params: dict):
    dids = [deps.parse_did(did) for did in params["dids"]]
    if not dids:
        raise errors.validation("no DIDs selected")
    bus, timeout_ms = params["bus"], params["timeout_ms"]
    wait = read_wait(timeout_ms)

    def job(ctx):
        def run(record):
            adapter = ctx.uds()
            if record is not None:
                record.vin = _connected_vin(ctx, lambda: service.uds_vin(
                    adapter, bus=bus, timeout_ms=timeout_ms, cancel=ctx.cancel))
            if params["module"] is not None:
                modules = ["%03X" % params["module"]]
            else:
                modules = [m["request_id"] for m in service.discover_modules(
                    adapter, bus=bus, start=params["start"], end=params["end"],
                    timeout_ms=timeout_ms, cancel=ctx.cancel)["modules"]]
                if not modules and not ctx.cancelled():
                    raise ValueError("no modules responded")
            configure_bus(adapter, bus, timeout_ms)

            def read_cycle(look) -> list[dict]:
                values = []
                for rid in modules:
                    expected = capture.open_module(adapter, rid, wait=wait)
                    for did in dids:
                        if ctx.cancelled():
                            return values
                        look()
                        values.append(_did_value(bus, rid, read_did(
                            adapter, did, wait, expect_header=expected)))
                return values

            return _poll(ctx, record, params, read_cycle, modules=modules,
                         dids=["%04X" % did for did in dids])

        return _recorded(ctx, "monitor", params, run)

    return job


def _start(request: Request, body, source: str, selection: dict) -> dict:
    """Validate *before* starting: a refused name must not become a stream."""
    if body.store and not logging_enabled():
        raise _recording_off("the server was started without recording (--no-log)")
    params = {
        "source": source, **selection, "bus": body.bus, "store": body.store,
        "module": None if body.module is None else deps.parse_can_id(body.module),
        "start": deps.parse_can_id(body.start), "end": deps.parse_can_id(body.end),
        "timeout_ms": deps.parse_timeout_ms(body.timeout_ms),
        "interval_ms": min(MAX_INTERVAL_MS, max(MIN_INTERVAL_MS, body.interval_ms)),
    }
    name, build = ("watch", _watch_body) if source == "pid" else ("monitor", _monitor_body)
    run = deps.parse(build, params)
    stream_id = deps.start_stream(deps.get_worker(request), name, run)
    return {"stream_id": stream_id, "source": source, "params": params}


@router.post("/live/watch/start", summary="Start a PID watch (SSE stream)")
async def watch_start(request: Request, body: WatchStartRequest):
    return _start(request, body, body.source,
                  {"values": body.values} if body.source == "pid" else {"dids": body.values})


@router.post("/uds/monitor/start", summary="Start a UDS DID monitor (SSE stream)")
async def monitor_start(request: Request, body: MonitorStartRequest):
    return _start(request, body, "did", {"dids": body.dids})


@router.get("/live/streams", summary="Active and recent streams, with why each failed")
async def streams(request: Request):
    worker = deps.get_worker(request)
    return {"streams": [job.snapshot() for job in worker.jobs() if job.holds_bus]}


@router.post("/live/watch/stop", summary="Stop a stream")
async def watch_stop(request: Request, body: StopRequest):
    worker = deps.get_worker(request)
    job = worker.get(body.stream_id)
    if job is None:
        raise errors.not_found(f"no stream {body.stream_id}", code="stream_not_found")
    worker.cancel(body.stream_id)
    # The next click is often a scan, which is refused until the bus is really free.
    deadline = time.monotonic() + STOP_WAIT_S
    while job.finished is None and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    return {"stopped": True, "stream_id": body.stream_id, "finished": job.finished is not None}


@router.post("/uds/monitor/stop", summary="Stop a UDS monitor")
async def monitor_stop(request: Request, body: StopRequest):
    return await watch_stop(request, body)


def _int_or_none(text: str | None) -> int | None:
    try:
        return int(text) if text not in (None, "") else None
    except (TypeError, ValueError):
        return None


async def _sse(job, last_event_id: int | None) -> StreamingResponse:
    async def generator():
        loop = asyncio.get_running_loop()
        subscription, queue = job.channel.subscribe(loop, last_event_id)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    seq, event, data = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"  # heartbeat: keeps idle proxies from closing
                    continue
                if event in ("closed", "done"):
                    # One terminal event, then end the response: a subscriber that
                    # arrives after the job finished must not get heartbeats forever.
                    yield f"id: {seq}\nevent: done\ndata: {json.dumps(data, default=str)}\n\n"
                    break
                yield f"id: {seq}\nevent: {event}\ndata: {json.dumps(data, default=str)}\n\n"
        finally:
            job.channel.unsubscribe(subscription)

    return StreamingResponse(generator(), media_type="text/event-stream",
                             headers=_SSE_HEADERS)


@router.get("/live/watch/stream/{stream_id}", summary="SSE: live samples")
async def watch_stream(request: Request, stream_id: str,
                       last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    job = deps.get_worker(request).get(stream_id)
    if job is None:
        raise errors.not_found(f"no stream {stream_id}", code="stream_not_found")
    return await _sse(job, _int_or_none(last_event_id))


@router.get("/uds/monitor/stream/{stream_id}", summary="SSE: live UDS samples")
async def monitor_stream(request: Request, stream_id: str,
                         last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    return await watch_stream(request, stream_id, last_event_id)
