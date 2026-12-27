"""Database browser routes (design §3.10, §4.3 "Persistence / DB browser").

Strictly read-only: every connection is opened with ``Store(readonly=True)``
(SQLite ``mode=ro``), table names come from a fixed allowlist, filter and order
columns must be real columns of that table, and every user value is a bound
parameter — so there is no path where a crafted ``table``/``order``/``vin`` can
escape into SQL.
"""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import datetime, timezone
from typing import Iterator

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from pacifica_obd.store import Store, db_path
from pacifica_obd.web import errors
from pacifica_obd.web.downsample import downsample

router = APIRouter()

# table -> free-text columns, default order, timestamp column
TABLES: dict[str, dict] = {
    "vehicles": {"search": ["vin", "make", "model", "nickname"], "order": "last_seen",
                 "ts": "last_seen"},
    "sessions": {"search": ["command", "status"], "order": "id", "ts": "started_at"},
    "events": {"search": ["kind", "name", "detail"], "order": "id", "ts": "ts"},
    "modules": {"search": ["request_id", "response_id"], "order": "id", "ts": "ts"},
    "dtcs": {"search": ["code", "flags"], "order": "id", "ts": "ts"},
    "readings": {"search": ["did", "name", "value_ascii"], "order": "id", "ts": "ts"},
    "samples": {"search": ["did", "name", "value_text"], "order": "id", "ts": "ts"},
}
#: Query parameters that are not column filters.
_CONTROLS = {"table", "limit", "offset", "order", "dir", "q", "from", "to", "max_points"}

MAX_LIMIT = 1000
DEFAULT_LIMIT = 50
MAX_SERIES_ROWS = 200_000


def _table(name: str) -> dict:
    meta = TABLES.get(name)
    if meta is None:
        raise errors.not_found(f"unknown table {name!r}", code="unknown_table")
    return meta


def _open() -> Store:
    return Store(readonly=True)


def _unavailable() -> errors.ApiError:
    return errors.ApiError("db_unavailable", "adapter", "no local database found",
                           http_status=503, detail={"path": str(db_path())})


def _where(meta: dict, columns: list[str], params: dict) -> tuple[str, list]:
    """``(clause, values)``. A filter that is not a column is an error: dropping it
    would answer a different question with every row in the table."""
    clauses: list[str] = []
    values: list = []
    for name, value in params.items():
        if name in _CONTROLS or value in (None, ""):
            continue
        if name not in columns:
            raise errors.validation(f"unknown filter: {name!r}", code="unknown_filter")
        clauses.append(f"{name} = ?")
        values.append(value)
    for name, sign in (("from", ">="), ("to", "<=")):
        if params.get(name):
            clauses.append(f"{meta['ts']} {sign} ?")
            values.append(params[name])
    if params.get("q"):
        clauses.append("(" + " OR ".join(f"{column} LIKE ?" for column in meta["search"]) + ")")
        values.extend([f"%{params['q']}%"] * len(meta["search"]))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", values


def _direction(params: dict) -> str:
    return "ASC" if str(params.get("dir", "desc")).lower() == "asc" else "DESC"


def _order(meta: dict, columns: list[str], params: dict) -> str:
    column = params.get("order") or meta["order"]
    column = meta["ts"] if column == "ts" else column
    if column not in columns:
        column = meta["order"]
    direction = _direction(params)
    # Rows often share a time; without a second key a page could repeat or skip some.
    return f" ORDER BY {column} {direction}, rowid {direction}"


def _limit(params: dict) -> tuple[int, int]:
    try:
        limit = int(params.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    try:
        offset = int(params.get("offset") or 0)
    except (TypeError, ValueError):
        offset = 0
    return max(1, min(limit, MAX_LIMIT)), max(0, offset)


def _params(request: Request) -> dict:
    return {key: value for key, value in request.query_params.items()}


def _query_table(name: str, params: dict) -> dict:
    meta = _table(name)
    store = _open()
    try:
        if not store.available:
            return {"available": False, "table": name, "rows": [], "total": 0,
                    "db_path": str(db_path()), "columns": []}
        columns = store.columns(name)
        where, values = _where(meta, columns, params)
        limit, offset = _limit(params)
        rows = store.query(
            f"SELECT * FROM {name}{where}{_order(meta, columns, params)} LIMIT ? OFFSET ?",
            (*values, limit, offset))
        if name == "sessions":
            rows = [{**row, **_session_facts(store, row["id"])} for row in rows]
        return {"available": True, "table": name, "rows": rows,
                "total": _count(store, name, where, values), "columns": columns,
                "limit": limit, "offset": offset, "db_path": str(db_path())}
    finally:
        store.close()


def _count(store: Store, table: str, where: str = "", values=()) -> int:
    rows = store.query(f"SELECT COUNT(*) AS n FROM {table}{where}", values)
    return rows[0]["n"] if rows else 0


def _session_facts(store: Store, session_id: int) -> dict:
    session = store.session(session_id) or {}
    keys = ("read_codes", "read_module_codes", "sample_count")
    return {key: session.get(key) for key in keys}


def _schema() -> dict:
    store = _open()
    try:
        if not store.available:
            return {"available": False, "db_path": str(db_path()), "tables": []}
        tables = []
        for name, meta in TABLES.items():
            columns = store.columns(name)
            tables.append({"name": name, "columns": columns, "filterable": columns,
                           "order": meta["order"], "rows": _count(store, name)})
        return {"available": True, "db_path": str(db_path()), "tables": tables}
    finally:
        store.close()


@router.get("/db/schema", summary="Tables, columns and row counts")
async def schema(request: Request):
    return await asyncio.to_thread(_schema)


def _csv_lines(table: str, params: dict) -> Iterator[str]:
    """Every matching row, read in pages so a long recording does not fill memory."""
    store = _open()
    try:
        columns = store.columns(table)
        where, values = _where(TABLES[table], columns, params)
        direction = _direction(params)
        after = " AND " if where else " WHERE "
        after += "rowid %s ?" % (">" if direction == "ASC" else "<")
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(columns)
        last: int | None = None
        while True:
            rows = store.query(
                f"SELECT rowid AS _row, * FROM {table}{where}{after if last is not None else ''}"
                f" ORDER BY rowid {direction} LIMIT ?",
                (*values, *([last] if last is not None else []), MAX_LIMIT))
            writer.writerows(["" if row[c] is None else row[c] for c in columns] for row in rows)
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
            if len(rows) < MAX_LIMIT:
                return
            last = rows[-1]["_row"]
    finally:
        store.close()


@router.get("/db/csv", summary="CSV export of every matching row")
async def csv_export(request: Request, table: str = Query(...)):
    params = _params(request)
    # The checks run first: once the download has started it cannot become an error.
    checked = await asyncio.to_thread(_query_table, table, {**params, "limit": 1})
    if not checked["available"]:
        raise _unavailable()
    return StreamingResponse(_csv_lines(table, params), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="pacifica-{table}.csv"',
    })


def _series(params: dict) -> dict:
    store = _open()
    try:
        if not store.available:
            return {"available": False, "series": [], "db_path": str(db_path())}
        where, values = _where(TABLES["samples"], store.columns("samples"), params)
        rows = store.query(
            f"SELECT module, did, name, unit, ts, value_num, value_text, status "
            f"FROM samples{where} ORDER BY ts, id LIMIT ?", (*values, MAX_SERIES_ROWS))
        try:
            max_points = max(10, min(5000, int(params.get("max_points") or 2000)))
        except (TypeError, ValueError):
            max_points = 2000
        groups: dict[tuple, dict] = {}
        for row in rows:
            key = (row.get("module"), row.get("did"), row.get("name"))
            group = groups.setdefault(key, {
                "id": "%s:%s" % (row.get("module") or "?", row.get("did") or "?"),
                "module": row.get("module"), "did": row.get("did"), "name": row.get("name"),
                "unit": row.get("unit"), "points": [], "raw_count": 0, "statuses": {},
            })
            if row.get("value_num") is None and row.get("value_text") in (None, ""):
                continue
            timestamp = _epoch_ms(row.get("ts"))
            value = row.get("value_num")
            if value is None:
                try:
                    value = float(row.get("value_text"))
                except (TypeError, ValueError):
                    continue
            group["points"].append((timestamp, float(value)))
            group["raw_count"] += 1
            status = row.get("status") or "ok"
            group["statuses"][status] = group["statuses"].get(status, 0) + 1
        series = []
        for group in groups.values():
            sampled, method = downsample(group["points"], max_points)
            series.append({
                "id": group["id"], "module": group["module"], "did": group["did"],
                "name": group["name"], "unit": group["unit"],
                "points": [[t, v] for t, v in sampled],
                "raw_count": group["raw_count"], "downsampled": method,
                "statuses": group["statuses"],
            })
        series.sort(key=lambda item: (item["module"] or "", item["did"] or ""))
        return {"available": True, "series": series, "max_points": max_points,
                "db_path": str(db_path()), "rows": len(rows),
                "truncated": len(rows) == MAX_SERIES_ROWS}
    finally:
        store.close()


def _epoch_ms(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        text = ts.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp() * 1000.0
    except (ValueError, TypeError):
        return 0.0


def _session_detail(session_id: int, sample_limit: int = 200) -> dict:
    store = _open()
    try:
        if not store.available:
            raise _unavailable()
        session = store.session(session_id)
        if session is None:
            raise errors.not_found(f"no session {session_id}", code="session_not_found")
        children = {name: store.session_rows(session_id, name)[:500]
                    for name in ("modules", "dtcs", "dtc_reads", "readings")}
        for name, limit in (("events", 500), ("samples", sample_limit)):
            children[name] = store.query(
                f"SELECT * FROM {name} WHERE session_id = ? ORDER BY id LIMIT ?",
                (session_id, limit))
        return {"session": session, "children": children}
    finally:
        store.close()


def _vehicle_summary(vin: str) -> dict:
    store = _open()
    try:
        if not store.available:
            raise _unavailable()
        summary = {"vin": vin, "vehicle": store.vehicle(vin), "counts": {}}
        for name in ("dtcs", "modules", "readings", "samples"):
            summary[name] = store.query(
                f"SELECT * FROM {name} WHERE vin = ? ORDER BY ts DESC, id DESC LIMIT 100", (vin,))
            summary["counts"][name] = _count(store, name, " WHERE vin = ?", (vin,))
        return summary
    finally:
        store.close()


@router.get("/db/sessions/{session_id}", summary="One session with its children")
async def session_detail(request: Request, session_id: int):
    data = await asyncio.to_thread(_session_detail, session_id)
    data["rows"] = data.get("children", {})
    return data


@router.get(
    "/db/vehicles/{vin}/summary", summary="Everything stored for a VIN (parity with `show`)"
)
async def vehicle_summary(request: Request, vin: str):
    return await asyncio.to_thread(_vehicle_summary, vin)


@router.get("/db/samples/series", summary="Chart-ready, downsampled sample series")
async def samples_series(request: Request):
    return await asyncio.to_thread(_series, _params(request))


@router.get("/db/{table}", summary="A filtered, paginated table view")
async def table_view(request: Request, table: str):
    return await asyncio.to_thread(_query_table, table, _params(request))
