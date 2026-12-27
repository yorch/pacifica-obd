"""UDS routes: discovery, all-module DTCs, DID reads, module info, capture.

All reads. The offline dataset endpoints (module map, DID/adaptation lists) never
touch hardware and run without the worker.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Query, Request

from pacifica_obd import capture as capture_mod
from pacifica_obd import pacifica_data
from pacifica_obd.adapter import configure_bus
from pacifica_obd.database import EcuDatabase
from pacifica_obd.profiles import addresses as profile_addresses
from pacifica_obd.profiles import year_from_vin
from pacifica_obd.uds import DEFAULT_PROBES
from pacifica_obd.uds import read_did as read_identifier
from pacifica_obd.web import deps, errors, service
from pacifica_obd.web.schemas import (
    CaptureRequest,
    DiscoveryRequest,
    DtcAllRequest,
    ModuleInfoRequest,
    ReadDidRequest,
)

router = APIRouter()


def _id3(value) -> str:
    if value is None:
        return ""
    return str(value).replace("0x", "").replace("0X", "").upper().rjust(3, "0")


def _named_progress(ctx, bus: str):
    """Progress of a read of whole networks, with the network it is on.

    A search event does not name its network, so without this the second one would look
    like the first starting over. Each network goes through the probes in order.
    """
    buses, at, last = capture_mod.bus_list(bus), 0, 0

    def forward(event: dict) -> None:
        nonlocal at, last
        if event.get("bus") in buses:  # a module was read: only a new search can follow
            at, last = buses.index(event["bus"]), len(DEFAULT_PROBES)
        elif event.get("service") in DEFAULT_PROBES:
            step = DEFAULT_PROBES.index(event["service"])
            if step < last:
                at = min(at + 1, len(buses) - 1)
            last = step
        ctx.progress(**{**event, "bus": buses[at]})

    return forward


@router.post("/uds/modules", summary="Discover UDS modules on a CAN bus")
async def modules(request: Request, body: DiscoveryRequest):
    worker = deps.get_worker(request)
    start = deps.parse_can_id(body.start)
    end = deps.parse_can_id(body.end)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)

    def job(ctx):
        with ctx.session("modules", body.model_dump()) as record:
            result = service.discover_modules(
                ctx.uds(), bus=body.bus, start=start, end=end, timeout_ms=timeout_ms,
                identify=body.identify, cancel=ctx.cancel,
                progress=lambda event: ctx.progress(**event),
            )
            record.vin = next((m["vin"] for m in result["modules"] if m.get("vin")), None)
            if ctx.store is not None:
                for entry in result["modules"]:
                    ctx.store.add_module(record.id, record.vin, entry["bus"], entry)
            return result

    return await deps.run_job(worker, "uds-modules", job, timeout_s=600.0)


def _car_vin(ctx, modules: list[tuple[str, str]], timeout_ms: int, *, agree: int = 1
             ) -> str | None:
    """The VIN these ``(bus, module)`` pairs report (``22 F190``), or None.

    ``agree`` is how many must say the same: a used part can carry the VIN of the car it
    came from. Whatever goes wrong here only means that no VIN is known.
    """
    votes: dict[str, int] = {}
    try:
        elm, wait = ctx.uds(), service.read_wait(timeout_ms)
        for bus, module in modules:
            if ctx.cancelled():
                break
            configure_bus(elm, bus, timeout_ms)
            expected = capture_mod.open_module(elm, module, wait=wait)
            vin = capture_mod.vin_of(
                [read_identifier(elm, 0xF190, wait, expect_header=expected)])
            if vin:
                votes[vin] = votes.get(vin, 0) + 1
                if votes[vin] >= agree:
                    return vin
    except Exception:  # noqa: BLE001 - must not cost the user the scan itself
        pass
    return None


@router.post("/uds/dtc-all", summary="Read DTCs from every responding module")
async def dtc_all(request: Request, body: DtcAllRequest):
    worker = deps.get_worker(request)
    start = deps.parse_can_id(body.start)
    end = deps.parse_can_id(body.end)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    module = None if body.module is None else deps.parse_can_id(body.module)

    def job(ctx):
        with ctx.session("dtc-all", body.model_dump()) as record:
            elm = ctx.uds()
            # First, so that a scan that is stopped is filed under its car as well.
            record.vin = _car_vin(ctx, [("can-c", "7E0")], timeout_ms)
            result = service.read_module_dtcs(
                elm, bus=body.bus, start=start, end=end, module=module,
                timeout_ms=timeout_ms, cancel=ctx.cancel, progress=_named_progress(ctx, body.bus),
            )
            if not record.vin and not result["cancelled"]:
                record.status = "ok"  # a Stop from here on only skips the VIN
                answered = [(row["bus"], row["request_id"]) for row in result["modules"]
                            if row["status"] in ("ok", "negative")]
                record.vin = _car_vin(ctx, answered[:4], timeout_ms, agree=2)
            result["vin"] = record.vin
            if ctx.store is not None:
                if record.vin:
                    ctx.store.upsert_vehicle(record.vin, year=year_from_vin(record.vin))
                for row in result["modules"]:
                    ctx.store.add_dtcs(record.id, record.vin, row["bus"], row["request_id"],
                                       row["dtcs"], row["raw"], read_status=row["status"])
            return result

    return await deps.run_job(worker, "uds-dtc-all", job, timeout_s=900.0)


@router.post("/uds/read-did", summary="Read Data Identifiers (UDS 0x22) from a module")
async def read_did(request: Request, body: ReadDidRequest):
    worker = deps.get_worker(request)
    module = deps.parse_can_id(body.module)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    dids = [deps.parse_did(did) for did in body.dids]
    if not dids:
        raise errors.validation("at least one DID is required")

    def job(ctx):
        with ctx.session("read-did", body.model_dump()) as record:
            result = service.read_dids(ctx.uds(), bus=body.bus, module=module, dids=dids,
                                       timeout_ms=timeout_ms, cancel=ctx.cancel)
            record.vin = result["vin"]
            if ctx.store is not None:
                for row in result["dids"]:
                    ctx.store.add_reading(
                        record.id, record.vin, row["bus"], row["module"], row["did"],
                        row.get("name"), row.get("hex"), row.get("ascii"), row["status"],
                        row.get("raw"), category="did")
            return result

    return await deps.run_job(worker, "uds-read-did", job, timeout_s=180.0)


@router.post("/uds/module-info", summary="Read the identification block F186..F191")
async def module_info(request: Request, body: ModuleInfoRequest):
    worker = deps.get_worker(request)
    start = deps.parse_can_id(body.start)
    end = deps.parse_can_id(body.end)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)

    module = None if body.module is None else deps.parse_can_id(body.module)

    def job(ctx):
        with ctx.session("module-info", body.model_dump()) as record:
            result = service.module_info(
                ctx.uds(), bus=body.bus, module=module, start=start, end=end,
                timeout_ms=timeout_ms, cancel=ctx.cancel, progress=_named_progress(ctx, body.bus),
            )
            record.vin = result["vin"]
            if ctx.store is not None:
                for row in result["modules"]:
                    ctx.store.add_reading(
                        record.id, record.vin, row["bus"], row["module"], row["did"],
                        row.get("name"), row.get("hex"), row.get("ascii"), row["status"],
                        row.get("raw"), category="module-info")
            return result

    return await deps.run_job(worker, "uds-module-info", job, timeout_s=600.0)


@router.post("/uds/capture", summary="Full snapshot: modules + DTCs + ID block, stored")
async def capture(request: Request, body: CaptureRequest):
    worker = deps.get_worker(request)
    start = deps.parse_can_id(body.start)
    end = deps.parse_can_id(body.end)
    timeout_ms = deps.parse_timeout_ms(body.timeout_ms)
    vin = deps.parse_vin(body.vin)

    def job(ctx):
        with ctx.session("capture", body.model_dump()) as record:
            result = capture_mod.capture_snapshot(
                ctx.uds(), bus=body.bus, start=start, end=end, timeout_ms=timeout_ms, vin=vin,
                assumed_vin=body.assumed_vin, allow_vin_mismatch=body.allow_vin_mismatch,
                store=ctx.store, session_id=record.id, cancel=ctx.cancel,
                progress=lambda event: ctx.progress(**event),
            )
            record.vin = result["vin"]
            if result["aborted"] and not result["cancelled"]:
                record.status = "error"  # partial: the adapter failed or the VIN differs
            return result

    return await deps.run_job(worker, "uds-capture", job, timeout_s=900.0)


@router.get("/uds/module-map", summary="Known module addresses (offline, no adapter)")
async def module_map(request: Request):
    def build() -> dict:
        data: dict = {"bundled": {}, "external": None}
        for row in pacifica_data.modules():
            bus = row.get("bus") or "?"
            data["bundled"].setdefault(bus, []).append({
                "module": row.get("name"), "ecu": row.get("ecu"),
                "powertrain": row.get("powertrain"),
                "request": _id3(row.get("request")), "response": _id3(row.get("response")),
            })
        for rows in data["bundled"].values():
            rows.sort(key=lambda item: (item["request"], str(item["module"])))
        # Only the path the operator configured: a client naming a file could make the
        # server open any database on this machine.
        db = EcuDatabase()
        try:
            if db.available:
                data["external"] = {
                    "path": str(db.path),
                    "modules": [
                        {"ecu": row["ecu"], "name": row["name"], "bus": row["bus"],
                         "request": _id3(
                             None if row["request"] is None else "%03X" % row["request"]),
                         "response": _id3(
                             None if row["response"] is None else "%03X" % row["response"])}
                        for row in db.pn_modules()
                    ],
                }
        finally:
            db.close()
        return data

    return await asyncio.to_thread(build)


@router.get("/uds/modules/known", summary="Profile module addresses (offline)")
async def known_modules(request: Request, bus: str = Query(default="can-c")):
    if bus not in ("can-c", "can-ihs"):
        raise errors.validation(f"unknown bus: {bus!r}")
    return {
        "bus": bus,
        "modules": [
            {"module": name, "request_id": "%03X" % request_id, "response_id": "%03X" % response}
            for name, request_id, response in profile_addresses(bus)
        ],
    }


@router.get("/uds/dids", summary="Dataset DIDs for an ECU (offline)")
async def dids(request: Request, ecu: str = Query(...)):
    rows = pacifica_data.dids(ecu)
    return {"ecu": ecu, "dids": rows}


@router.get("/uds/ecus", summary="Dataset ECUs and their DID counts (offline)")
async def ecus(request: Request):
    raw = pacifica_data.dataset()
    name_by_ecu = {row.get("ecu"): row for row in pacifica_data.modules()}
    out = []
    for ecu, rows in (raw.get("dids") or {}).items():
        module = name_by_ecu.get(ecu) or {}
        out.append({
            "ecu": ecu,
            "name": module.get("name"),
            "bus": module.get("bus"),
            "request": _id3(module.get("request")) or None,
            "response": _id3(module.get("response")) or None,
            "powertrain": module.get("powertrain"),
            "dids": len(rows),
        })
    out.sort(key=lambda item: (item["bus"] or "", item["request"] or "", item["ecu"]))
    return {"ecus": out}


@router.get("/uds/adaptations", summary="Dataset adaptations for an ECU (offline)")
async def adaptations(request: Request, ecu: str = Query(...)):
    return {"ecu": ecu, "adaptations": pacifica_data.adaptations(ecu)}


@router.get("/dataset/info", summary="Bundled dataset summary (offline)")
async def dataset_info(request: Request):
    raw = pacifica_data.dataset()
    modules = raw.get("modules") or []
    return {
        "path": str(Path(__file__).resolve().parents[2] / "data" / "pacifica.json"),
        "modules": len(modules),
        "buses": sorted({row.get("bus") for row in modules if row.get("bus")}),
        "powertrains": sorted({row.get("powertrain") for row in modules if row.get("powertrain")}),
        "ecus_with_dids": len(raw.get("dids") or {}),
        "dids": sum(len(rows) for rows in (raw.get("dids") or {}).values()),
        "adaptations": sum(len(rows) for rows in (raw.get("adaptations") or {}).values()),
        "dtc_texts": len(raw.get("dtc_text") or {}),
        "seed_key": "seed_key" in raw,
    }
