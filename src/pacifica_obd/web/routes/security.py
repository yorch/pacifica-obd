"""Security-access (``0x27``) routes (design §3.7).

Four explicit steps, nothing implicit:

* ``POST /api/security/explain`` — offline selector explanation; a refusal lists
  the candidate algorithms and an unlock is impossible.
* ``POST /api/security/seed``    — read one seed (read-only).
* ``POST /api/security/preview`` — read the seed, resolve the algorithm, compute
  the key and show the exact wire request; returns a **confirm token** bound to
  the held seed. Sends nothing.
* ``POST /api/security/unlock``  — accept only the token plus the typed module id
  and send the *reviewed* key against the held seed.

The sequence itself is :mod:`pacifica_obd.diag_session`, shared with the CLI and the
TUI: the session that issued the seed stays open while the user types (the bus worker
keeps it alive), because a new one would lock the module and void the seed. By default
no second ``27 <level>`` is ever sent. ``strict_seed_reread`` (a server setting, never
a client field) re-reads and compares instead; a changed seed aborts with no key sent.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from pacifica_obd import fca_keys
from pacifica_obd.diag_session import (
    UNLOCK_NOTICE,
    SessionKeeper,
    confirm_unlock,
    prepare_unlock,
)
from pacifica_obd.security import SecurityLeaseStore, normalize_module
from pacifica_obd.uds import read_wait, request_seed
from pacifica_obd.web import audit, deps, errors, service
from pacifica_obd.web.schemas import (
    SecurityPreviewRequest,
    SecuritySeedRequest,
    SecurityTargetRequest,
    SecurityUnlockRequest,
)

router = APIRouter()
#: The unlock route is registered *only* when writes are enabled; read-only mode
#: replaces it with a 403 handler in the app factory.
unlock_router = APIRouter()


def _leases(request: Request) -> SecurityLeaseStore:
    return request.app.state.security


def _generation(ctx) -> str:
    return str(getattr(ctx.worker.backend, "generation", 0))


def _target(body) -> str:
    if body.level % 2 == 0 or not 0x01 <= body.level <= 0x7D:
        raise errors.validation("security level must be an odd value in 0x01..0x7D")
    return "%03X" % deps.parse_can_id(body.module)


def _stale(message: str, status: str, **detail) -> errors.ApiError:
    return errors.ApiError("confirm_stale", "confirm", message, status=status, detail=detail)


async def _resolve(module: str, body):
    """The key algorithm for this module, or None and the reason (offline)."""
    provider, info = await asyncio.to_thread(
        fca_keys.resolve_builtin, module, body.level, device_id=body.device_id,
        variant_id=body.variant_id, supplier=body.supplier)
    return provider, {key: info.get(key) for key in (
        "status", "reason", "algorithm", "ecu", "request_id", "ignored_ids")} | {
        "candidates": info.get("candidates") or []}


@router.post("/security/explain", summary="Explain the 0x27 algorithm choice (offline)")
async def explain(request: Request, body: SecurityTargetRequest):
    _provider, info = await _resolve(_target(body), body)
    return {**info, "level": body.level, "notice": UNLOCK_NOTICE, "sent": False}


@router.post("/security/seed", summary="Read one 0x27 seed (no key sent)")
async def seed(request: Request, body: SecuritySeedRequest):
    module = _target(body)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)

    def job(ctx):
        with ctx.session("security-seed", body.model_dump()) as record:
            keeper = SessionKeeper.wrap(ctx.uds())
            session = keeper.open(body.bus, module, timeout_ms=timeout_ms)
            service.ensure_live(ctx.cancel)
            result = request_seed(keeper, body.level, wait=read_wait(timeout_ms),
                                  expect_header=session.response_id)
            record.status = result["status"]
            audit.record(ctx.store, record.id, "security-seed", f"{module} 27{body.level:02X}",
                         {"module": module, "bus": body.bus, "level": "%02X" % body.level,
                          "status": result["status"],
                          "seed_bytes": len(result["seed"] or "") // 2})
            return {**result, "module": module, "bus": body.bus, "sent": False}

    # A fresh seed request supersedes any lease previously previewed for this
    # target, so an old token cannot send a key against a newer challenge.
    _leases(request).invalidate(module, body.level, body.bus)
    return await deps.run_job(deps.get_worker(request), "security-seed", job, exclusive=True,
                              timeout_s=30.0)


@router.post("/security/preview",
             summary="Compute the key and show the exact bytes (sends nothing)")
async def preview(request: Request, body: SecurityPreviewRequest):
    module = _target(body)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    provider, info = await _resolve(module, body)
    if provider is None:
        # Refuse **before** touching the bus: no key on an unresolved choice.
        return {**info, "algorithm": None, "seed": None, "key": None, "request": None,
                "confirm_token": None, "sent": False}

    def job(ctx):
        with ctx.session("security-preview", body.model_dump(exclude={"timeout_ms"})) as record:
            keeper = SessionKeeper.wrap(ctx.uds())
            service.ensure_live(ctx.cancel)
            result = prepare_unlock(
                keeper, _leases(request), bus=body.bus, module=module, level=body.level,
                provider=provider, generation=_generation(ctx), timeout_ms=timeout_ms,
                cancel=ctx.cancel)
            record.status = result["status"]
            audit.record(ctx.store, record.id, "security-preview",
                         f"{module} 27{body.level:02X}",
                         {"module": module, "bus": body.bus, "level": "%02X" % body.level,
                          "status": result["status"], "algorithm": info["algorithm"],
                          "seed_bytes": len(result["seed"] or "") // 2, "sent": False,
                          "outcome": "previewed" if result["token"] else result["status"]})
            token = result.pop("token")
            return {**info, **result, "confirm_token": token,
                    "expires_in_s": result.get("ttl_s"), "notice": UNLOCK_NOTICE,
                    "hold_remaining_s": round(keeper.hold_remaining(), 1)}

    return await deps.run_job(deps.get_worker(request), "security-preview", job, exclusive=True,
                              timeout_s=30.0)


@unlock_router.post("/security/unlock", summary="Send a reviewed 0x27 key (write)")
async def unlock(request: Request, body: SecurityUnlockRequest):
    leases = _leases(request)
    lease = leases.lookup(body.confirm_token)
    if lease is None:
        raise _stale("this preview expired; review the key again", "expired")
    if lease.used:
        raise _stale("this preview was already used; review the key again", "consumed")
    # The typed acknowledgement must name the module, before any bus access.
    try:
        acknowledged = normalize_module(body.acknowledgement)
    except ValueError as exc:
        raise _stale(str(exc), "acknowledgement") from exc
    if acknowledged != lease.module:
        raise _stale(f"type the module id ({lease.module}) to confirm", "acknowledgement",
                     module=lease.module)

    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    strict = bool(deps.get_settings(request).strict_seed_reread)
    target = {"module": lease.module, "level": lease.level, "bus": lease.bus}

    def job(ctx):
        with ctx.session("security-unlock", {**target, "strict": strict}) as record:
            def note(kind, **detail) -> None:
                audit.record(ctx.store, record.id, kind, f"{lease.module} 27{lease.level + 1:02X}",
                             {"module": lease.module, "bus": lease.bus,
                              "level": "%02X" % (lease.level + 1),
                              "key_bytes": len(lease.key_hex or "") // 2, **detail})
            try:
                keeper = SessionKeeper.wrap(ctx.uds())
                service.ensure_live(ctx.cancel)
                result = confirm_unlock(
                    keeper, leases, body.confirm_token, **target, generation=_generation(ctx),
                    timeout_ms=timeout_ms, strict_seed_reread=strict, cancel=ctx.cancel)
            except Exception as exc:  # the key may or may not have gone out: say so
                note("security-send", sent=None, outcome="error", error=str(exc)[:200])
                raise
            status = record.status = result["status"]
            if not result["sent"] and status != "not_sent":
                note("security-refused", sent=False, status=status, reason=result["reason"])
                raise _stale(result["reason"], status)
            note("security-send", sent=result["sent"], outcome=status,
                 unlocked=result["unlocked"], nrc=result.get("nrc"))
            return {**result, "strict": strict, "re_read": strict,
                    "hold_remaining_s": round(keeper.hold_remaining(), 1)}

    return await deps.run_job(deps.get_worker(request), "security-unlock", job, exclusive=True,
                              timeout_s=30.0)
