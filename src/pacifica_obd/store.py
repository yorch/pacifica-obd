"""Local persistence for pacifica-obd.

Two complementary stores, both local to the user:

* a SQLite database (``pacifica.db``) holding structured data — vehicles,
  sessions, discovered modules, DTCs, and read data identifiers; and
* an append-only JSONL log (``events.jsonl``) recording every interaction.

Location (first match wins):

* ``$PACIFICA_OBD_DB`` / ``$PACIFICA_OBD_LOG`` for the individual file paths,
* ``$PACIFICA_OBD_HOME`` for the directory,
* ``$XDG_DATA_HOME/pacifica-obd`` (Linux convention),
* ``~/.local/share/pacifica-obd``.

Logging can be disabled with ``--no-log`` or ``PACIFICA_OBD_NO_LOG=1``.  All
failures degrade to a no-op (``available`` becomes ``False``) so persistence can
never crash a diagnostic command.  The files are readable by their owner only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from pacifica_obd import private_files
from pacifica_obd.profiles import looks_like_vin
from pacifica_obd.uds import dtc_read_status, dtc_state

#: What sqlite3/json raise for values they cannot hold: undecodable text, integers
#: over 64 bits, unsupported types. Logging must drop those, not fail the command.
_BAD_VALUE = (sqlite3.Error, OverflowError, ValueError, TypeError)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS vehicles (
    vin        TEXT PRIMARY KEY,
    make       TEXT,
    model      TEXT,
    year       INTEGER,
    profile_id TEXT,
    powertrain TEXT,
    nickname   TEXT,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    notes      TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    command    TEXT NOT NULL,
    args       TEXT,
    port       TEXT,
    vin        TEXT,
    status     TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id),
    ts         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    name       TEXT,
    detail     TEXT
);
CREATE TABLE IF NOT EXISTS modules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER, ts TEXT, vin TEXT,
    bus         TEXT, request_id TEXT, response_id TEXT, kind TEXT,
    vin_read    TEXT, part_number TEXT
);
CREATE TABLE IF NOT EXISTS dtcs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   INTEGER, ts TEXT, vin TEXT,
    bus          TEXT, module TEXT, code TEXT, failure_type TEXT,
    status       TEXT, flags TEXT, raw TEXT, state TEXT
);
-- One row per attempt to read codes, so "none" and "could not be read" differ later.
-- kind: uds | stored | pending | permanent; status: ok | negative | no_response | ...
CREATE TABLE IF NOT EXISTS dtc_reads (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER, ts TEXT, vin TEXT,
    bus        TEXT, module TEXT, kind TEXT, status TEXT
);
CREATE INDEX IF NOT EXISTS idx_dtc_reads_sess ON dtc_reads(session_id);
CREATE INDEX IF NOT EXISTS idx_dtcs_sess      ON dtcs(session_id);
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER, ts TEXT, vin TEXT,
    bus         TEXT, module TEXT, did TEXT, name TEXT,
    value_hex   TEXT, value_ascii TEXT, status TEXT, raw TEXT, category TEXT
);
CREATE TABLE IF NOT EXISTS samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER, ts TEXT, vin TEXT,
    bus        TEXT, module TEXT, did TEXT, name TEXT,
    value_num  REAL, value_text TEXT, unit TEXT, status TEXT, raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_dtcs_vin      ON dtcs(vin);
CREATE INDEX IF NOT EXISTS idx_readings_vin  ON readings(vin);
CREATE INDEX IF NOT EXISTS idx_modules_vin   ON modules(vin);
CREATE INDEX IF NOT EXISTS idx_samples_vin   ON samples(vin);
CREATE INDEX IF NOT EXISTS idx_samples_sess  ON samples(session_id, ts);
-- A repair and its scans. A step is a stored session with a part in the repair (kind:
-- before | after | clear); detail is JSON for what the session tables have no place for.
CREATE TABLE IF NOT EXISTS repairs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    closed_at  TEXT,
    title      TEXT NOT NULL,
    vin        TEXT
);
CREATE TABLE IF NOT EXISTS repair_steps (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repair_id  INTEGER NOT NULL REFERENCES repairs(id),
    ts         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    session_id INTEGER,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_repair_steps ON repair_steps(repair_id, id);
-- Opt-in AI tables (design §4.8). Deliberately outside `events`: that table is a
-- record of vehicle interactions, not of chat. Additive and behind the same
-- degrade-to-no-op behaviour as everything else here.
CREATE TABLE IF NOT EXISTS ai_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    provider      TEXT,
    model         TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_est      REAL
);
CREATE TABLE IF NOT EXISTS ai_conversations (
    id         TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title      TEXT
);
CREATE TABLE IF NOT EXISTS ai_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    ts              TEXT NOT NULL,
    role            TEXT,
    content         TEXT,
    meta            TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_messages ON ai_messages(conversation_id, id);
"""

#: Every column that holds a VIN.
_VIN_COLUMNS = (("vehicles", "vin"), ("sessions", "vin"), ("modules", "vin"),
                ("modules", "vin_read"), ("dtcs", "vin"), ("dtc_reads", "vin"),
                ("readings", "vin"), ("samples", "vin"), ("repairs", "vin"))
#: What may be such a VIN: the library that read it could also lose a character or two.
_STORED_VIN = re.compile(rb"[A-HJ-NPR-Za-hj-npr-z0-9]{8,17}")


def _vins_to_text(conn: sqlite3.Connection) -> None:
    """Turn the VINs an older version stored as bytes into text, so that they match.

    Safe to repeat. No row is ever removed: bytes that are no VIN stay as they are, and
    so does a vehicle that also has a text row (the VIN is the key of that table).
    """
    for table, column in _VIN_COLUMNS:
        # Every blob sorts after every text, so this finds them through the index.
        rows = conn.execute(f"SELECT DISTINCT {column} FROM {table} WHERE {column} >= x''")
        for (value,) in rows.fetchall():
            if isinstance(value, bytes) and _STORED_VIN.fullmatch(value):
                conn.execute(f"UPDATE OR IGNORE {table} SET {column} = ? WHERE {column} = ?",
                             (value.decode("ascii"), value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _text(value) -> str | None:
    """Text SQLite can store: a device name may hold bytes that are not UTF-8."""
    if value is None:
        return None
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


def _row(row: sqlite3.Row) -> dict:
    """A row as a dict. Bytes become text: no reader expects them (see _vins_to_text)."""
    return {key: value.decode("utf-8", "backslashreplace") if isinstance(value, bytes)
            else value for key, value in zip(row.keys(), row)}


#: Characters of one stored message; a longer one is marked as cut off.
_MESSAGE_LIMIT = 200_000


def _json_object(value) -> dict | None:
    try:
        found = json.loads(value) if value else None
    except (TypeError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _real(value) -> float | None:
    """A sample value as a float, so one odd value cannot lose the whole batch."""
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def data_dir() -> Path:
    override = os.environ.get("PACIFICA_OBD_HOME")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "pacifica-obd"
    return Path.home() / ".local" / "share" / "pacifica-obd"


def db_path() -> Path:
    override = os.environ.get("PACIFICA_OBD_DB")
    return Path(override).expanduser() if override else data_dir() / "pacifica.db"


def log_path() -> Path:
    override = os.environ.get("PACIFICA_OBD_LOG")
    return Path(override).expanduser() if override else data_dir() / "events.jsonl"


def logging_enabled(flag_disabled: bool = False) -> bool:
    if flag_disabled or os.environ.get("PACIFICA_OBD_NO_LOG") == "1":
        return False
    return True


class Store:
    """SQLite + JSONL persistence that degrades to a no-op on any failure."""

    def __init__(self, db_file: Path | str | None = None,
                 log_file: Path | str | None = None, readonly: bool = False):
        self.db_file = Path(db_file) if db_file else db_path()
        self.log_file = Path(log_file) if log_file else log_path()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if readonly:
            self._connect_readonly()
        else:
            self._connect_writable()

    # -- connection --------------------------------------------------------
    def _connect_writable(self) -> None:
        try:
            for path in (self.db_file, self.log_file):
                # Only our own folder is made private; a --db elsewhere is the user's.
                if path.parent == data_dir():
                    private_files.make_dir(path.parent)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
            private_files.ensure_file(self.db_file)
            conn = sqlite3.connect(self.db_file, check_same_thread=False, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA)
            # lightweight migrations for databases created by older versions
            for statement in (
                "ALTER TABLE vehicles ADD COLUMN profile_id TEXT",
                "ALTER TABLE vehicles ADD COLUMN powertrain TEXT",
                "ALTER TABLE vehicles ADD COLUMN nickname TEXT",
                "ALTER TABLE samples ADD COLUMN unit TEXT",
                "ALTER TABLE dtcs ADD COLUMN state TEXT",
                "ALTER TABLE ai_messages ADD COLUMN meta TEXT",
            ):
                try:
                    conn.execute(statement)
                except sqlite3.Error:
                    pass
            conn.commit()
            try:
                _vins_to_text(conn)
                conn.commit()
            except sqlite3.Error:  # tried again at the next start; reads cope meanwhile
                conn.rollback()
            self._conn = conn
        except (sqlite3.Error, OSError):
            self._conn = None

    def _connect_readonly(self) -> None:
        if not self.db_file.exists():
            self._conn = None
            return
        try:
            uri = self.db_file.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5.0)
            conn.row_factory = sqlite3.Row
            self._conn = conn
        except (sqlite3.Error, OSError):
            self._conn = None

    @property
    def available(self) -> bool:
        with self._lock:
            return self._conn is not None

    # -- low level ---------------------------------------------------------
    def _append_lines(self, records: list[dict]) -> None:
        try:
            text = "".join(json.dumps(record, default=str) + "\n" for record in records)
            private_files.ensure_file(self.log_file)
            with open(self.log_file, "a", encoding="utf-8", errors="backslashreplace") as handle:
                handle.write(text)
        except (OSError, ValueError, TypeError):
            pass

    def _append_log(self, record: dict, mirror: bool = True) -> int | None:
        record.setdefault("ts", _now())
        self._append_lines([record])
        if not mirror:
            return None
        try:
            detail = json.dumps(record, default=str)
        except (ValueError, TypeError):
            return None
        # mirror every event into the SQLite events table
        return self._execute(
            "INSERT INTO events (session_id, ts, kind, name, detail) VALUES (?, ?, ?, ?, ?)",
            (
                record.get("session_id"),
                record["ts"],
                record.get("kind"),
                record.get("name") or record.get("command") or record.get("code")
                or record.get("did"),
                detail,
            ),
        )

    def _write(self, action) -> int | None:
        """Run ``action(connection)`` as one transaction; None if it failed."""
        with self._lock:
            if self._conn is None:
                return None
            try:
                cur = action(self._conn)
                self._conn.commit()
                return cur.lastrowid
            except _BAD_VALUE:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                return None

    def _execute(self, sql: str, params: tuple = ()) -> int | None:
        return self._write(lambda conn: conn.execute(sql, params))

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            if self._conn is None:
                return []
            try:
                return [_row(row) for row in self._conn.execute(sql, params).fetchall()]
            except _BAD_VALUE:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                return []

    # -- sessions ----------------------------------------------------------
    def start_session(
        self, command: str, args: dict | None = None, port: str | None = None
    ) -> int | None:
        session_id = self._execute(
            "INSERT INTO sessions (started_at, command, args, port) VALUES (?, ?, ?, ?)",
            (_now(), command, json.dumps(args or {}, default=str), _text(port)),
        )
        self._append_log(
            {"kind": "command", "session_id": session_id, "command": command,
             "args": args, "port": port}
        )
        return session_id

    def finish_session(
        self, session_id: int | None, status: str = "ok", vin: str | None = None
    ) -> None:
        if session_id is not None:
            self._execute(
                "UPDATE sessions SET ended_at = ?, status = ?, "
                "vin = COALESCE(?, vin) WHERE id = ?",
                (_now(), status, vin, session_id),
            )
        self._append_log({"kind": "result", "session_id": session_id, "status": status, "vin": vin})

    def event(self, session_id: int | None, kind: str, name: str | None = None,
              detail: dict | None = None) -> int | None:
        """Log one event; returns its row, or None if the database did not take it."""
        return self._append_log(
            {"kind": kind, "session_id": session_id, "name": name, "detail": detail})

    def backfill_vin(self, session_id: int | None, vin: str | None) -> None:
        """Attach a late-discovered VIN to rows recorded earlier in the session."""
        if not session_id or not vin:
            return
        for table in ("modules", "dtcs", "dtc_reads", "readings", "samples"):
            self._execute(
                "UPDATE %s SET vin = ? WHERE session_id = ? AND vin IS NULL" % table,
                (vin, session_id),
            )
        self._append_log({"kind": "vin", "session_id": session_id, "vin": vin})
        self._execute("UPDATE sessions SET vin = ? WHERE id = ? AND vin IS NULL",
                      (vin, session_id))

    # -- domain data -------------------------------------------------------

    def upsert_vehicle(self, vin: str, make: str | None = None, model: str | None = None,
                       year: int | None = None, profile_id: str | None = None,
                       powertrain: str | None = None, nickname: str | None = None) -> None:
        if not isinstance(vin, str) or not vin:  # bytes would become a second, unreadable key
            return
        now = _now()
        self._execute(
            """INSERT INTO vehicles (vin, make, model, year, profile_id, powertrain, nickname, """
            """first_seen, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(vin) DO UPDATE SET last_seen = excluded.last_seen,
                   make = COALESCE(excluded.make, vehicles.make),
                   model = COALESCE(excluded.model, vehicles.model),
                   year = COALESCE(excluded.year, vehicles.year),
                   profile_id = COALESCE(excluded.profile_id, vehicles.profile_id),
                   powertrain = COALESCE(excluded.powertrain, vehicles.powertrain),
                   nickname = COALESCE(excluded.nickname, vehicles.nickname)""",
            (vin, make, model, year, profile_id, powertrain, nickname, now, now),
        )
        self._append_log({"kind": "vehicle", "vin": vin, "make": make, "model": model,
                          "year": year, "profile_id": profile_id, "powertrain": powertrain})

    def add_module(self, session_id: int | None, vin: str | None, bus: str, module: dict) -> None:
        self._execute(
            """INSERT INTO modules (session_id, ts, vin, bus, request_id, response_id, kind, """
            """vin_read, part_number)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, _now(), vin, bus, module.get("request_id"), module.get("response_id"),
             module.get("kind"), module.get("vin"), module.get("part_number")),
        )
        self._append_log(
            {"kind": "module", "session_id": session_id, "bus": bus,
             "name": module.get("request_id"), "module": module}
        )

    def add_dtcs(self, session_id: int | None, vin: str | None, bus: str, module: str,
                 dtcs: list[dict], raw: str | None = None, *,
                 read_status: str | None = None) -> None:
        """Store one module's codes **and** how the read went.

        Pass ``read_status`` (``ok``, ``negative``, ``no_response``, …) even when
        ``dtcs`` is empty: it is the only record that the module was asked. Without it
        the status is worked out from ``raw``, or left unrecorded.
        """
        if read_status is None and (raw or dtcs):
            read_status = "ok" if dtcs else dtc_read_status(raw)
        if read_status is not None:
            self._execute(
                "INSERT INTO dtc_reads (session_id, ts, vin, bus, module, kind, status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, _now(), vin, bus, module, "stored" if bus == "obd" else "uds",
                 read_status))
        for dtc in dtcs or []:
            self._add_dtc(session_id, vin, bus, module, dtc,
                          dtc.get("state") or dtc_state(dtc.get("status")), raw)

    def add_generic_codes(self, session_id: int | None, vin: str | None, codes: dict) -> None:
        """Store an :func:`obd_generic.read_codes` result: all three lists and statuses.

        Rows go under bus ``obd``, module ``PCM``, with ``state`` naming the list.
        """
        for kind in ("stored", "pending", "permanent"):
            status = (codes.get("read") or {}).get(kind)
            if status is None or status == "not_read":
                continue
            self._execute(
                "INSERT INTO dtc_reads (session_id, ts, vin, bus, module, kind, status)"
                " VALUES (?, ?, ?, 'obd', 'PCM', ?, ?)",
                (session_id, _now(), vin, kind, status))
            for dtc in codes.get(kind) or []:
                self._add_dtc(session_id, vin, "obd", "PCM", dtc, kind, None)

    def _add_dtc(self, session_id, vin, bus, module, dtc: dict, state: str, raw) -> None:
        flags = dtc.get("flags")
        self._execute(
            """INSERT INTO dtcs (session_id, ts, vin, bus, module, code, failure_type, status,
                                 flags, raw, state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, _now(), vin, bus, module, dtc.get("code"), dtc.get("failure_type"),
             dtc.get("status"), json.dumps(flags) if flags is not None else None, raw, state),
        )
        self._append_log({"kind": "dtc", "session_id": session_id, "bus": bus,
                          "module": module, **dtc, "state": state})

    def add_reading(self, session_id: int | None, vin: str | None, bus: str, module: str,
                    did: str, name: str | None, value_hex: str | None, value_ascii: str | None,
                    status: str, raw: str | None = None, category: str | None = None) -> None:
        self._execute(
            """INSERT INTO readings (session_id, ts, vin, bus, module, did, name, value_hex, """
            """value_ascii, status, raw, category)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, _now(), vin, bus, module, did, name, value_hex, value_ascii, status,
             raw, category),
        )
        self._append_log({"kind": "reading", "session_id": session_id, "bus": bus, "module": module,
                          "did": did, "name": name, "hex": value_hex, "ascii": value_ascii,
                          "status": status, "category": category})

    # -- repairs -----------------------------------------------------------
    def add_repair(self, title: str) -> int | None:
        repair_id = self._execute("INSERT INTO repairs (created_at, title) VALUES (?, ?)",
                                  (_now(), _text(title)))
        self._append_log({"kind": "repair", "name": "started", "repair_id": repair_id,
                          "title": title})
        return repair_id

    def set_repair_vin(self, repair_id: int, vin: str | None) -> None:
        self._execute("UPDATE repairs SET vin = ? WHERE id = ?", (vin, repair_id))

    def close_repair(self, repair_id: int, closed: bool = True) -> None:
        self._execute("UPDATE repairs SET closed_at = ? WHERE id = ?",
                      (_now() if closed else None, repair_id))
        self._append_log({"kind": "repair", "name": "closed" if closed else "reopened",
                          "repair_id": repair_id})

    def add_repair_step(self, repair_id: int, kind: str, session_id: int | None,
                        detail: dict | None = None) -> int | None:
        """The new step's ID, or None if it was **not** saved: check it before a clear."""
        step_id = self._execute(
            "INSERT INTO repair_steps (repair_id, ts, kind, session_id, detail)"
            " VALUES (?, ?, ?, ?, ?)",
            (repair_id, _now(), kind, session_id, json.dumps(detail or {}, default=str)))
        self._append_log({"kind": "repair", "name": kind, "repair_id": repair_id,
                          "session_id": session_id, "detail": detail})
        return step_id

    def update_repair_step(self, step_id: int, detail: dict) -> None:
        self._execute("UPDATE repair_steps SET detail = ? WHERE id = ?",
                      (json.dumps(detail, default=str), step_id))

    def repairs(self, limit: int = 100) -> list[dict]:
        """Open repairs first, then the newest."""
        return self._query("SELECT * FROM repairs ORDER BY closed_at IS NOT NULL, id DESC"
                           " LIMIT ?", (limit,))

    def repair(self, repair_id: int) -> dict | None:
        """One repair with its ``steps``, oldest first; ``detail`` is decoded."""
        rows = self._query("SELECT * FROM repairs WHERE id = ?", (repair_id,))
        if not rows:
            return None
        steps = self._query("SELECT * FROM repair_steps WHERE repair_id = ? ORDER BY id",
                            (repair_id,))
        for step in steps:
            try:
                step["detail"] = json.loads(step["detail"] or "{}")
            except ValueError:
                step["detail"] = {}
        return {**rows[0], "steps": steps}

    # -- queries -----------------------------------------------------------
    def vehicles(self) -> list[dict]:
        """Known vehicles, newest first, each VIN once."""
        rows: dict[str, dict] = {}
        for row in self._query("SELECT * FROM vehicles ORDER BY last_seen DESC"):
            rows.setdefault(row["vin"], row)
        return list(rows.values())

    def latest_vehicle(self) -> dict | None:
        """The newest vehicle with a whole VIN: an older version could store part of one."""
        return next((row for row in self.vehicles() if looks_like_vin(row["vin"])), None)

    def add_sample(self, session_id: int | None, vin: str | None, bus: str, module: str,
                   did: str, name: str | None, value_num: float | None, value_text: str | None,
                   unit: str | None = None, status: str = "ok", raw: str | None = None,
                   ts: str | None = None) -> None:
        self.add_samples(session_id, vin, [{
            "bus": bus, "module": module, "did": did, "name": name, "value_num": value_num,
            "value_text": value_text, "unit": unit, "status": status, "raw": raw, "ts": ts}])

    def add_samples(self, session_id: int | None, vin: str | None, samples: Iterable[dict], *,
                    log: bool = True) -> None:
        """Store many samples in one transaction (one commit per row is ~50x slower).

        Keys are the ``samples`` columns: ``bus, module, did, name, value_num,
        value_text, unit, status, raw, ts``. Give every value of one polling cycle
        the same ``ts``; rows without one share the time of this call. ``log=False``
        skips the JSONL log (seeded demo data).
        """
        now = _now()
        rows = [{"unit": None, "name": None, "raw": None, "value_num": None,
                 "value_text": None, **sample, "status": sample.get("status") or "ok",
                 "ts": sample.get("ts") or now} for sample in samples]
        if not rows:
            return
        self._write(lambda conn: conn.executemany(
            """INSERT INTO samples (session_id, ts, vin, bus, module, did, name, value_num,
                                    value_text, unit, status, raw)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(session_id, row["ts"], vin, row["bus"], row["module"], row["did"], row["name"],
              _real(row["value_num"]), _text(row["value_text"]), row["unit"], row["status"],
              row["raw"])
             for row in rows]))
        if log:  # high-rate samples go to the JSONL log only, not the events table
            self._append_lines([
                {"kind": "sample", "session_id": session_id, "module": row["module"],
                 "did": row["did"], "value": row["value_num"], "text": row["value_text"],
                 "unit": row["unit"], "status": row["status"], "ts": row["ts"]}
                for row in rows])

    def query(self, sql: str, params: Iterable = ()) -> list[dict]:
        """Rows of a SELECT, as dicts; ``[]`` on any error. Callers own the SQL.

        Bind values with ``?``; never format user text into ``sql``.
        """
        if sql.lstrip()[:6].upper() != "SELECT":
            raise ValueError("query() only runs SELECT")
        return self._query(sql, tuple(params))

    def columns(self, table: str) -> list[str]:
        """Column names of a table (empty if there is no such table)."""
        return [row["name"] for row in
                self._query("SELECT name FROM pragma_table_info(?)", (table,))]

    def sessions(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """Newest first, each with ``read_codes``, ``read_module_codes`` (bool) and
        ``sample_count`` (int)."""
        return self._sessions("", (), limit, offset)

    def session(self, session_id: int) -> dict | None:
        rows = self._sessions("WHERE s.id = ?", (session_id,), 1, 0)
        return rows[0] if rows else None

    def latest_session_with_codes(self, vin: str | None = None) -> dict | None:
        """The newest session that really read trouble codes (even if it found none)."""
        rows = self._sessions(
            f"WHERE {self._read_codes()} AND (? IS NULL OR s.vin = ?)", (vin, vin), 1, 0)
        return rows[0] if rows else None

    def sessions_with_codes(self, source: str, limit: int = 40) -> list[dict]:
        """Newest first: the sessions that read the codes of ``"modules"`` (UDS) or of
        the ``"engine"`` (the generic read, which says nothing about brakes or airbags)."""
        return self._sessions(f"WHERE {self._read_codes(source)}", (), limit, 0)

    def neighbour_vins(self, session_id: int) -> tuple[str | None, str | None]:
        """The VIN last seen before a session and the next one seen after it.

        A module scan does not always record its VIN; this says which car it can be.
        """
        before = self._query("SELECT vin FROM sessions WHERE vin IS NOT NULL AND id < ?"
                             " ORDER BY id DESC LIMIT 1", (session_id,))
        after = self._query("SELECT vin FROM sessions WHERE vin IS NOT NULL AND id > ?"
                            " ORDER BY id LIMIT 1", (session_id,))
        return (before[0]["vin"] if before else None, after[0]["vin"] if after else None)

    #: ``(kinds in dtc_reads, which dtcs rows)`` of each source of codes.
    _CODE_SOURCES = {None: ("'uds', 'stored'", "1"), "modules": ("'uds'", "d.bus IS NOT 'obd'"),
                     "engine": ("'stored'", "d.bus = 'obd'")}

    def _read_codes(self, source: str | None = None) -> str:
        """The SQL condition "session ``s`` really read codes".

        A failed read is not "read codes". Sessions from before dtc_reads existed count
        only if they stored a code: an empty one cannot be told from a failed one.
        """
        kinds, rows = self._CODE_SOURCES[source]
        found = f"EXISTS (SELECT 1 FROM dtcs d WHERE d.session_id = s.id AND {rows})"
        if self._conn is not None and not self.columns("dtc_reads"):
            # A read-only open of a database from an older version: no migration ran.
            return found
        return f"""(EXISTS (SELECT 1 FROM dtc_reads r WHERE r.session_id = s.id
                            AND r.status = 'ok' AND r.kind IN ({kinds})) OR {found})"""

    def _sessions(self, where: str, params: tuple, limit: int, offset: int) -> list[dict]:
        rows = self._query(
            f"""SELECT s.*, {self._read_codes()} AS read_codes,
                       {self._read_codes("modules")} AS read_module_codes,
                       (SELECT COUNT(*) FROM samples p WHERE p.session_id = s.id) AS sample_count
                FROM sessions s {where} ORDER BY s.id DESC LIMIT ? OFFSET ?""",
            (*params, max(0, int(limit)), max(0, int(offset))))
        for row in rows:
            row["read_codes"] = bool(row["read_codes"])
            row["read_module_codes"] = bool(row["read_module_codes"])
        return rows

    def session_rows(self, session_id: int, table: str) -> list[dict]:
        """Every ``modules``/``dtcs``/``dtc_reads``/``readings`` row of one session.

        ``dtcs`` rows always have ``state`` (worked out for rows of older versions).
        """
        if table not in ("modules", "dtcs", "dtc_reads", "readings"):
            raise ValueError(f"not a per-session table: {table!r}")
        rows = self._query(f"SELECT * FROM {table} WHERE session_id = ? ORDER BY id",
                           (session_id,))
        if table == "dtcs":
            for row in rows:
                row["state"] = row.get("state") or dtc_state(row.get("status"))
        return rows

    def vehicle(self, vin: str) -> dict | None:
        rows = self._query("SELECT * FROM vehicles WHERE vin = ?", (vin,))
        return rows[0] if rows else None

    # -- AI usage + opt-in conversations (design §4.8) ---------------------
    def ai_record_usage(self, provider: str | None, model: str | None,
                        input_tokens: int, output_tokens: int,
                        cost_est: float | None) -> None:
        """``cost_est`` None means the price is unknown, which is not the same as free."""
        self._execute(
            "INSERT INTO ai_usage (ts, provider, model, input_tokens, output_tokens, cost_est)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), provider, model, int(input_tokens or 0), int(output_tokens or 0),
             None if cost_est is None else float(cost_est)),
        )

    def ai_save_conversation(self, conversation_id: str, messages: list[dict],
                             title: str | None = None) -> None:
        """Replace what is stored of a conversation. A message may carry ``ts``, when it
        was written, and ``meta``, what was shown with it; its first title is kept."""
        if not conversation_id:
            return
        now = _now()

        def stored(message: dict) -> tuple:
            text, meta = str(message.get("content") or ""), message.get("meta")
            if len(text) > _MESSAGE_LIMIT:
                text, meta = text[:_MESSAGE_LIMIT], {**(meta or {}), "truncated": True}
            return (conversation_id, message.get("ts") or now, str(message.get("role") or ""),
                    text, json.dumps(meta, default=str) if meta else None)

        def save(conn):
            conn.execute(
                """INSERT INTO ai_conversations (id, created_at, updated_at, title)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at,
                       title = COALESCE(ai_conversations.title, excluded.title)""",
                (conversation_id, now, now, title))
            conn.execute("DELETE FROM ai_messages WHERE conversation_id = ?", (conversation_id,))
            return conn.executemany(
                "INSERT INTO ai_messages (conversation_id, ts, role, content, meta)"
                " VALUES (?, ?, ?, ?, ?)",
                [stored(message) for message in messages or []])

        self._write(save)  # one transaction: a failure cannot leave half a conversation

    def ai_list_conversations(self, limit: int = 50) -> list[dict]:
        return self._query(
            "SELECT id, created_at, updated_at, title FROM ai_conversations"
            " ORDER BY updated_at DESC LIMIT ?", (max(1, int(limit)),))

    def ai_get_conversation(self, conversation_id: str) -> dict | None:
        rows = self._query("SELECT * FROM ai_conversations WHERE id = ?", (conversation_id,))
        if not rows:
            return None
        messages = self._query(
            "SELECT * FROM ai_messages WHERE conversation_id = ? ORDER BY id", (conversation_id,))
        # ``meta`` is missing in a database that an older version made and nobody wrote to.
        messages = [{"role": row["role"], "content": row["content"], "ts": row["ts"],
                     "meta": _json_object(row.get("meta"))} for row in messages]
        return {"conversation": rows[0], "messages": messages}

    def ai_delete_conversation(self, conversation_id: str) -> None:
        def delete(conn):
            conn.execute("DELETE FROM ai_messages WHERE conversation_id = ?", (conversation_id,))
            return conn.execute("DELETE FROM ai_conversations WHERE id = ?", (conversation_id,))

        self._write(delete)

    def ai_delete_conversations(self) -> None:
        self._execute("DELETE FROM ai_messages")
        self._execute("DELETE FROM ai_conversations")

    def vehicle_summary(self, vin: str) -> dict:
        return {
            "vin": vin,
            "dtcs": self._query("SELECT * FROM dtcs WHERE vin = ? ORDER BY ts DESC", (vin,)),
            "modules": self._query("SELECT * FROM modules WHERE vin = ? ORDER BY ts DESC", (vin,)),
            "readings": self._query(
                "SELECT * FROM readings WHERE vin = ? ORDER BY ts DESC", (vin,)
            ),
            "samples": self._query("SELECT * FROM samples WHERE vin = ? ORDER BY ts DESC", (vin,)),
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
