"""Repairs: a scan before, the work, a scan after, and what changed between them.

A repair lives in the database, so it survives a restart. Its scans are ordinary stored
sessions; the repair only says which part each one plays.

``clear_router`` is the one place where the web app can clear codes (mode ``04``). The app
registers it only with writes enabled, and the step is guarded further here:

* only inside an open repair whose first scan finished, so the evidence is kept;
* the preview reads the codes, the freeze frame and the self-tests again; they are stored
  with the repair **before** the request goes out, or it does not go out;
* the car must name itself, as the car of the repair, and stand still with its engine off;
* the token works once, for two minutes, on the same adapter connection, after typing CLEAR;
* car, engine and codes are checked again in the job that sends, right before it sends;
* it is sent once. An unclear answer is reported as unclear, and nothing can be cleared
  again before a new scan has shown what is there.
"""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request

from pacifica_obd import obd_generic
from pacifica_obd.adapter import AdapterError
from pacifica_obd.elm import Elm327Error
from pacifica_obd.profiles import normalize_vin
from pacifica_obd.web import audit, deps, errors, repairs, service
from pacifica_obd.web import reports as reports_mod
from pacifica_obd.web import summary as one_page
from pacifica_obd.web.confirm import ConfirmError
from pacifica_obd.web.routes.uds import car_vin
from pacifica_obd.web.schemas import (
    ClearCodesPreviewRequest,
    RepairRequest,
    RepairScanRequest,
    WriteConfirmRequest,
)

router = APIRouter()
clear_router = APIRouter()

ACK = "CLEAR"
WHOLE_CAR = {"bus": "both", "start": "700", "end": "7FF", "timeout_ms": 100}
CLEAR_WARNING = (
    "This erases the codes, their freeze frame and the self-tests of the engine computer and "
    "the other emissions modules. It cannot be undone. Brake, airbag and body modules keep "
    "their codes. On 2018 and newer cars the Security Gateway usually blocks this.")


# --------------------------------------------------------------------------- #
# reading and judging a stored repair
# --------------------------------------------------------------------------- #
def _refused(message: str, code: str = "refused") -> errors.ApiError:
    return errors.ApiError(code, "refused", message, http_status=409)


def _store(request: Request):
    store = deps.get_worker(request).store()
    if store is None or not store.available:
        raise errors.ApiError(
            "history_off", "refused", "Repairs need the saved history, which is switched off or "
            "cannot be written. Start the server without --no-log.", http_status=409)
    return store


def _find(store, repair_id: int) -> dict:
    repair = store.repair(repair_id)
    if repair is None:
        raise errors.not_found(f"no repair {repair_id}", code="repair_not_found")
    return repair


def _last(repair: dict, kind: str) -> dict | None:
    return next((step for step in reversed(repair["steps"]) if step["kind"] == kind), None)


def _clears(repair: dict) -> list[dict]:
    """Clears that reached the car, or may have."""
    return [step for step in repair["steps"]
            if step["kind"] == "clear" and step["detail"].get("status") != "not_sent"]


def _car_steps(store, repair: dict) -> list[dict]:
    """Every step on this car, whichever repair it belongs to: a clear changes them all."""
    known = {repair["vin"]} | set().union(*map(_vins, repair["steps"])) - {None}
    others = [store.repair(row["id"]) for row in store.repairs(limit=100_000)
              if row["vin"] in known and row["id"] != repair["id"]]
    return [step for one in [repair, *others] if one for step in one["steps"]]


# Sessions are numbered in the order they ran, also when an earlier one was adopted later.
def _cleared_since(steps: list[dict], session_id: int) -> list[dict]:
    """Clears that took effect, or may have, after that session."""
    return [step for step in _clears({"steps": steps})
            if step["detail"].get("status") != "refused" and step["session_id"] > session_id]


def _unchecked_clear(steps: list[dict]) -> bool:
    """True if codes were or may have been cleared and nobody read the engine's list since."""
    looked = max((step["session_id"] for step in steps if step["detail"].get("engine_read")),
                 default=0)
    return bool(_cleared_since(steps, looked))


def _vins(step: dict | None) -> set[str]:
    return set((step or {}).get("detail", {}).get("vins") or [])


def _same_car(known: set[str], found: set[str]) -> bool | None:
    """None if one side did not name its car. A used module can add a second VIN."""
    return bool(known & found) if known and found else None


def _stage(store, repair: dict) -> str:
    before, after = _last(repair, "before"), _last(repair, "after")
    if repair["closed_at"]:
        return "closed"
    if before is None:
        return "needs_before"
    if after is None or _cleared_since(_car_steps(store, repair), after["session_id"]):
        return "working"
    return "checked"


def _read_at(store, step: dict) -> str:
    """When the car was read; an earlier scan was added to the repair later than that."""
    session = store.session(step["session_id"]) if step["session_id"] else None
    return (session or {}).get("started_at") or step["ts"]


def _view(store, repair: dict) -> dict:
    """The repair as the screen shows it, with the comparison if there is one."""
    before, after = _last(repair, "before"), _last(repair, "after")
    result, steps = None, _car_steps(store, repair)
    if before and after:
        outdated = _cleared_since(steps, after["session_id"])
        result = repairs.assess(
            reports_mod.dump_from_session(store, before["session_id"]),
            reports_mod.dump_from_session(store, after["session_id"]),
            readiness=after["detail"].get("readiness"),
            cleared=any(step not in outdated
                        for step in _cleared_since(steps, before["session_id"])),
            same_car=_same_car(_vins(before), _vins(after)))
        result["outdated"] = bool(outdated)
    shown = [{**step, "read_at": _read_at(store, step)} for step in repair["steps"]]
    return {**repair, "steps": shown, "stage": _stage(store, repair), "result": result,
            "may_clear_again": not _unchecked_clear(steps)}


async def _shown(request: Request, repair_id: int) -> dict:
    store = _store(request)
    return await asyncio.to_thread(lambda: _view(store, _find(store, repair_id)))


# --------------------------------------------------------------------------- #
# repairs
# --------------------------------------------------------------------------- #
@router.get("/repairs", summary="Repairs, open ones first")
async def list_repairs(request: Request):
    store = deps.get_worker(request).store()
    if store is None or not store.available:
        return {"available": False, "repairs": []}

    def rows():
        found = [store.repair(row["id"]) for row in store.repairs()]
        return [{**{key: row[key] for key in ("id", "title", "created_at", "closed_at", "vin")},
                 "stage": _stage(store, row)} for row in found if row]

    return {"available": True, "repairs": await asyncio.to_thread(rows)}


@router.post("/repairs", summary="Start a repair")
async def start_repair(request: Request, body: RepairRequest):
    title = " ".join(body.title.split())
    if not title:
        raise errors.validation("give the repair a name")
    store = _store(request)

    def create() -> int:
        step = None if body.session_id is None else _earlier_scan(store, body.session_id)
        repair_id = store.add_repair(title)
        if repair_id is None or (step and store.add_repair_step(
                repair_id, "before", body.session_id, step) is None):
            raise errors.ApiError("not_saved", "internal", "the repair could not be saved")
        if step:
            store.set_repair_vin(repair_id, next(iter(step["vins"]), None))
        return repair_id

    return await _shown(request, await asyncio.to_thread(create))


def _earlier_scan(store, session_id: int) -> dict:
    """A stored session as the "before" of a repair; refused if it read no module's codes."""
    dump = reports_mod.dump_from_session(store, session_id)
    if not any(module["dtc_status"] == "ok" for module in dump["modules"]):
        raise errors.validation("no module's trouble codes were read in that session")
    session = store.session(session_id)
    try:
        args = json.loads(session.get("args") or "{}")
    except ValueError:
        args = {}
    scope = {key: args[key] if args.get(key) is not None else default
             for key, default in WHOLE_CAR.items()}
    if args.get("module") is not None:
        scope["start"] = scope["end"] = args["module"]
    for key in ("start", "end"):  # the command line stores numbers, the web app hex text
        scope[key] = deps.parse(service.parse_can_id, "%03X" % scope[key]
                                if isinstance(scope[key], int) else scope[key])
        scope[key] = "%03X" % scope[key]
    if scope["bus"] not in ("both", "can-c", "can-ihs"):
        raise errors.validation("that session does not say which network it read")
    scope["timeout_ms"] = deps.parse_timeout_ms(scope["timeout_ms"])
    vin = normalize_vin(session.get("vin"))
    return {"scope": scope, "complete": not dump["aborted"], "vins": [vin] if vin else [],
            "readiness": None, "freeze": None, "earlier": True, "engine_read": _engine_read(dump),
            "whole": all(scope[key] == WHOLE_CAR[key] for key in ("bus", "start", "end"))}


def _engine_read(dump: dict) -> bool:
    return dump["generic"]["dtcs"]["read"]["stored"] == "ok"


@router.get("/repairs/{repair_id}", summary="One repair, its steps and the comparison")
async def show_repair(request: Request, repair_id: int):
    return await _shown(request, repair_id)


@router.post("/repairs/{repair_id}/close", summary="Close a repair")
async def close_repair(request: Request, repair_id: int):
    store = _store(request)
    _find(store, repair_id)
    await asyncio.to_thread(store.close_repair, repair_id)
    return await _shown(request, repair_id)


@router.post("/repairs/{repair_id}/summary", summary="A report of the newest scan, for one page")
async def summary(request: Request, repair_id: int):
    store = _store(request)
    demo = deps.get_settings(request).demo
    registry = request.app.state.reports

    def make():
        repair = _find(store, repair_id)
        first, after = _last(repair, "before"), _last(repair, "after")
        if first is None:
            raise _refused("Scan the car first.", "no_before")
        latest = after or first
        dump = reports_mod.dump_from_session(store, latest["session_id"])
        # A stored session has no self-tests or freeze frame; the repair kept them.
        dump["generic"] = {**dump["generic"], "readiness": latest["detail"].get("readiness"),
                           "freeze": latest["detail"].get("freeze")}
        if demo and not dump.get("demo"):
            dump = reports_mod.mark_demo(dump)
        about = _for_summary(store, repair, first, after)
        # The same page again, so what the owner typed on it stays.
        report = registry.for_repair(about) or registry.add(
            dump, ["html", "json"], source="session", repair=about)
        return report.meta()

    return await asyncio.to_thread(make)


def _for_summary(store, repair: dict, first: dict, after: dict | None) -> dict:
    """What the page says about the repair. Clears are told, because they erase evidence."""
    steps, notes = _car_steps(store, repair), []
    latest = after or first
    for step in _cleared_since(steps, first["session_id"]):
        sure = step["detail"].get("status") == "ok"
        text = (f"Engine codes {'were' if sure else 'may have been'} cleared on "
                f"{one_page.when(step['ts'])}")
        notes.append(text + (", after the scan on this page." if step["session_id"]
                             > latest["session_id"] else "."))
    # The newest scan often has none, because clearing erased it: then the older one counts.
    kept = next((step for step in (latest, first)
                 if (step["detail"].get("freeze") or {}).get("dtc")), None)
    return {"id": repair["id"], "session_id": latest["session_id"], "title": repair["title"],
            "result": _view(store, repair)["result"], "notes": notes,
            "before_at": _read_at(store, first), "after_at": after and _read_at(store, after),
            "freeze": kept and kept["detail"]["freeze"],
            "freeze_from": " (from the first scan)" if kept is first and after else ""}


@router.post("/repairs/{repair_id}/reopen", summary="Open a closed repair again")
async def reopen_repair(request: Request, repair_id: int):
    store = _store(request)
    _find(store, repair_id)
    await asyncio.to_thread(store.close_repair, repair_id, False)
    return await _shown(request, repair_id)


def _may_scan(repair: dict, kind: str) -> None:
    if repair["closed_at"]:
        raise _refused("This repair is closed. Open it again first.", "repair_closed")
    if kind == "after" and _last(repair, "before") is None:
        raise _refused("Scan the car before the repair first.", "no_before")
    if kind == "before" and (_last(repair, "after") or _clears(repair)):
        raise _refused("The first scan cannot be replaced any more.", "before_fixed")


def _other_car(known: set[str], found: set[str]) -> errors.ApiError:
    return errors.ApiError(
        "different_car", "validation",
        f"This repair is about the car {sorted(known)[0]}, but the connected car says it is "
        f"{sorted(found)[0]}.", http_status=409)


@router.post("/repairs/{repair_id}/scan", summary="Scan the car before or after the work")
async def scan(request: Request, repair_id: int, body: RepairScanRequest):
    store = _store(request)
    _may_scan(_find(store, repair_id), body.kind)

    def job(ctx):
        # Again, now that nothing else can run in between.
        repair = _find(store, repair_id)
        _may_scan(repair, body.kind)
        before = _last(repair, "before") if body.kind == "after" else None
        # The same question both times, or a module could go missing only by not being asked.
        scope = before["detail"].get("scope") or WHOLE_CAR if before else WHOLE_CAR
        known = _vins(before)
        with ctx.session("repair-scan", {**scope, "repair_id": repair_id,
                                         "kind": body.kind}) as record:
            early = None
            try:
                conn = ctx.obd()
                early = obd_generic.read_vin(conn)
                if _same_car(known, {early} if early else set()) is False:
                    raise _other_car(known, {early})  # before a scan of minutes
            except (AdapterError, Elm327Error):
                pass  # the scan below reads what it can and says what it could not
            dump = reports_mod.build_web_dump(
                ctx, record, bus=scope["bus"], start=service.parse_can_id(scope["start"]),
                end=service.parse_can_id(scope["end"]),
                timeout_ms=service.parse_timeout_ms(scope["timeout_ms"]))
            if not any(module["dtc_status"] == "ok" for module in dump["modules"]):
                # A comparison needs modules. The session itself stays in the history.
                return {"added": False, "cancelled": ctx.cancelled()}
            vins = sorted({vin for vin in (early, dump["vehicle"].get("vin")) if vin})
            if _same_car(known, set(vins)) is False:
                raise _other_car(known, set(vins))
            if record.id is None:  # a step without its session could never be shown
                raise errors.ApiError("not_saved", "internal", "the scan could not be saved")
            _may_scan(_find(store, repair_id), body.kind)  # it may have been closed meanwhile
            readiness = dump["generic"].get("readiness")
            step = store.add_repair_step(repair_id, body.kind, record.id, {
                "scope": scope, "vins": vins, "freeze": dump["generic"].get("freeze"),
                "readiness": readiness if (readiness or {}).get("available") else None,
                "engine_read": _engine_read(dump),
                "whole": all(scope[key] == WHOLE_CAR[key] for key in ("bus", "start", "end")),
                "complete": not dump["aborted"] and not ctx.cancelled()})
            if step is None:
                raise errors.ApiError("not_saved", "internal", "the scan could not be saved")
            if body.kind == "before":
                store.set_repair_vin(repair_id, dump["vehicle"].get("vin") or early)
            return {"added": True, "cancelled": ctx.cancelled()}

    outcome = await deps.run_job(deps.get_worker(request), "repair-scan", job, timeout_s=900.0)
    return {**outcome, "repair": await _shown(request, repair_id)}


# --------------------------------------------------------------------------- #
# clearing the engine's codes, as a step of a repair
# --------------------------------------------------------------------------- #
def _may_clear(store, repair: dict) -> None:
    before = _last(repair, "before")
    if repair["closed_at"]:
        raise _refused("This repair is closed. Open it again first.", "repair_closed")
    if before is None or not (before["detail"].get("complete") and before["detail"].get("whole")):
        raise _refused("Scan the whole car first. Clearing erases the evidence, so a finished "
                       "scan has to be saved before.", "no_before")
    if _unchecked_clear(_car_steps(store, repair)):
        raise _refused("Codes of this car were already cleared, or may have been, and the "
                       "engine has not been read since. Scan the car before you clear again.",
                       "check_first")
    if not _vins(before):
        raise _refused("The first scan does not say which car it is from, so codes cannot be "
                       "cleared here.", "unknown_car")


def _codes_key(codes: dict) -> list:
    return [sorted(row["code"] for row in codes[kind]) if codes.get(kind) is not None else None
            for kind in obd_generic.CODE_KINDS]


def _check_car(conn, repair: dict, vin: str | None) -> None:
    known = _vins(_last(repair, "before"))
    if vin is None:
        raise _refused("The car did not say which one it is, so nothing was cleared.",
                       "unknown_car")
    if vin not in known:
        raise _other_car(known, {vin})
    reason = obd_generic.moving_reason(conn)
    if reason:
        raise _refused(reason, "not_standing")


@clear_router.post("/writes/clear-codes", summary="Preview clearing the engine's codes")
async def clear_preview(request: Request, body: ClearCodesPreviewRequest):
    store = _store(request)
    _may_clear(store, _find(store, body.repair_id))

    def job(ctx):
        repair = _find(store, body.repair_id)
        _may_clear(store, repair)
        with ctx.session("clear-codes-preview", body.model_dump()) as record:
            def note(outcome, **detail) -> None:
                audit.record(store, record.id, "write-preview", "04", {
                    "service": "04", "request": "04", "repair_id": repair["id"],
                    "outcome": outcome, **detail})
            try:
                conn = ctx.obd()
                obd_generic.require_link(conn)
                vin = asked = obd_generic.read_vin(conn)
                if vin is None:  # some cars name themselves only over UDS
                    vin = car_vin(ctx, [("can-c", "7E0")], 100)
                    conn = ctx.obd()
                record.vin = vin
                _check_car(conn, repair, vin)
                codes = obd_generic.read_codes(conn)
                if codes["read"]["stored"] != "ok":
                    raise _refused("The engine's codes could not be read, so there would be no "
                                   "record of what was cleared.", "codes_unread")
                if not codes["stored"] and not codes["pending"]:
                    raise _refused(
                        "Only permanent codes are left. The car removes those by itself after its "
                        "own tests, and clearing would only start these tests again."
                        if codes["permanent"] else "The engine has no codes to clear.",
                        "nothing_to_clear")
                freeze = obd_generic.read_freeze(conn)
                readiness = obd_generic.read_readiness(conn)
            except Exception as exc:
                record.status = "refused"
                note("refused", error=str(exc)[:200])
                raise
            store.add_generic_codes(record.id, vin, codes)
            evidence = {"codes": codes, "freeze": freeze, "readiness": readiness}
            entry = request.app.state.confirm.issue(
                kind="clear-codes", module="engine", bus="can-c", request="04", ack=ACK,
                params={"repair_id": repair["id"], "vin": vin, "mode09": asked is not None,
                        "evidence": evidence,
                        "generation": str(getattr(ctx.worker.backend, "generation", 0))})
            note("previewed", codes=_codes_key(codes))
            return {**evidence, "vin": vin, "request": "04", "sent": False,
                    "confirm_token": entry.token, "expires_in_s": entry.ttl_s,
                    "acknowledgement": ACK, "warning": CLEAR_WARNING}

    return await deps.run_job(deps.get_worker(request), "clear-codes-preview", job,
                              exclusive=True, timeout_s=60.0)


@clear_router.post("/writes/clear-codes/confirm", summary="Clear the engine's codes, once")
async def clear_confirm(request: Request, body: WriteConfirmRequest):
    store = _store(request)
    tokens = request.app.state.confirm

    def stale(exc: ConfirmError) -> errors.ApiError:
        return errors.ApiError("confirm_stale", "confirm", str(exc), status=exc.status)

    try:
        entry = tokens.consume(body.confirm_token, kind="clear-codes",
                               acknowledgement=body.acknowledgement)
    except ConfirmError as exc:
        raise stale(exc) from exc
    params = entry.params
    repair_id = params["repair_id"]

    def job(ctx):
        with ctx.session("clear-codes", {"repair_id": repair_id}) as record:
            record.vin = params["vin"]
            sending = False
            step = None
            detail = {"status": "unknown", "reason": None, **params["evidence"]}

            def note(**outcome) -> dict:
                return audit.record(store, record.id, "write-send", "04", {
                    "service": "04", "request": "04", "repair_id": repair_id, **outcome})

            def authorize() -> None:
                nonlocal sending, step
                service.ensure_live(ctx.cancel)
                step = store.add_repair_step(repair_id, "clear", record.id, detail)
                if step is None:
                    raise _refused("The codes could not be saved first, so nothing was cleared.",
                                   "not_saved")
                tokens.authorize(entry.token, **token)
                sending = True

            try:
                repair = _find(store, repair_id)
                _may_clear(store, repair)
                conn = ctx.obd()
                obd_generic.require_link(conn)
                token = {"kind": "clear-codes",
                         "generation": str(getattr(ctx.worker.backend, "generation", 0))}
                tokens.verify(entry.token, **token)
                # A car that names itself only over UDS cannot be asked again without giving
                # up this connection; the unchanged connection and codes stand in for it. If
                # it does answer this time, that answer counts.
                _check_car(conn, repair, obd_generic.read_vin(conn)
                           or (None if params["mode09"] else params["vin"]))
                if _codes_key(obd_generic.read_codes(conn)) \
                        != _codes_key(params["evidence"]["codes"]):
                    raise errors.ApiError(
                        "confirm_stale", "confirm", "The codes changed since the preview. "
                        "Nothing was cleared. Look at them again.", status="precondition_changed")
                result = obd_generic.clear_codes(conn, authorize=authorize)
            except Exception as exc:
                note(sent=None if sending else False, outcome="error", error=str(exc)[:200])
                if step is not None and not sending:
                    store.update_repair_step(step, {**detail, "status": "not_sent"})
                record.status = "error" if sending else "refused"
                if isinstance(exc, ConfirmError):
                    raise stale(exc) from exc
                if sending:
                    raise errors.ApiError(
                        "outcome_unknown", "adapter", "The connection failed after the request "
                        "was sent, so the codes may or may not have been cleared. Do not send it "
                        "again; check the result instead.", http_status=502) from exc
                raise
            # "Only some modules cleared" still means that something was erased.
            detail.update(status="ok" if result["cleared"] else
                          "unknown" if result["status"] == "no_response" or result["after"]
                          else "refused", reason=result["reason"])
            store.update_repair_step(step, detail)
            if result["after"]:
                store.add_generic_codes(record.id, params["vin"], result["after"])
            record.status = "ok" if result["cleared"] else detail["status"]
            return {"status": detail["status"], "reason": result["reason"], "sent": True,
                    "after": result["after"],
                    "audit": note(sent=True, outcome=detail["status"], reason=result["reason"])}

    outcome = await deps.run_job(deps.get_worker(request), "clear-codes", job, exclusive=True,
                                 timeout_s=60.0)
    return {**outcome, "repair": await _shown(request, repair_id)}


__all__ = ["router", "clear_router"]
