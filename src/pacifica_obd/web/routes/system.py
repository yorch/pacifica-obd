"""System / adapter routes (design §4.3 "System / adapter")."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from pacifica_obd.adapter import AdapterError
from pacifica_obd.capture import tool_version
from pacifica_obd.web import deps, errors, service
from pacifica_obd.web.bus import list_serial_ports
from pacifica_obd.web.schemas import BusRequest, ConnectRequest

router = APIRouter()

@router.get("/health", summary="Liveness + adapter/read-only state")
async def health(request: Request):
    worker = deps.get_worker(request)
    settings = deps.get_settings(request)
    status = worker.status()
    info = worker.backend.cached_info()
    return {
        "ok": True,
        "version": tool_version(),
        "demo": bool(settings.demo),
        "read_only": bool(settings.read_only),
        "write_enabled": bool(settings.write_enabled),
        "auth_required": settings.auth_required,
        "adapter": {
            "attached": status["attached"],
            "port": info.get("port"),
            "status": info.get("status"),
            "link": info.get("link"),
            "protocol": info.get("protocol"),
            "adapter": info.get("adapter"),
            "voltage": info.get("voltage"),
            "bus": status["bus"],
        },
        "job": {
            "busy": status["busy"],
            "holder": status["holder"],
            "holder_id": status["holder_id"],
            "queued": status["queued"],
        },
    }


@router.get("/ports", summary="Candidate serial ports (passive enumeration)")
async def ports(request: Request):
    found = await asyncio.to_thread(list_serial_ports)
    return {"ports": found}


@router.post("/connect", summary="Open the adapter")
async def connect(request: Request, body: ConnectRequest | None = None):
    worker = deps.get_worker(request)
    names = {"port": "requested_port", "baud": "baudrate", "timeout_s": "timeout",
             "check_voltage": "check_voltage"}
    sent = body.model_dump(exclude_unset=True) if body else {}
    # ``port: null`` is a real choice (find the adapter); for the rest it means nothing.
    changes = {names[key]: value for key, value in sent.items()
               if value is not None or key == "port"}

    def job(ctx):
        # Inside the job: a refused (409) connect must not change the port that the
        # current connection uses.
        if changes:
            ctx.worker.backend.configure(**changes)
        return ctx.worker.backend.info()

    return await deps.run_job(worker, "connect", job, exclusive=True, timeout_s=30.0)


@router.post("/disconnect", summary="Close the adapter")
async def disconnect(request: Request):
    worker = deps.get_worker(request)

    def job(ctx):
        ctx.worker.backend.close()
        return {"attached": False}

    return await deps.run_job(worker, "disconnect", job, exclusive=True, timeout_s=15.0)


@router.get("/info", summary="Adapter + vehicle info (parity with `info`)")
async def info(request: Request):
    worker = deps.get_worker(request)

    return await deps.run_job(worker, "info", lambda ctx: ctx.worker.backend.info(), timeout_s=30.0)


@router.post("/vin", summary="Read the VIN (mode 09 02, then UDS F190)")
async def vin(request: Request):
    worker = deps.get_worker(request)

    def job(ctx):
        try:
            value = service.obd_vin(ctx.obd())
        except AdapterError:  # no generic answer; the modules may still reply
            value = None
        return {"vin": value or service.uds_vin(ctx.uds(), cancel=ctx.cancel)}

    return await deps.run_job(worker, "vin", job, timeout_s=120.0)


@router.get("/status", summary="Worker + bus status (the TUI status line)")
async def status(request: Request):
    worker = deps.get_worker(request)
    settings = deps.get_settings(request)
    return {
        "bus": worker.bus,
        "demo": bool(settings.demo),
        "read_only": bool(settings.read_only),
        "write_enabled": bool(settings.write_enabled),
        "attached": bool(getattr(worker.backend, "attached", False)),
        "adapter": worker.backend.cached_info(),
        "job": worker.status(),
        "streams": [
            {"id": item.id, "name": item.name, "subscribers": item.channel.subscribers,
             "recording": item.recording}
            for item in worker.jobs() if item.holds_bus and item.finished is None
        ],
    }


@router.post("/bus", summary="Select the default bus")
async def set_bus(request: Request, body: BusRequest):
    deps.get_worker(request).bus = body.bus
    return {"bus": body.bus}


@router.get("/jobs/{job_id}", summary="Poll a long job")
async def job_detail(request: Request, job_id: str):
    found = deps.get_worker(request).get(job_id)
    if found is None:
        raise errors.not_found(f"no job {job_id}", code="job_not_found")
    return found.snapshot()


@router.post("/jobs/{job_id}/cancel", summary="Cooperatively cancel a job")
async def cancel_job(request: Request, job_id: str):
    ok = deps.get_worker(request).cancel(job_id)
    if not ok:
        raise errors.not_found(f"no job {job_id}", code="job_not_found")
    return {"cancelled": True, "job_id": job_id}


@router.get("/jobs", summary="List recent jobs")
async def jobs(request: Request):
    return {"jobs": [item.snapshot() for item in deps.get_worker(request).jobs()]}
