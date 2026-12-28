"""Guarded write routes (design §3.8): ``write-did`` (0x2E) and ``routine`` (0x31).

Both are two-phase and share one confirm-token store:

* ``POST /api/writes/<op>``         — preview: address the module, require an
  extended session, read the current value, show the exact wire request, and
  return a single-use token bound to those bytes **and to the adapter
  generation**. A module that was just unlocked keeps its session, so it is
  still unlocked when the write is sent.
* ``POST /api/writes/<op>/confirm`` — accept **only** the token and the typed
  module id. The parameters live server-side, so a client cannot confirm
  something different from what it previewed.

Safety properties enforced here:

* a token is invalidated by an adapter disconnect/reconnect (generation check, in
  the same serialized job as the send);
* a ``2E`` write re-checks the current value inside that same job — there is no
  check/send window;
* a DID whose current value cannot be read is refused at preview rather than
  written blind;
* the job checks its cancellation flag and the token's expiry immediately before
  transmitting, so a timed-out HTTP request or an old confirmation cannot still
  send a write;
* every preview and every send/refusal writes an audit event; a pre-transmission
  failure is never recorded as ``sent``.

When the server runs read-only these routes are not registered at all; the app
factory installs a 403 handler under ``/api/writes`` instead.
"""

from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, Request

from pacifica_obd import guarded
from pacifica_obd.store import logging_enabled
from pacifica_obd.web import audit, deps, errors, service
from pacifica_obd.web.confirm import ConfirmError, ConfirmTokenStore
from pacifica_obd.web.schemas import (
    RoutinePreviewRequest,
    WriteConfirmRequest,
    WriteDidPreviewRequest,
)

router = APIRouter()

SGWRISK = (
    "The Security Gateway usually blocks writes on 2018+ vehicles. This tool "
    "cannot undo a write; record the original value first."
)


def _store(request: Request) -> ConfirmTokenStore:
    return request.app.state.confirm


def _generation(ctx) -> str:
    return str(getattr(ctx.worker.backend, "generation", 0))


def _stale(exc: ConfirmError) -> errors.ApiError:
    return errors.ApiError("confirm_stale", "confirm", str(exc), status=exc.status)


async def _run(worker, name, job, timeout_s=60.0):
    """Run a job; a module we refused to touch is a refusal, not an adapter fault."""
    try:
        return await deps.run_job(worker, name, job, exclusive=True, timeout_s=timeout_s)
    except errors.ApiError as exc:
        if exc.kind == "adapter" and "refusing" in exc.message:
            raise errors.ApiError("refused", "refused", exc.message, http_status=403,
                                  status=exc.status) from exc
        raise


async def _preview(request: Request, kind: str, body, params: dict, read: Callable) -> dict:
    """``read(adapter, cancel)`` builds the request; hold it behind a fresh token."""
    service_id = "2E" if kind == "write-did" else "31"

    def job(ctx):
        with ctx.session(f"{kind}-preview", body.model_dump()) as record:
            def note(name, **detail) -> dict:
                return audit.record(ctx.store, record.id, "write-preview", name,
                             {"module": str(body.module), "bus": body.bus,
                              "service": service_id, "request": None, **detail})
            try:
                result = read(ctx.uds(), ctx.cancel)
            except Exception as exc:  # audit the refusal, then re-raise
                record.status = "refused"
                note(None, outcome="refused", error=str(exc)[:200])
                raise
            saved = note(result["request"], module=result["module"], request=result["request"],
                         current=result["current"], outcome="previewed")
            if logging_enabled() and not saved["stored"]:
                record.status = "refused"
                raise errors.ApiError("refused", "refused", guarded.NOT_SAVED, http_status=403,
                                      status="not_saved")
            entry = _store(request).issue(
                kind=kind, module=result["module"], bus=body.bus, request=result["request"],
                params={**params, "module": result["module"], "bus": body.bus,
                        "timeout_ms": body.timeout_ms, "generation": _generation(ctx),
                        "expected_current": result["current"],
                        "expected_level": result["unlocked_level"]})
            return {**result, "confirm_token": entry.token, "expires_in_s": entry.ttl_s,
                    "acknowledgement": entry.module, "warning": SGWRISK}

    return await _run(deps.get_worker(request), f"{kind}-preview", job, timeout_s=30.0)


async def _confirm(request: Request, kind: str, body: WriteConfirmRequest,
                   send: Callable) -> dict:
    """Send what the token names.

    ``send(adapter, params, **checks)`` does the transmit; ``checks`` are the ``cancel``
    and ``authorize`` it must consult right before it.
    """
    tokens = _store(request)
    try:
        entry = tokens.consume(body.confirm_token, kind=kind,
                               acknowledgement=body.acknowledgement)
    except ConfirmError as exc:
        raise _stale(exc) from exc
    params = dict(entry.params)

    def job(ctx):
        with ctx.session(kind, params) as record:
            def note(**detail) -> dict:
                return audit.record(ctx.store, record.id, "write-send", entry.request, {
                    "module": params["module"], "bus": params["bus"],
                    "service": entry.request[:2], "request": entry.request, **detail})
            try:
                # The adapter first, the token after: opening the port can change the
                # generation, and the token can expire while it opens.
                adapter = ctx.uds()
                token = {"kind": kind, "generation": _generation(ctx)}
                tokens.verify(entry.token, **token)
                result = send(adapter, params, cancel=ctx.cancel,
                              authorize=lambda: tokens.authorize(entry.token, **token))
            except ConfirmError as exc:
                record.status = exc.status
                note(sent=False, outcome=exc.status)
                raise _stale(exc) from exc
            except Exception as exc:  # audit, and never claim that it was or was not sent
                note(sent=None, outcome="error", error=str(exc)[:200])
                raise
            record.status = result["status"]
            result["audit"] = note(sent=result["sent"], outcome=result["status"],
                                   nrc=result.get("nrc"), current=result.get("current"))
            if result["status"] == "confirm_stale":
                raise errors.ApiError("confirm_stale", "confirm", result["reason"],
                                      status="precondition_changed",
                                      detail={"current": result["current"]})
            return result

    return await _run(deps.get_worker(request), kind, job)


@router.post("/writes/write-did", summary="Preview a 0x2E write (sends nothing)")
async def write_did_preview(request: Request, body: WriteDidPreviewRequest):
    module, did = deps.parse_can_id(body.module), deps.parse_did(body.did)
    data = deps.parse(service.parse_hex_payload, body.data)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    return await _preview(
        request, "write-did", body, {"did": "%04X" % did, "data": data},
        lambda adapter, cancel: service.preview_write_did(
            adapter, bus=body.bus, module=module, did=did, data=data, timeout_ms=timeout_ms,
            cancel=cancel))


@router.post("/writes/write-did/confirm", summary="Execute a reviewed 0x2E write")
async def write_did_confirm(request: Request, body: WriteConfirmRequest):
    return await _confirm(
        request, "write-did", body,
        lambda adapter, params, **checks: service.execute_write_did(
            adapter, bus=params["bus"], module=params["module"], did=int(params["did"], 16),
            data=params["data"], timeout_ms=params["timeout_ms"],
            expected_current=params["expected_current"],
            expected_level=params["expected_level"], **checks))


@router.post("/writes/routine", summary="Preview a 0x31 routine (sends nothing)")
async def routine_preview(request: Request, body: RoutinePreviewRequest):
    module, rid = deps.parse_can_id(body.module), deps.parse_did(body.rid)
    data = deps.parse(lambda text: service.parse_hex_payload(text, allow_empty=True), body.data)
    if body.sub not in (1, 2, 3):
        raise errors.validation("routine subfunction must be 1, 2 or 3")
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    return await _preview(
        request, "routine", body, {"rid": "%04X" % rid, "sub": body.sub, "data": data},
        lambda adapter, cancel: service.preview_routine(
            adapter, bus=body.bus, module=module, rid=rid, sub=body.sub, data=data,
            timeout_ms=timeout_ms, cancel=cancel))


@router.post("/writes/routine/confirm", summary="Execute a reviewed 0x31 routine")
async def routine_confirm(request: Request, body: WriteConfirmRequest):
    return await _confirm(
        request, "routine", body,
        lambda adapter, params, **checks: service.execute_routine(
            adapter, bus=params["bus"], module=params["module"], rid=int(params["rid"], 16),
            sub=params["sub"], data=params["data"], timeout_ms=params["timeout_ms"],
            expected_level=params["expected_level"], **checks))
