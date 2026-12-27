"""Single-owner adapter access for the web UI.

FastAPI is async; the adapter is a blocking serial device that exactly **one**
thread may use. This module provides:

* :class:`BusWorker` — one background thread, one FIFO job queue, cooperative
  cancellation via a ``threading.Event`` per job. HTTP handlers never touch the
  adapter: they submit a job and ``await`` its future (or subscribe to its event
  stream). A long-running job (a live watch/monitor) *holds the bus*, so a second
  bus request is refused with :class:`BusBusy` → HTTP 409 ``bus_busy`` — the same
  "one owner at a time" rule the TUI enforces.
* :class:`StreamChannel` — a tiny fan-out for SSE: the worker thread publishes
  events, each browser subscriber gets an ``asyncio.Queue`` fed through the loop.
* Adapter backends: :class:`SerialBackend` (the real thing) plus
  :class:`FakeBackend` / :class:`FakeAdapter` / :class:`FakeOBD` used by the
  standalone tests and by ``--demo``.

Nothing here imports FastAPI, so it is unit-testable on its own.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from pacifica_obd import obd_generic
from pacifica_obd.adapter import AdapterError, ElmAdapter
from pacifica_obd.diag_session import SessionKeeper
from pacifica_obd.elm import Elm327Error
from pacifica_obd.obd_generic import GENERIC_PROTOCOL
from pacifica_obd.profiles import response_id as _profile_response_id
from pacifica_obd.web import errors

__all__ = [
    "BusBusy", "JobCancelled", "JobContext", "Job", "StreamChannel", "BusWorker",
    "SerialBackend", "FakeAdapter", "FakeOBD", "FakeBackend", "Backend",
    "list_serial_ports", "GENERIC_PROTOCOL",
]


class BusBusy(RuntimeError):
    """Another job owns the adapter (HTTP 409 ``bus_busy``)."""


# How long after a failed database open before the next try. An open can wait 5 s for a lock.
STORE_RETRY_S = 30.0


class JobCancelled(RuntimeError):
    """The job was cancelled before it could start."""


# Bound the tracked-job table (finished jobs only) and the pending FIFO, so a
# burst of requests cannot grow memory without limit while one job runs slowly.
MAX_TRACKED_JOBS = 200
MAX_QUEUED_JOBS = 32


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- #
# SSE fan-out
# --------------------------------------------------------------------------- #
class StreamChannel:
    """A thread-safe event fan-out for one job's SSE subscribers.

    Events carry a monotonic ``seq`` so a reconnecting client can resume from
    ``Last-Event-ID``; a bounded history makes that replay cheap.
    """

    def __init__(self, history: int = 1000):
        self._lock = threading.Lock()
        self._subs: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = {}
        self._history: deque[tuple[int, str, dict]] = deque(maxlen=history)
        self._seq = 0
        self._closed = False
        self._reason = "done"

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def subscribe(self, loop: asyncio.AbstractEventLoop, last_event_id: int | None = None):
        """Register ``loop`` for events; returns ``(subscription_id, queue)``.

        A stream that already ended is replayed first: one that fails at once would
        otherwise end before the browser connects, and its error would be lost.
        """
        q: asyncio.Queue = asyncio.Queue(maxsize=4096)
        with self._lock:
            if last_event_id is not None or self._closed:
                for seq, event, data in self._history:
                    if seq > (last_event_id or 0):
                        q.put_nowait((seq, event, data))
            if self._closed:
                q.put_nowait((self._seq, "closed", {"reason": self._reason}))
                return -1, q
            sid = id(q)
            self._subs[sid] = (loop, q)
        return sid, q

    def unsubscribe(self, sid: int) -> None:
        with self._lock:
            self._subs.pop(sid, None)

    def publish(self, event: str, data: dict) -> None:
        """Publish from the worker thread (or any thread)."""
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._history.append((seq, event, data))
            subs = list(self._subs.values())
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(self._put, q, seq, event, data)
            except RuntimeError:  # loop already closed; drop the subscriber
                pass

    @staticmethod
    def _put(q: asyncio.Queue, seq: int, event: str, data: dict) -> None:
        """Enqueue, evicting the oldest item if the subscriber has fallen behind.

        A terminal event (`done`/`closed`) must never be dropped just because a
        slow reader filled the queue: the stream would then never end.
        """
        try:
            q.put_nowait((seq, event, data))
            return
        except asyncio.QueueFull:
            pass
        try:
            q.get_nowait()  # drop the oldest sample
        except asyncio.QueueEmpty:
            pass
        try:
            q.put_nowait((seq, event, data))
        except asyncio.QueueFull:
            pass

    def close(self, reason: str = "done") -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._reason = reason
            self._seq += 1
            seq = self._seq
            subs = list(self._subs.values())
            self._subs.clear()
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(self._put, q, seq, "closed", {"reason": reason})
            except RuntimeError:
                pass


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #
@dataclass
class SessionRecord:
    """The stored session of one job: set ``vin``/``status`` before leaving it."""

    store: Any
    id: int | None
    status: str | None = None  # None = decided by how the job ends
    vin: str | None = None


@dataclass
class JobContext:
    """Handed to a job body: the adapter, the cancel flag, and progress helpers."""

    worker: "BusWorker"
    job: "Job"

    @property
    def cancel(self) -> threading.Event:
        return self.job.cancel

    def cancelled(self) -> bool:
        return self.job.cancel.is_set()

    def uds(self):
        """The raw ELM/UDS adapter (owns the port while called)."""
        return self.worker.backend.uds()

    def obd(self):
        """The python-OBD connection (owns the port while called)."""
        return self.worker.backend.obd()

    @property
    def store(self):
        return self.worker.store()

    @contextmanager
    def session(self, command: str, args: dict | None = None):
        """Record one stored session around a job body; yields a :class:`SessionRecord`.

        The outcome is stored whatever happens: ``error`` if the body raises,
        ``cancelled`` if the job was cancelled, else ``record.status``.
        """
        record = SessionRecord(self.store, self.open_session(command, args))
        try:
            yield record
        except BaseException:
            if record.status is None:
                record.status = "cancelled" if self.cancelled() else "error"
            raise
        else:
            if record.status is None:
                record.status = "cancelled" if self.cancelled() else "ok"
        finally:
            self.close_session(record.id, record.status or "ok", record.vin)

    def open_session(self, command: str, args: dict | None = None):
        """Start a persisted session for this job; returns its id or None."""
        store = self.store
        if store is None:
            return None
        try:
            return store.start_session(command, args or {},
                                       getattr(self.worker.backend, "port", None))
        except Exception:  # noqa: BLE001 - persistence never breaks a job
            return None

    def close_session(self, session_id, status: str = "ok", vin: str | None = None) -> None:
        if self.store is None or session_id is None:
            return
        try:
            self.store.finish_session(session_id, status, vin)
        except Exception:  # noqa: BLE001
            pass

    def progress(self, **fields) -> None:
        self.job.progress.update(fields)
        self.job.publish("progress", {**self.job.progress, "job": self.job.id})

    def emit(self, event: str, data: dict) -> None:
        self.job.publish(event, data)

    def log(self, message: str) -> None:
        self.job.publish("log", {"message": message, "ts": _now()})


@dataclass
class Job:
    id: str
    name: str
    cancel: threading.Event
    future: concurrent.futures.Future
    body: Callable[["JobContext"], Any] | None = None
    holds_bus: bool = False
    #: The stored session a stream is recording into, if any (shown to the user).
    recording: int | None = None
    state: str = "queued"          # queued|running|done|error|cancelled
    progress: dict = field(default_factory=dict)
    result: Any = None
    error: dict | None = None
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    channel: StreamChannel = field(default_factory=StreamChannel)

    def publish(self, event: str, data: dict) -> None:
        if not self.channel.closed:
            self.channel.publish(event, data)

    @property
    def duration_ms(self) -> int | None:
        if self.started is None:
            return None
        end = self.finished if self.finished is not None else time.time()
        return int((end - self.started) * 1000)

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "holds_bus": self.holds_bus,
            "recording": self.recording,
            "progress": dict(self.progress),
            "duration_ms": self.duration_ms,
            "error": self.error,
            "subscribers": self.channel.subscribers,
        }


# --------------------------------------------------------------------------- #
# adapter backends
# --------------------------------------------------------------------------- #
class Backend(Protocol):
    """What a :class:`BusWorker` needs from an adapter owner."""

    def uds(self): ...
    def obd(self): ...
    def close(self) -> None: ...
    def info(self) -> dict: ...
    @property
    def attached(self) -> bool: ...


class _Keeper(SessionKeeper):
    """A :class:`SessionKeeper` that remembers whether the port failed.

    Scans turn an adapter failure into a partial result, so no exception reaches
    the worker; without this flag the dead handle would be used for ever.
    """

    failed = False

    def cmd(self, command: str, wait: float | None = None) -> list[str]:
        try:
            return super().cmd(command, wait=wait)
        except (Elm327Error, OSError):
            self.failed = True
            raise


class SerialBackend:
    """The real backend: an ``ElmAdapter`` and/or a python-OBD connection.

    macOS ``/dev/cu.*`` is exclusive, so only one of the two is ever open. The
    worker thread is the only caller, so switching between them is safe.
    ``generation`` changes with every open or close: a confirm token names the
    connection it was reviewed on.
    """

    def __init__(self, port: str | None = None, baudrate: int = 115200,
                 timeout: float = 2.0, check_voltage: bool = False,
                 protocol: str | None = GENERIC_PROTOCOL):
        self.requested_port = port
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.check_voltage = check_voltage
        self.protocol = protocol
        self._elm: _Keeper | None = None
        self._conn = None
        self._car_seen = False
        self._last_info: dict = {}
        self.generation = 0

    @property
    def attached(self) -> bool:
        return self._elm is not None or self._conn is not None

    def configure(self, **changes) -> None:
        """Change port/speed for the next open. Closes the port: it is in use."""
        self.close()
        for name, value in changes.items():
            setattr(self, name, value)
        self.port = self.requested_port

    def _close_conn(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            self.generation += 1
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - it may already be unplugged
                pass

    def _close_elm(self) -> None:
        elm, self._elm = self._elm, None
        if elm is not None:
            self.generation += 1
            try:
                elm.close()
            except Exception:  # noqa: BLE001
                pass

    def uds(self) -> SessionKeeper:
        if self._elm is None:
            self._close_conn()
            elm = ElmAdapter(port=self.requested_port, baudrate=self.baudrate,
                             timeout=self.timeout)
            self._elm = _Keeper(elm)
            self.port = elm.port
            self.generation += 1
        return self._elm

    def obd(self):
        """The python-OBD connection; the car itself may still be silent.

        It learns the car's PIDs only when it opens, so a connection made with the
        ignition off is replaced once the car starts to answer.
        """
        if self._conn is not None and not self._car_seen:
            link = obd_generic.link_state(self._conn)
            if link != "adapter":  # lost, or the ignition was turned on since
                self._close_conn()
        if self._conn is None:
            self._close_elm()
            self._conn = obd_generic.open_connection(
                self.requested_port, baudrate=self.baudrate, timeout=self.timeout,
                check_voltage=self.check_voltage, protocol=self.protocol)
            self._car_seen = obd_generic.link_state(self._conn) == "car"
            self.port = self._conn.port_name() or self.requested_port
            self.generation += 1
        return self._conn

    def drop_if_lost(self) -> None:
        """Close a connection whose adapter went away, so the next job reopens it."""
        if self._elm is not None and self._elm.failed:
            self._close_elm()
        if self._conn is not None \
                and str(self._conn.status()).strip().lower() == "not connected":
            self._close_conn()
        if not self.attached:
            self._last_info = {}

    def tick(self) -> float | None:
        """Keep a held diagnostic session alive; seconds until the next call."""
        return self._elm.tick() if self._elm is not None else None

    def info(self) -> dict:
        """Read and remember who is attached (python-OBD; the car may be silent)."""
        self._last_info = obd_generic.connection_info(self.obd())
        return self.cached_info()

    def cached_info(self) -> dict:
        """Last known adapter info. Never touches the adapter."""
        return {"port": self.port, "status": None, "protocol": None, "adapter": None,
                "voltage": None, "vin": None, **self._last_info, "attached": self.attached}

    def close(self) -> None:
        self._close_elm()
        self._close_conn()
        self._last_info = {}


def list_serial_ports() -> list[str]:
    """Enumerate candidate serial devices *without opening them*.

    ``obd.scan_serial()`` probes every device with ``serial.Serial(...)``, which
    would reopen the adapter this app is already using. ``list_ports.comports()``
    is purely passive, exactly like the TUI's port list.
    """
    try:
        from serial.tools import list_ports

        devices = [info.device for info in list_ports.comports() if info.device]
    except Exception:  # noqa: BLE001 - enumeration is best effort
        return []
    names = set(devices)
    for device in list(names):  # prefer callout (cu.*) names over dial-in (tty.*)
        if "/dev/tty." in device:
            callout = device.replace("/dev/tty.", "/dev/cu.", 1)
            if callout in names:
                names.discard(device)

    def rank(device: str) -> tuple[int, str]:
        low = device.lower()
        preferred = any(key in low for key in ("usbserial", "vlinker", "ftdi", "usbmodem"))
        return (0 if preferred else 1, device)

    return sorted(names, key=rank)


# --------------------------------------------------------------------------- #
# the worker
# --------------------------------------------------------------------------- #
def _resolve(future: concurrent.futures.Future, result=None, error=None) -> None:
    """Settle a future; the client may have cancelled it a moment ago."""
    try:
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)
    except concurrent.futures.InvalidStateError:
        pass


class BusWorker:
    """One thread, one job at a time, cooperative cancellation.

    ``submit`` returns a :class:`Job` immediately; the caller awaits
    ``job.future``. Jobs run FIFO. A job that ``holds_bus`` (a live stream) makes
    every later bus request fail with :class:`BusBusy` instead of queueing behind
    an indefinite stream, which is what a user expects from "Stop" + "Scan".
    """

    def __init__(self, backend: Backend, *, bus: str = "can-c",
                 store_factory=None):
        self.backend = backend
        self.bus = bus
        self.store_factory = store_factory
        self._store = None
        self._store_lock = threading.Lock()
        self._store_retry_at = 0.0
        self._wake = threading.Condition()
        self._pending: deque[Job] = deque()
        self._jobs: dict[str, Job] = {}
        self._active: Job | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Start (or restart) the worker; a no-op while it is still running."""
        with self._wake:
            if self.running:
                return
            self._stopping = False
            self._thread = threading.Thread(target=self._run, name="pacifica-bus", daemon=True)
            self._thread.start()

    def request_stop(self) -> None:
        """Ask every job and the worker to finish, without waiting."""
        with self._wake:
            self._stopping = True
            self._wake.notify_all()
        self.cancel_all()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the worker to finish. The *worker* closes the adapter when it does."""
        self.request_stop()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # -- jobs --------------------------------------------------------------
    def submit(self, fn: Callable[[JobContext], Any], *, name: str = "job",
               exclusive: bool = False, holds_bus: bool = False,
               job_id: str | None = None) -> Job:
        """Queue ``fn``. Raises :class:`BusBusy` rather than wait behind a stream.

        A stream that is queued but not yet running counts as the holder too:
        whatever queued behind it would wait for as long as someone watches.
        """
        with self._wake:
            if self._stopping:
                raise BusBusy("the bus worker is shutting down")
            waiting = [*([self._active] if self._active else []), *self._pending]
            holder = next((job for job in waiting if job.holds_bus), None)
            if holder is not None:
                raise BusBusy(f"the adapter is busy with '{holder.name}'; stop it first")
            if exclusive and waiting:
                raise BusBusy("another bus operation is queued or running")
            if len(self._pending) >= MAX_QUEUED_JOBS:
                raise BusBusy(f"too many queued bus operations ({MAX_QUEUED_JOBS})")
            job = Job(id=job_id or uuid.uuid4().hex[:12], name=name, cancel=threading.Event(),
                      future=concurrent.futures.Future(), body=fn, holds_bus=holds_bus)
            self._jobs[job.id] = job
            self._prune()
            self._pending.append(job)
            self._wake.notify_all()
        return job

    def _prune(self) -> None:
        """Bound the job table with *finished* jobs only.

        Evicting a queued/running job would remove the only handle a client has
        to cancel it (and ``cancel_all`` could no longer find it), so unfinished
        work is always retained.
        """
        excess = len(self._jobs) - MAX_TRACKED_JOBS
        if excess > 0:
            finished = [jid for jid, job in self._jobs.items() if job.finished is not None]
            for jid in finished[:excess]:
                del self._jobs[jid]

    def get(self, job_id: str) -> Job | None:
        with self._wake:
            return self._jobs.get(job_id)

    def store(self):
        """The persistence store, or None. Opened on first use.

        A failed open is tried again, at most every ``STORE_RETRY_S``: a database that is
        locked for a moment must not switch recording off until the next restart.
        """
        with self._store_lock:
            if getattr(self._store, "available", False) or time.monotonic() < self._store_retry_at:
                return self._store
            self._store_retry_at = time.monotonic() + STORE_RETRY_S
            try:
                store = self.store_factory() if self.store_factory else None
            except Exception:  # noqa: BLE001 - persistence never breaks a job
                store = None
            # An unavailable store still writes the event log, so None does not replace it.
            self._store = store if store is not None else self._store
            return self._store

    @property
    def active(self) -> Job | None:
        return self._active

    @property
    def busy(self) -> bool:
        return self._active is not None

    def jobs(self) -> list[Job]:
        with self._wake:
            return list(self._jobs.values())

    def cancel(self, job_id: str) -> bool:
        with self._wake:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            job.cancel.set()
            never_ran = job in self._pending
            if never_ran:
                self._pending.remove(job)
                job.state, job.finished = "cancelled", time.time()
        if never_ran:
            job.channel.close("cancelled")
            _resolve(job.future, error=JobCancelled("cancelled before start"))
        return True

    def cancel_all(self) -> None:
        for job in self.jobs():
            if job.finished is None:
                self.cancel(job.id)

    def status(self) -> dict:
        with self._wake:
            queued = len(self._pending)
            # A job that was accepted owns the bus, even before its thread wakes up.
            holder = self._active or (self._pending[0] if self._pending else None)
        return {
            "busy": holder is not None,
            "holder": holder.name if holder is not None else None,
            "holder_id": holder.id if holder is not None else None,
            "queued": queued,
            "bus": self.bus,
            "attached": bool(getattr(self.backend, "attached", False)),
        }

    # -- thread ------------------------------------------------------------
    def _run(self) -> None:
        try:
            while (job := self._next_job()) is not None:
                self._run_job(job)
        finally:
            # The worker owns the port for its whole life, so it is also the only
            # place the adapter is closed, even if stop() gave up waiting.
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass

    def _next_job(self) -> Job | None:
        """Wait for work, keeping a held diagnostic session alive meanwhile."""
        while True:
            delay = self._tick()
            with self._wake:
                if not self._pending and not self._stopping:
                    self._wake.wait(delay)
                if self._stopping:
                    return None
                if self._pending:
                    # Taken and made active in one step, so submit() never sees a gap.
                    self._active = job = self._pending.popleft()
                    job.state, job.started = "running", time.time()
                    return job

    def _tick(self) -> float | None:
        tick = getattr(self.backend, "tick", None)
        try:
            return tick() if tick is not None else None
        except (AdapterError, Elm327Error):
            self._drop_if_lost()
            return None

    def _drop_if_lost(self) -> None:
        drop = getattr(self.backend, "drop_if_lost", None)
        if drop is not None:
            drop()

    def _run_job(self, job: Job) -> None:
        job.publish("status", {"state": "running", "job": job.id, "name": job.name})
        result, error = None, None
        try:
            result = self._invoke(job)
        except BaseException as exc:  # noqa: BLE001 - report, never kill the thread
            error = exc
        try:
            self._drop_if_lost()
        except Exception:  # noqa: BLE001 - tidying up must not lose the result
            pass
        if job.cancel.is_set() or isinstance(error, JobCancelled):
            state = "cancelled"
        else:
            state = "done" if error is None else "error"
        # Everything visible is final, and the bus is free, before anyone waiting on
        # the future wakes up: they may well submit the next job at once.
        with self._wake:
            job.result, job.state, job.finished = result, state, time.time()
            if error is not None and state == "error":
                job.error = errors.from_exception(error).envelope()["error"]
            self._active = None
        if job.error is not None:
            job.publish("error", {"error": job.error})
        job.publish("status", {"state": state, "job": job.id, "duration_ms": job.duration_ms})
        if state != "cancelled":
            job.publish("done", {"state": state})
        job.channel.close(state)
        _resolve(job.future, result, error)

    def _invoke(self, job: Job) -> Any:
        if job.body is None:
            raise JobCancelled("job has no body")
        return job.body(JobContext(self, job))


# --------------------------------------------------------------------------- #
# fakes (tests + --demo)
# --------------------------------------------------------------------------- #
class _FakeQuantity:
    """A pint-Quantity lookalike so ``to_jsonable`` produces ``{value, unit}``."""

    def __init__(self, magnitude: float, units: str):
        self.magnitude = magnitude
        self.units = units

    def __str__(self) -> str:
        return f"{self.magnitude:g} {self.units}"

    def __repr__(self) -> str:
        return str(self)


class _FakeMessage:
    def __init__(self, data: bytes):
        self.data = data


class _FakeResp:
    def __init__(self, value=None, payload: str | None = None):
        self.value = value
        self.messages = [_FakeMessage(bytes.fromhex(payload))] if payload else []

    def is_null(self) -> bool:
        return self.value is None and not self.messages


class _FakeCommand:
    def __init__(self, name: str, command: str, desc: str = ""):
        self.name = name
        self.command = command.encode("ascii")
        self.desc = desc


def _isotp_lines(response_id: str, payload_hex: str) -> list[str]:
    """Encode a UDS payload as spaced ELM lines, multi-frame when > 7 bytes."""
    payload = bytes.fromhex(payload_hex)
    if len(payload) <= 7:
        frame = ("%02X" % len(payload)) + payload.hex().upper()
        return [f"{response_id} " + " ".join(frame[i:i + 2] for i in range(0, len(frame), 2))]
    length = len(payload)
    first = bytes([0x10 | ((length >> 8) & 0x0F), length & 0xFF]) + payload[:6]
    lines = [f"{response_id} " + " ".join("%02X" % b for b in first)]
    rest = payload[6:]
    seq = 1
    for i in range(0, len(rest), 7):
        chunk = bytes([0x20 | (seq & 0x0F)]) + rest[i:i + 7]
        lines.append(f"{response_id} " + " ".join("%02X" % b for b in chunk))
        seq += 1
    return lines


# A deliberately fake VIN (never a real vehicle). AGENTS.md: no real VINs.
FAKE_VIN = "2C4RC1BG7MR000001"


class FakeAdapter:
    """Scripted ELM/UDS responder for tests and demo mode.

    Answers AT configuration with ``OK``, replays synthetic frames for a fixed
    set of modules, and records every command it receives in ``self.commands``
    so a test can assert addressing/flow-control behaviour.
    """

    def __init__(self, *, modules: dict[str, int] | None = None,
                 vin: str = FAKE_VIN,
                 dtcs: dict[str, str] | None = None,
                 dids: dict[str, dict[int, str]] | None = None,
                 refuse: set[str] | None = None,
                 refuse_filter: bool = False,
                 adapter_id: str = "STN1170 v4.3.2",
                 seeds: dict[str, str] | None = None,
                 security_accept: bool = True,
                 buses: dict[str, str] | None = None,
                 require_unlock: bool = False):
        # modules: request id -> response id
        self.modules = modules or {"7E0": 0x7E8, "7E1": 0x7E9, "7E2": 0x7EA, "7E7": 0x7EF}
        self.vin = vin
        # dtcs: request id -> "5902FF" payload (without header), or a negative hex
        self.dtcs = dtcs or {
            "7E0": "5902FF03000008",   # P0300 (confirmed) on the PCM
            "7E1": "5902FF",           # TCM answered: no codes
            "7E2": "7F1911",           # HCP refused the service
            "7E7": "5902FF",
        }
        self.dids = dids or {}
        self.refuse = refuse or set()
        self.refuse_filter = refuse_filter
        self.adapter_id = adapter_id
        # A per-module seed and whether a key is accepted (a test can make the
        # ECU reject it to exercise the "rejected, not unlocked" path).
        self.seeds = seeds or {}
        self.security_accept = security_accept
        # Modules not named here answer on whichever bus is selected.
        self.buses = buses or {}
        # Refuse writes and routines until a key was accepted in this session.
        self.require_unlock = require_unlock
        self.unlocked: set[str] = set()
        self.commands: list[str] = []
        self.seed_requests: list[tuple[str, str]] = []
        self.keys_sent: list[dict] = []
        self.writes: list[dict] = []
        self.routines: list[dict] = []
        self.header: str | None = None
        self.filter: str | None = None
        self.bus: str | None = None
        self.flow_control = False
        self.closed = False

    # -- helpers -----------------------------------------------------------
    def _present(self, header: str | None) -> bool:
        bus = self.bus or "can-c"  # what the adapter is on before any selection
        return header in self.modules and self.buses.get(header, bus) == bus

    def _response_id(self, header: str) -> str | None:
        if header in self.modules:
            return "%03X" % self.modules[header]
        try:
            return "%03X" % _profile_response_id(int(header, 16))
        except (ValueError, TypeError):
            return None  # unmapped (e.g. broadcast 7DF): no responder to speak for

    def _probe_response(self, header: str, command: str) -> list[str] | None:
        if not self._present(header):
            return ["NO DATA"]  # only the configured ECUs answer
        response = self._response_id(header)
        if response is None or header in self.refuse:
            return ["NO DATA"]
        if command == "1003":
            self.unlocked.discard(header)  # entering a session locks the module again
            return _isotp_lines(response, "5003003201F4")
        if command == "22F100":
            return _isotp_lines(response, "62F10000C6")
        if command == "22F190":
            return _isotp_lines(response, "62F190" + self.vin.encode("ascii").hex().upper())
        if command.startswith("22F1"):
            did = command[2:6]
            name = {"F186": "5003", "F187": "PART1234", "F188": "SW0001",
                    "F189": "1.0.2", "F18A": "SUP00C6", "F18C": "SER00042",
                    "F190": self.vin, "F191": "HW0007", "F100": "00C6"}.get(did)
            if name is None:
                return _isotp_lines(response, "7F2231")
            return _isotp_lines(response, "62" + did + name.encode("ascii").hex().upper())
        if command == "1902FF":
            payload = self.dtcs.get(header)
            if payload is None:
                return ["NO DATA"]
            if payload.startswith("7F"):
                return _isotp_lines(response, payload)
            # records are 4 bytes each after the availability mask
            return _isotp_lines(response, payload)
        return None

    def _custom_did(self, header: str, command: str) -> list[str] | None:
        if not self._present(header):
            return None
        table = self.dids.get(header)
        if not table:
            return None
        if command.startswith("22") and len(command) >= 6:
            did = int(command[2:6], 16)
            if did in table:
                response = self._response_id(header)
                if response is None:
                    return None
                return _isotp_lines(response, table[did])
        return None

    # -- transport ---------------------------------------------------------
    def cmd(self, command: str, wait: float | None = None) -> list[str]:
        command = command.strip().upper()
        self.commands.append(command)
        if command.startswith("ATSH"):
            self.header = command.split()[-1][-3:]
            return ["OK"]
        if command.startswith("ATCRA"):
            if self.refuse_filter:
                return ["?"]  # this adapter rejects the filter: caller must cope
            parts = command.split()
            self.filter = parts[-1][-3:] if len(parts) > 1 else None
            return ["OK"]
        if command == "ATAR":
            self.filter = None
            return ["OK"]
        if command.startswith("STP ") or command.startswith("ATTP"):
            token = command.split()[-1]
            self.bus = {"33": "can-c", "53": "can-ihs"}.get(token, self.bus)
            return ["OK"]
        if command.startswith("ATFC") or command.startswith("ATCFC"):
            self.flow_control = True
            return ["OK"]
        if command == "ATI":
            return [self.adapter_id]
        if command in ("NO DATA", "CAN ERROR"):
            return [command]
        if command.startswith("AT") or command.startswith("ST"):
            return ["OK"]
        if self.header is None:
            return ["NO DATA"]
        # -- guarded services (0x27 / 0x2E / 0x31) -------------------------
        if command.startswith("27") and len(command) >= 4 and self._present(self.header):
            response = self._response_id(self.header)
            if response is None:
                return ["NO DATA"]
            level = command[2:4]
            if len(command) == 4:
                self.seed_requests.append((self.header, level))
                seed = self.seeds.get(self.header, "A1B2C3D4")
                return _isotp_lines(response, "67" + level + seed)
            key = command[4:]
            self.keys_sent.append({"module": self.header, "level": level,
                                   "key": key, "bus": self.bus})
            if self.security_accept:
                self.unlocked.add(self.header)
                return _isotp_lines(response, "67" + level)
            return _isotp_lines(response, "7F2722")
        if self.require_unlock and command[:2] in ("2E", "31") \
                and self._present(self.header) and self.header not in self.unlocked:
            return _isotp_lines(self._response_id(self.header) or "", "7F%s33" % command[:2])
        if command.startswith("2E") and len(command) >= 6 and self._present(self.header):
            response = self._response_id(self.header)
            if response is None:
                return ["NO DATA"]
            did = command[2:6]
            self.writes.append({"module": self.header, "did": did,
                                "data": command[6:], "request": command,
                                "bus": self.bus})
            return _isotp_lines(response, "6E" + did)
        if command.startswith("31") and len(command) >= 8 and self._present(self.header):
            response = self._response_id(self.header)
            if response is None:
                return ["NO DATA"]
            sub, routine = command[2:4], command[4:8]
            self.routines.append({"module": self.header, "sub": sub,
                                  "routine": routine, "data": command[8:],
                                  "request": command, "bus": self.bus})
            return _isotp_lines(response, "71" + sub + routine)
        lines = self._probe_response(self.header, command)
        if lines is None:
            lines = self._custom_did(self.header, command)
        if lines is None:
            lines = ["NO DATA"]
        if self.filter is not None:
            expected = self._response_id(self.header)
            if expected is not None:
                lines = [line for line in lines if line.startswith(expected)]
        return lines

    def close(self) -> None:
        self.closed = True


class FakeOBD:
    """python-OBD lookalike for tests and demo mode."""

    def __init__(self, *, vin: str = FAKE_VIN, values: dict | None = None,
                 replies: dict[str, str] | None = None):
        self.vin = vin
        self.values = values or {}
        # Raw replies by request, for what is judged from the bytes (freeze frame).
        self.replies = {"020200": "4202000000", **(replies or {})}
        self.closed = False
        self._connected = True
        self._tick = 0
        self.supported_commands = [
            _FakeCommand("RPM", "010C", "Engine RPM"),
            _FakeCommand("SPEED", "010D", "Vehicle Speed"),
            _FakeCommand("COOLANT_TEMP", "0105", "Engine Coolant Temperature"),
            _FakeCommand("ENGINE_LOAD", "0104", "Calculated Engine Load"),
            _FakeCommand("THROTTLE_POS", "0111", "Throttle Position"),
            _FakeCommand("INTAKE_TEMP", "010F", "Intake Air Temperature"),
            _FakeCommand("MAF", "0110", "Mass Air Flow"),
            _FakeCommand("FUEL_LEVEL", "012F", "Fuel Level"),
            _FakeCommand("CONTROL_MODULE_VOLTAGE", "0142", "Control Module Voltage"),
            _FakeCommand("ELM_VOLTAGE", "ATRV", "Adapter Voltage"),
            # python-OBD seeds supported_commands with every base command, so a
            # mode-04 write is in there; the fake mirrors that so a regression is
            # caught rather than hidden.
            _FakeCommand("CLEAR_DTC", "04", "Clear DTCs and freeze frame (WRITE)"),
        ]
        self.queried: list[str] = []

    def port_name(self) -> str:
        return "/dev/cu.fake"

    def protocol_name(self) -> str:
        return "6"

    def status(self):
        return "Car connected" if self._connected else "Not connected"

    def is_connected(self) -> bool:
        return self._connected

    def query(self, command, force: bool = False):
        name = getattr(command, "name", str(command))
        self.queried.append(name)
        # A slow waveform so the demo's live chart is not a flat line.
        import math

        self._tick += 1
        phase = self._tick / 12.0
        table = {
            "RPM": _FakeQuantity(round(820 + 240 * math.sin(phase), 1), "rpm"),
            "SPEED": _FakeQuantity(round(max(0.0, 45 + 45 * math.sin(phase / 2)), 1), "km/h"),
            "COOLANT_TEMP": _FakeQuantity(round(88 + 5 * math.sin(phase / 6), 1), "degC"),
            "ENGINE_LOAD": _FakeQuantity(round(34 + 12 * math.sin(phase * 0.8), 1), "percent"),
            "THROTTLE_POS": _FakeQuantity(round(15 + 6 * math.sin(phase * 0.8), 1), "percent"),
            "INTAKE_TEMP": _FakeQuantity(round(25 + 2 * math.sin(phase / 8), 1), "degC"),
            "MAF": _FakeQuantity(round(3.4 + 0.9 * math.sin(phase), 2), "g/s"),
            "FUEL_LEVEL": _FakeQuantity(62.0, "percent"),
            "CONTROL_MODULE_VOLTAGE": _FakeQuantity(
                round(14.1 + 0.12 * math.sin(phase / 2), 2), "V"),
            "ELM_VOLTAGE": _FakeQuantity(12.4, "V"),
            "ELM_VERSION": "STN1170 v4.3.2",
            "VIN": self.vin,
            "GET_DTC": [("P0300", "Random/Multiple Cylinder Misfire Detected")],
            "GET_CURRENT_DTC": [],
            "GET_PERMANENT_DTC": [],
            "STATUS": FakeStatus(),
        }
        table.update(self.values)
        request = getattr(command, "command", b"")
        reply = self.replies.get(bytes(request).decode("ascii")) \
            if isinstance(request, bytes) else None
        return _FakeResp(None if reply else table.get(name), reply)

    def close(self) -> None:
        self.closed = True


class FakeStatus:
    """Shaped like python-OBD's ``Status``: scalar fields + monitor objects."""

    def __init__(self, mil: bool = False):
        self.ignition_type = "spark"
        self.MIL = mil
        self.DTC_count = 1
        self.misfire = _FakeMonitor(True, True)
        self.components = _FakeMonitor(True, False)
        self.fuel_system = _FakeMonitor(False, False)


class _FakeMonitor:
    def __init__(self, available: bool, complete: bool):
        self.available = available
        self.complete = complete


class FakeBackend:
    """A backend made of the fakes above; usable for tests and ``--demo``."""

    def __init__(self, adapter: FakeAdapter | None = None, conn: FakeOBD | None = None):
        self._adapter = adapter or FakeAdapter()
        self._conn = conn or FakeOBD(vin=self._adapter.vin)
        self._keeper = SessionKeeper(self._adapter)
        self.port = "/dev/cu.fake"
        self.attached = True
        self.generation = 0

    def _attach(self) -> None:
        if not self.attached:
            self.attached = True
            self.generation += 1
            self._adapter.closed = self._conn.closed = False
            self._keeper = SessionKeeper(self._adapter)

    def uds(self):
        self._attach()
        return self._keeper

    def obd(self):
        self._attach()
        return self._conn

    def configure(self, **changes) -> None:
        """Accept a connect request; there is no port to change."""

    def tick(self) -> float | None:
        return self._keeper.tick()

    def info(self) -> dict:
        self._attach()
        return self.cached_info()

    def cached_info(self) -> dict:
        if not self.attached:
            return {"port": self.port, "attached": False}
        return {"port": self.port, "attached": True, "status": "Car connected", "link": "car",
                "protocol": "6", "adapter": self._adapter.adapter_id,
                "voltage": {"value": 12.4, "unit": "V"}, "vin": self._adapter.vin}

    def close(self) -> None:
        if self.attached:
            self.attached = False
            self.generation += 1
        self._adapter.close()
        self._conn.close()
