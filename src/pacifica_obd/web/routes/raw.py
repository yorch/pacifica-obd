"""Raw console routes (design §3.14): one bounded command, tier-classified.

* ``GET  /api/raw/allowlist`` — the read/confirm/deny tables as data, so the UI
  and the tests share :mod:`pacifica_obd.raw_guard` as one source of truth. With
  ``?command=`` it also returns the classification of that command, which is how
  the console's tier badge stays exactly in step with the server.
* ``POST /api/raw`` — send one command. The **read** tier is sent immediately
  through the serialized :class:`BusWorker` job path (the handler never touches
  the adapter). The **confirm** tier is refused in read-only mode; in write mode
  it acquires the adapter, binds the token to that adapter generation, and
  returns a single-use confirm token. The **deny** tier (including anything the
  parser rejects) is refused with 4xx and never reaches the adapter.
* ``POST /api/raw/confirm`` — accept **only** the token and the typed
  acknowledgement, and send the reviewed bytes. Mirrors ``routes/writes.py``: the
  command bytes live server-side, the tier and the bytes are re-checked inside the
  same job, the adapter is acquired before the generation check, the cancellation
  flag is checked immediately before transmit, and the outcome is written to the
  ``events`` table with the exact bytes.

A hex request names its **target** (module and bus). The adapter is aimed at it in the
same job, right before the bytes go out, and the confirm token is bound to it: which
module an earlier read, a scan or a raw ``ATSH`` left selected never matters.

Two bypasses were closed after adversarial review (see ``tests/test_web_raw.py``):

* **Framing.** ``ATCAF0`` is refused outright: with auto-formatting off the
  adapter sends the hex bytes literally, so the first data byte becomes the
  ISO-TP PCI and ``0104000000000000`` would deliver service ``04`` (clear DTCs)
  while classifying as a mode-01 read. Before every hex request this module still
  re-asserts ``ATCAF1`` and refuses if the adapter does not confirm it, so framing
  left off by something else (a prior CLI ``raw``, another app) cannot smuggle a
  service through this endpoint either.
* **Argument-bearing AT writes.** ``ATWM``/``ATSW`` take an argument, so the deny
  families are matched as prefixes, not exact strings.
"""

from __future__ import annotations

import asyncio
from typing import Callable

from fastapi import APIRouter, Request

from pacifica_obd import pacifica_data, raw_guard
from pacifica_obd.adapter import (
    AdapterError,
    address_module,
    configure_bus,
    reset_flow_control,
)
from pacifica_obd.uds import collect_frames, messages_from_frames, parse_uds_frame
from pacifica_obd.web import audit, deps, errors, service
from pacifica_obd.web.confirm import ConfirmError, ConfirmTokenStore
from pacifica_obd.web.schemas import RawCommandRequest, RawConfirmRequest

router = APIRouter()

RAW_WARNING = {
    "hex": "The exact bytes go to the module named here and may change it. This tool cannot "
           "undo that.",
    "at": "The exact bytes go to the adapter and can change its state (headers, "
          "filters, protocol framing). This tool cannot undo that.",
}


def _store(request: Request) -> ConfirmTokenStore:
    return request.app.state.confirm


def _generation(ctx) -> str:
    return str(getattr(ctx.worker.backend, "generation", 0))


def _acknowledged(lines) -> bool:
    """True only when *every* non-empty line is a clean ``OK``.

    Substring matching accepted ``"NOT OK"``, and returning on the first ``OK``
    accepted a contradictory response such as ``["OK", "?"]`` — so a request could
    go out after the adapter had signalled a problem. The adapter answers a
    command with one line, so anything else is a refusal.
    """
    seen = [str(line).strip().upper() for line in (lines or [])]
    seen = [text for text in seen if text]
    if not seen:
        return False
    return all(text in {"OK", "OK."} for text in seen)


def _stale(exc: ConfirmError) -> errors.ApiError:
    return errors.ApiError("confirm_stale", "confirm", str(exc), status=exc.status)


def _refused(decision: raw_guard.Decision) -> errors.ApiError:
    return errors.ApiError(
        "raw_refused", "refused", decision.reason, http_status=403,
        status="refused",
        detail={"tier": decision.tier, "command": decision.command,
                "note": decision.note, "pointer": decision.pointer},
    )


async def _audit_refusal(request: Request, decision: raw_guard.Decision, outcome: str) -> None:
    """Record a refused raw command, so the trail covers attempts, not just sends.

    Best-effort like every other audit path, and it never touches the adapter: this
    is for the commands that are refused *before* a job is submitted. The worker's own
    store belongs to the worker thread, so this opens one of its own and closes it.
    """
    factory = deps.get_worker(request).store_factory

    def write() -> None:
        store = factory() if factory else None
        if store is None:
            return
        try:
            session_id = store.start_session("raw-refused", {"command": decision.command})
            audit.record(store, session_id, "raw-refused", decision.command,
                         {"command": decision.command, "tier": decision.tier,
                          "service": decision.service, "sent": False,
                          "outcome": outcome, "reason": decision.reason[:200]})
            store.finish_session(session_id, "refused")
        finally:
            store.close()

    try:
        await asyncio.to_thread(write)
    except Exception:  # noqa: BLE001 - auditing must never break a refusal path
        pass


def _parse_lines(lines) -> tuple[str | None, str | None, list[dict]]:
    """Reuse the UDS frame reassembly for the raw adapter lines."""
    text_lines = [str(line) for line in lines]
    frames: list[dict] = []
    for header, group in collect_frames(text_lines):
        for message in messages_from_frames(group):
            frames.append({"response_id": header, "uds": message,
                           "service": message[:2] if len(message) >= 2 else None})
    response_id, uds_hex = parse_uds_frame(text_lines)
    return response_id, uds_hex, frames


def _target(decision: raw_guard.Decision, body: RawCommandRequest) -> dict:
    """``{module, bus}`` a hex request goes to; both None for the adapter itself."""
    if decision.kind != "hex":
        return {"module": None, "bus": None}
    if body.module in (None, ""):
        raise errors.validation("choose the module this request goes to, such as 7E0",
                                code="raw_target_required")
    return {"module": "%03X" % deps.parse_can_id(body.module), "bus": body.bus}


def _named(target: dict) -> dict:
    row = pacifica_data.module_row(target["module"]) if target["module"] else None
    return {**target, "module_name": (row or {}).get("name")}


def _result(decision: raw_guard.Decision, target: dict, lines) -> dict:
    response_id, uds_hex, frames = _parse_lines(lines)
    return {
        **{key: getattr(decision, key) for key in (
            "tier", "command", "kind", "service", "reason", "note", "pointer")},
        **_named(target),
        "lines": [str(line) for line in lines],
        "response_id": response_id,
        "uds": uds_hex,
        "frames": frames,
        "sent": True,
    }


def _send(adapter, decision: raw_guard.Decision, target: dict, timeout_ms: int,
          ready: Callable[[], None]) -> list[str]:
    """Send exactly the classified bytes to the target, in automatic ISO-TP framing.

    ``ready`` raises if it must not go out any more; it runs after the setup.
    """
    if decision.kind == "hex":
        configure_bus(adapter, target["bus"], timeout_ms)
        reset_flow_control(adapter)
        address_module(adapter, target["module"])
        # Framing off turns the first data byte into the PCI, so a hex "read" could
        # deliver any service; and CAN extended addressing (ATCEA) moves the first
        # data byte into the address position, which ATCAF1 does not undo. Restore
        # framing and refuse if it is not accepted.
        if not _acknowledged(adapter.cmd("ATCAF1")):
            raise AdapterError(
                "the adapter would not restore ISO-TP automatic formatting "
                "(ATCAF1); refusing to send a hex request"
            )
    ready()
    return list(adapter.cmd(decision.command, wait=service.read_wait(timeout_ms)))


async def _transmit(request: Request, decision: raw_guard.Decision, target: dict,
                    timeout_ms: int, token: str | None = None) -> dict:
    """Send one classified command and record it. ``token`` is the confirmation, if any."""
    tokens = _store(request)

    def job(ctx):
        args = {"command": decision.command, "tier": decision.tier, **target}
        with ctx.session("raw", args) as record:
            def note(**detail) -> dict:
                return audit.record(ctx.store, record.id, "raw-send", decision.command,
                                    {**args, **detail})
            try:
                adapter = ctx.uds()  # acquisition can change the generation: do it first
                claim = {"kind": "raw", "generation": _generation(ctx)}
                if token is not None:
                    tokens.verify(token, **claim)
                service.ensure_live(ctx.cancel)

                def ready() -> None:
                    # Again, last: the setup takes time, and Stop or the token's
                    # expiry can fall within it.
                    service.ensure_live(ctx.cancel)
                    if token is not None:
                        tokens.authorize(token, **claim)

                lines = _send(adapter, decision, target, timeout_ms, ready)
            except ConfirmError as exc:
                record.status = exc.status
                note(sent=False, outcome=exc.status)
                raise _stale(exc) from exc
            except service.OperationCancelled:
                raise
            except Exception as exc:  # audit, never claim transmission
                note(sent=None, outcome="error", error=str(exc)[:200])
                raise
            result = _result(decision, target, lines)
            result["audit"] = note(sent=True, outcome="ok", lines=result["lines"][:16],
                                   response_id=result["response_id"])
            return result

    return await deps.run_job(deps.get_worker(request), "raw", job, exclusive=True,
                              timeout_s=30.0)


# --------------------------------------------------------------------------- #
# the tiers as data
# --------------------------------------------------------------------------- #
@router.get("/raw/allowlist", summary="Raw console tiers (read / confirm / deny)")
async def allowlist(request: Request, command: str | None = None):
    payload = raw_guard.allowlist()
    payload["read_only"] = bool(deps.get_settings(request).read_only)
    if command is not None:
        payload["decision"] = raw_guard.classify(command).as_dict()
    return payload


# --------------------------------------------------------------------------- #
# send (read) or preview (confirm)
# --------------------------------------------------------------------------- #
@router.post("/raw", summary="Send one raw command (read tier) or preview it (confirm tier)")
async def raw_send(request: Request, body: RawCommandRequest):
    worker = deps.get_worker(request)
    decision = raw_guard.classify(body.command)
    if decision.kind == "invalid":
        await _audit_refusal(request, decision, "invalid")
        raise errors.validation(decision.reason, code="raw_invalid")
    if decision.tier == raw_guard.DENY:
        await _audit_refusal(request, decision, "denied")
        raise _refused(decision)

    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    target = _target(decision, body)

    if decision.tier == raw_guard.CONFIRM:
        if deps.get_settings(request).read_only:
            raise errors.readonly(
                "raw confirm-tier commands need --allow-writes; the read tier "
                "is always available"
            )

        def preview_job(ctx):
            # Acquire the adapter so the token binds the generation of the
            # connection that will actually send the bytes.
            ctx.uds()
            entry = _store(request).issue(
                kind="raw", module=target["module"] or "adapter", bus=target["bus"] or "",
                request=decision.command, ack=decision.command,
                params={"command": decision.command, "timeout_ms": timeout_ms, **target,
                        "generation": _generation(ctx)},
                ttl_s=120.0,
            )
            with ctx.session("raw-preview", {"command": decision.command, **target}) as record:
                audit.record(ctx.store, record.id, "raw-preview", decision.command,
                             {"command": decision.command, "tier": raw_guard.CONFIRM, **target,
                              "sent": False, "outcome": "previewed"})
            return {"token": entry.token, "ack": entry.ack, "ttl_s": entry.ttl_s}

        prepared = await deps.run_job(worker, "raw-preview", preview_job,
                                      exclusive=True, timeout_s=30.0)
        return {
            "tier": raw_guard.CONFIRM,
            "sent": False,
            "command": decision.command,
            **_named(target),
            "reason": decision.reason,
            "note": decision.note,
            "pointer": decision.pointer,
            "confirm_token": prepared["token"],
            "acknowledgement": prepared["ack"],
            "request": decision.command,
            "expires_in_s": prepared["ttl_s"],
            "warning": RAW_WARNING["hex" if decision.kind == "hex" else "at"],
        }

    return await _transmit(request, decision, target, timeout_ms)


# --------------------------------------------------------------------------- #
# confirm (write mode only): send the reviewed bytes
# --------------------------------------------------------------------------- #
@router.post("/raw/confirm", summary="Send a reviewed confirm-tier raw command")
async def raw_confirm(request: Request, body: RawConfirmRequest):
    try:
        entry = _store(request).consume(body.confirm_token, kind="raw",
                                        acknowledgement=body.acknowledgement)
    except ConfirmError as exc:
        raise _stale(exc) from exc

    params = dict(entry.params)
    decision = raw_guard.classify(params.get("command"))
    # Defence in depth: a token may never carry a deny-tier or malformed command
    # onto the transmit path, and the bytes must be exactly what was previewed.
    if (decision.kind == "invalid" or decision.tier != raw_guard.CONFIRM
            or decision.command != entry.request):
        raise errors.ApiError("confirm_stale", "confirm",
                              "this token does not name a confirm-tier command",
                              status="tier_mismatch")

    target = {"module": params.get("module"), "bus": params.get("bus")}
    if decision.kind == "hex" and not (target["module"] and target["bus"]):
        raise errors.ApiError("confirm_stale", "confirm", "this token names no target module",
                              status="target_missing")
    return await _transmit(request, decision, target, params["timeout_ms"], body.confirm_token)
