"""Generic OBD-II routes (design §4.3 "Generic OBD-II").

Reads only: there is deliberately **no** ``POST /api/obd/dtc/clear`` here. Clearing
codes is a write, and exists only as a guarded step of a repair (``routes/repairs.py``).
When no car answers, every route reports the adapter error rather than an empty,
clean-looking result.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from pacifica_obd import verdict
from pacifica_obd.obd_generic import supported_pids
from pacifica_obd.profiles import year_from_vin
from pacifica_obd.web import deps, errors, service
from pacifica_obd.web.schemas import PretripRequest

router = APIRouter()


async def _read(request: Request, name: str, read, *, timeout_s: float):
    """Run ``read(conn)`` on the worker, recorded like a CLI command."""

    def job(ctx):
        with ctx.session(name):
            return read(ctx.obd())

    return await deps.run_job(deps.get_worker(request), f"obd-{name}", job, timeout_s=timeout_s)


def _read_codes(ctx, record, conn) -> dict:
    """Read the codes and store them under the VIN the car itself reports."""
    codes = service.obd_dtcs(conn)
    if ctx.store is not None:
        record.vin = service.obd_vin(conn)
        if record.vin:
            ctx.store.upsert_vehicle(record.vin, year=year_from_vin(record.vin))
        ctx.store.add_generic_codes(record.id, record.vin, codes)
    return codes


@router.get("/obd/dtc", summary="Stored/pending/permanent DTCs (modes 03/07/0A)")
async def dtc(request: Request):
    def job(ctx):
        with ctx.session("dtc") as record:
            codes = _read_codes(ctx, record, ctx.obd())
            # So a screen can tell that this is another car than the one it still shows.
            return {**codes, "vin": record.vin}

    return await deps.run_job(deps.get_worker(request), "obd-dtc", job, timeout_s=90.0)


@router.get("/obd/live", summary="Current value of every supported PID")
async def live(request: Request):
    return await _read(request, "live", lambda conn: {"pids": service.obd_live(conn)},
                       timeout_s=180.0)


@router.get("/obd/pids", summary="Supported PIDs (the value picker)")
async def pids(request: Request):
    return await _read(request, "pids", lambda conn: {"pids": service.obd_pids(conn)},
                       timeout_s=90.0)


@router.get("/obd/readiness", summary="Readiness / I-M monitors")
async def readiness(request: Request):
    return await _read(request, "readiness", service.obd_readiness, timeout_s=60.0)


@router.get("/obd/freeze", summary="Freeze-frame snapshot behind a DTC")
async def freeze(request: Request):
    return await _read(request, "freeze", service.obd_freeze, timeout_s=90.0)


@router.post("/obd/scan", summary="One-shot VIN + DTC + PID summary (parity with `scan`)")
async def scan(request: Request):
    def job(ctx):
        with ctx.session("scan") as record:
            conn = ctx.obd()
            codes = _read_codes(ctx, record, conn)
            return {
                "status": str(conn.status()),
                "protocol": conn.protocol_name(),
                "vin": record.vin or service.obd_vin(conn),
                **codes,
                "supported_pids": len(supported_pids(conn)),
            }

    return await deps.run_job(deps.get_worker(request), "obd-scan", job, timeout_s=180.0)


@router.post("/pretrip/verdict", summary="Judge earlier reads (no bus access)")
async def pretrip_verdict(body: PretripRequest):
    try:
        return verdict.assess(body.discovery, body.dtcs, body.generic, body.readiness)
    except (AttributeError, KeyError, TypeError) as exc:
        # The body is whatever a client sent; a wrong shape is its mistake.
        raise errors.validation(f"not the result of an earlier read: {exc}") from exc
