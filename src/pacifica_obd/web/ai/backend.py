"""Tool backends for the AI layer (design §5.7).

Two synchronous backends implement :class:`pacifica_obd.web.ai.tools.ToolBackend`:

* :class:`CacheToolBackend` reads the local database and the bundled dataset. It
  **never** touches the adapter, so it is safe to run on any thread.
* :class:`LiveToolBackend` runs *inside a bus-worker job* and is the only place a
  tool may read the vehicle, and only when the operator's settings allow it.

:class:`WebToolBackend` is the async facade the chat loop sees: it routes
``source: "cache"`` calls to a thread (cache) and ``source: "live"`` calls through
``BusWorker`` so two bus conversations can never interleave. No handler and no
tool ever holds the adapter directly.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import contextmanager
from typing import Any

from pacifica_obd import capture, obd_generic, pacifica_data
from pacifica_obd.profiles import detect_powertrain, looks_like_vin, year_from_vin
from pacifica_obd.store import Store
from pacifica_obd.uds import count_dtcs
from pacifica_obd.web import service
from pacifica_obd.web.ai import evidence
from pacifica_obd.web.ai import tools as tool_registry
from pacifica_obd.web.ai.redact import known_vins, pseudonym, redact_vin, register_vins

__all__ = ["CacheToolBackend", "LiveToolBackend", "WebToolBackend", "open_store",
           "register_stored_vins"]

#: Bytes as they were on the wire. The decoded values say the same without a VIN
#: hidden in frames, so they are left out while the VIN is being redacted.
_WIRE_FIELDS = frozenset({"raw", "lines", "frames"})
_HIDDEN_VIN = re.compile(r"<VIN:redacted VIN-[0-9a-f]{10}>")
#: A chart needs thousands of points; a model does not.
_SERIES_POINTS = 120


@contextmanager
def open_store():
    """The database, read-only; an unavailable one answers every query with nothing."""
    store = Store(readonly=True)
    try:
        yield store
    finally:
        store.close()


def register_stored_vins(store) -> None:
    """Tell the redactor which VINs are this user's own. Cheap enough per request."""
    register_vins(row["vin"] for row in store.query(
        "SELECT vin FROM vehicles UNION SELECT vin FROM sessions"
        " UNION SELECT vin_read FROM modules"
        " UNION SELECT value_ascii FROM readings WHERE did = 'F190'"))


class _BaseBackend:
    def __init__(self, config=None):
        self.config = config

    @property
    def redacting(self) -> bool:
        return self.config is None or bool(getattr(self.config, "redact_vin", True))

    def _show_vin(self, vin):
        return redact_vin(vin, vin, enabled=self.redacting) if vin else None

    def _hide_vin(self, value):
        """A VIN field is hidden whatever is in it; the redactor only knows VIN shapes."""
        if not isinstance(value, str) or _HIDDEN_VIN.fullmatch(value):
            return self._presentable(value)
        return self._show_vin(value) if value.strip() else value

    # -- dispatch (router by tool name) -----------------------------------
    def call(self, name: str, args: dict) -> Any:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            raise ValueError(f"no handler for tool {name}")
        return self._presentable(handler(args or {}))

    def _presentable(self, value):
        """Drop what a model has no use for: file paths and wire-level bytes."""
        if isinstance(value, dict):
            hidden = {"db_path"} | (_WIRE_FIELDS if self.redacting else set())
            # An event's detail is a free-form log of what went over the wire.
            if self.redacting and {"kind", "detail", "session_id"} <= set(value):
                hidden = hidden | {"detail"}
            return {key: self._hide_vin(item) if key in ("vin", "vin_read")
                    else self._presentable(item)
                    for key, item in value.items() if key not in hidden}
        if isinstance(value, (list, tuple)):
            return [self._presentable(item) for item in value]
        return value


class CacheToolBackend(_BaseBackend):
    """Store/dataset reads only; never opens the adapter."""

    def __init__(self, config=None, *, worker=None, sources=None):
        super().__init__(config)
        self.worker = worker
        #: The sessions of this turn (``evidence.Sources``), injected out-of-band so the
        #: tool loop cannot widen its scope (the tool schemas do not expose `session_id`).
        self.sources = sources

    # -- helpers -----------------------------------------------------------
    def _scope(self, store) -> int | None:
        return self._sources(store).main_id

    def _sources(self, store) -> evidence.Sources:
        return self.sources or evidence.select(store)

    def _rows(self, columns: str, table: str, *, limit: int, where: str = "", **filters):
        """``(rows, session id)`` of the scoped session, newest first."""
        with open_store() as store:
            scope = self._scope(store)
            clauses = ["session_id IS ?"] + ([where] if where else [])
            values: list = [scope]
            for column, value in filters.items():
                if isinstance(value, list) and value:
                    clauses.append(f"{column} IN ({', '.join('?' * len(value))})")
                    values += [str(item).upper() for item in value]
                elif value:
                    clauses.append(f"{column} = ? COLLATE NOCASE")
                    values.append(str(value))
            return store.query(f"SELECT {columns} FROM {table} WHERE {' AND '.join(clauses)}"
                               " ORDER BY id DESC LIMIT ?", (*values, limit)), scope

    def _real_vin(self, value):
        """The stored VIN behind what the model calls it.

        The model only ever saw ``<VIN:redacted VIN-…>``, so that is what it asks for.
        """
        match = re.search(r"VIN-[0-9a-f]{10}", str(value or ""))
        if not match:
            return value or None
        with open_store() as store:
            register_stored_vins(store)
        found = next((vin for vin in known_vins() if pseudonym(vin) == match.group()), None)
        if found is None:
            raise ValueError("no stored vehicle has that identifier")
        return found

    def _not_stored(self, name: str) -> dict:
        return {"available": False, "reason": f"{name} is not stored; it needs a vehicle bus read",
                "hint": "enable 'allow the assistant to read from the bus' and use source=live"}

    def _codes(self) -> tuple[dict | None, evidence.Sources]:
        with open_store() as store:
            sources = self._sources(store)
            return evidence.combined_dump(store, sources), sources

    # -- tools -------------------------------------------------------------
    def _tool_get_adapter_status(self, args):
        if self.worker is None:
            return {"attached": False}
        backend = self.worker.backend
        info = {}
        getter = getattr(backend, "cached_info", None)
        if getter is not None:
            try:
                info = getter()
            except Exception:  # noqa: BLE001
                info = {}
        return {"attached": bool(getattr(backend, "attached", False)), "bus": self.worker.bus,
                "port": info.get("port"), "status": info.get("status"),
                "protocol": info.get("protocol"), "voltage": info.get("voltage")}

    def _tool_read_vin(self, args):
        with open_store() as store:
            vehicle = store.latest_vehicle() or {}
        return {"vin": self._show_vin(vehicle.get("vin")), "source": "stored",
                "redacted": self.redacting}

    def _tool_read_generic_dtcs(self, args):
        dump, sources = self._codes()
        if dump is None:
            return {"session_id": None, "total": None, "note": "nothing has been read yet"}
        read = sources.engine or sources.main
        return {"source": "stored", "session_id": read["id"], "read_at": read["started_at"],
                **dump["generic"]["dtcs"]}

    def _tool_read_readiness(self, args):
        return self._not_stored("readiness")

    def _tool_read_freeze_frame(self, args):
        return self._not_stored("the freeze frame")

    def _tool_read_live_pids(self, args):
        return self._not_stored("a live value")

    def _tool_discover_modules(self, args):
        rows, scope = self._rows("DISTINCT request_id, response_id, bus, kind", "modules",
                                 limit=200, bus=_one_bus(args))
        return {"source": "stored", "count": len(rows), "session_id": scope,
                "note": "stored discovery; a live scan needs source=live", "modules": rows}

    def _tool_read_module_dtcs(self, args):
        dump, sources = self._codes()
        if dump is None:
            return {"session_id": None, "codes_total": None, "note": "nothing has been read yet"}
        module, bus = str(args.get("module") or "").upper(), _one_bus(args)
        if module or bus:
            dump = {**dump, "generic": {}, "modules": [
                row for row in dump["modules"]
                if (not module or row["request_id"].upper() == module)
                and (not bus or row["bus"] == bus)]}
            read = [row for row in dump["modules"] if row["dtc_status"] == "ok"]
            dump["totals"] = {"dtcs": sum(count_dtcs(row["dtcs"]) for row in read)
                              if read else None}
        report = evidence.code_report(dump)
        if module and not dump["modules"]:
            report["note"] = f"module {module} was not read in this session"
        return {"source": "stored", "session_id": sources.main_id,
                "read_at": dump["generated_at"],
                "engine_codes_read_at": sources.engine and sources.engine["started_at"], **report}

    def _tool_read_did(self, args):
        rows, scope = self._rows(
            "module, bus, did, name, value_hex, value_ascii, status, ts", "readings",
            limit=100, where="category = 'did'", module=args.get("module"),
            bus=_one_bus(args), did=list(args.get("dids") or []))
        return {"source": "stored", "session_id": scope, "readings": rows}

    def _tool_get_module_identification(self, args):
        rows, scope = self._rows(
            "module, bus, did, name, value_ascii, value_hex, status", "readings", limit=400,
            where="category = 'module-info'", module=args.get("module"), bus=_one_bus(args))
        return {"source": "stored", "session_id": scope, "identification": rows}

    def _tool_get_module_map(self, args):
        data: dict = {"bundled": {}}
        for row in pacifica_data.modules():
            data["bundled"].setdefault(row.get("bus") or "?", []).append({
                "ecu": row.get("ecu"), "name": row.get("name"),
                "request": row.get("request"), "response": row.get("response"),
            })
        return data

    def _tool_get_vehicle_context(self, args):
        with open_store() as store:
            sources = self._sources(store)
            scope = sources.main_id
            # Both are of one car, but a module scan does not always record which.
            vin = next((session["vin"] for session in (sources.modules, sources.engine)
                        if session and session["vin"]), None)
            rows = [store.vehicle(vin)] if vin and store.vehicle(vin) else []
            modules = [row["request_id"] for row in store.session_rows(scope, "modules")] \
                if scope is not None else []
            if not vin:
                rows = store.vehicles()[:5]
        vehicles = [{
            "vin": self._show_vin(row.get("vin")),
            "make": row.get("make"), "model": row.get("model"), "year": row.get("year"),
            "powertrain": row.get("powertrain"), "last_seen": row.get("last_seen"),
        } for row in rows]
        return {
            "source": "stored sessions",
            "scope_session": scope,
            "vehicles": vehicles,
            "primary_vin": self._show_vin(vin) or (vehicles[0]["vin"] if vehicles else None),
            "note": ("identity and codes were read from the same car"
                     if vin else "this session has no VIN: it may be any of these vehicles"),
            "powertrain_detected": detect_powertrain([m for m in modules if m]),
            "detection_basis": "HCP (7E2) / BPCM (7E7) answering means PHEV",
            "year_from_vin": year_from_vin(vin) if looks_like_vin(vin) else None,
        }

    def _tool_list_dataset_modules(self, args):
        return pacifica_data.modules()[:200]

    def _tool_get_dataset_dids(self, args):
        return pacifica_data.dids(args.get("ecu") or "")[:200]

    def _tool_explain_dtc_code(self, args):
        code = str(args.get("code") or "").upper()
        return {"code": code, "description": pacifica_data.dtc_text(code)}

    def _tool_list_sessions(self, args):
        limit = max(1, min(int(args.get("limit") or 20), 200))
        vin = self._real_vin(args.get("vin"))
        with open_store() as store:
            rows = store.sessions(200 if vin else limit)
        return {"sessions": [row for row in rows if not vin or row["vin"] == vin][:limit]}

    def _tool_get_session(self, args):
        from pacifica_obd.web.routes import db as db_routes

        return db_routes._session_detail(int(args["session_id"]))

    def _tool_search_db(self, args):
        from pacifica_obd.web.routes import db as db_routes

        params = {str(key): value for key, value in (args.get("filters") or {}).items()}
        for column in ("vin", "vin_read"):
            if params.get(column):
                params[column] = self._real_vin(params[column])
        params.update({key: args[key] for key in ("limit", "offset")
                       if args.get(key) is not None})
        return db_routes._query_table(str(args["table"]), params)

    def _tool_get_samples(self, args):
        limit = max(1, min(int(args.get("limit") or 200), 5000))
        clauses, values = ["1 = 1"], []
        filters = {"vin": self._real_vin(args.get("vin")), "module": args.get("module"),
                   "did": args.get("did")}
        for clause, value in [*((f"{name} = ?", item) for name, item in filters.items()),
                              ("ts >= ?", args.get("from")), ("ts <= ?", args.get("to"))]:
            if value:
                clauses.append(clause)
                values.append(value)
        with open_store() as store:
            return {"samples": store.query(
                "SELECT ts, module, did, name, value_num, value_text, unit, status"
                f" FROM samples WHERE {' AND '.join(clauses)} ORDER BY ts DESC LIMIT ?",
                (*values, limit))}

    def _tool_get_sample_series(self, args):
        from pacifica_obd.web.routes import db as db_routes

        params = {**args, "vin": self._real_vin(args.get("vin")), "max_points": _SERIES_POINTS}
        return db_routes._series(params)

    def _tool_compare_sessions(self, args):
        with open_store() as store:
            return evidence.compare(store, args["a"], args["b"])

    def _tool_build_report(self, args):
        return {"written": False, "report": None,
                "reason": "report building is disabled for the assistant in this build"}


def _one_bus(args: dict) -> str | None:
    bus = args.get("bus")
    return bus if bus and bus != "both" else None


class LiveToolBackend(_BaseBackend):
    """Bus reads, constructed inside a worker job with the adapter in hand."""

    def __init__(self, ctx, config=None):
        super().__init__(config)
        self.ctx = ctx

    def _bus(self, args: dict) -> dict:
        """The arguments every module-level read takes."""
        return {"bus": args.get("bus") or "can-c", "timeout_ms": 100, "cancel": self.ctx.cancel}

    def _range(self, args: dict) -> dict:
        return {"start": service.parse_can_id(args.get("start") or "%03X" % capture.SCAN_START),
                "end": service.parse_can_id(args.get("end") or "%03X" % capture.SCAN_END)}

    def _tool_read_vin(self, args):
        vin = obd_generic.read_vin(self.ctx.obd()) or capture.read_uds_vin(
            self.ctx.uds(), cancel=self.ctx.cancel)
        register_vins([vin])
        return {"vin": self._show_vin(vin)}

    def _tool_read_generic_dtcs(self, args):
        return obd_generic.read_codes(self.ctx.obd())

    def _tool_read_readiness(self, args):
        return obd_generic.read_readiness(self.ctx.obd())

    def _tool_read_freeze_frame(self, args):
        return obd_generic.read_freeze(self.ctx.obd())

    def _tool_read_live_pids(self, args):
        return {"pids": service.obd_live(self.ctx.obd(), args["pids"])}

    def _tool_discover_modules(self, args):
        return service.discover_modules(self.ctx.uds(), identify=bool(args.get("identify")),
                                        **self._range(args), **self._bus(args))

    def _tool_read_module_dtcs(self, args):
        return service.read_module_dtcs(self.ctx.uds(), module=args.get("module"),
                                        **self._range(args), **self._bus(args))

    def _tool_read_did(self, args):
        return service.read_dids(self.ctx.uds(), module=args["module"],
                                 dids=[service.parse_did(did) for did in args["dids"]],
                                 **self._bus(args))

    def _tool_get_module_identification(self, args):
        return service.module_info(self.ctx.uds(), module=args.get("module"), **self._bus(args))


class WebToolBackend:
    """Async facade: cache reads on a thread, live reads on the bus worker."""

    def __init__(self, worker, config, *, runner, sources=None):
        self.worker = worker
        self.config = config
        self._runner = runner  # async (name, fn) -> result
        self.sources = sources

    async def dispatch(self, name: str, args: dict) -> dict:
        spec = tool_registry.TOOLS.get(name)
        if spec is None:
            return {"error": f"unknown tool: {name}", "source": "registry"}

        def cache_call():
            return tool_registry.dispatch(
                name, args, CacheToolBackend(self.config, worker=self.worker,
                                             sources=self.sources))

        try:
            if spec.source != "vehicle-bus" or args.get("source") != "live":
                return await asyncio.to_thread(cache_call)

            if not self.config.allow_live_bus:
                return {"error": "live bus reads are not enabled in settings",
                        "source": "registry", "untrusted": True}

            def live_call(ctx):
                return tool_registry.dispatch(name, args, LiveToolBackend(ctx, self.config))

            return await self._runner(f"ai-{name}", live_call)
        except Exception as exc:  # noqa: BLE001 - a failed tool must not kill the turn
            # The engine scrubs this like every other tool result.
            return {"error": str(exc)[:300], "source": "registry", "untrusted": True}
