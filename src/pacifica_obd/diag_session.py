"""Keep one diagnostic session alive so an unlock can be followed by a write.

By ISO 14229, entering a session (``10 03``) locks the module again, and a session
nobody talks to ends after about five seconds (S3). So "unlock, then write" only
works if the session opened for the seed is the one the key and the write use.
:class:`SessionKeeper` wraps the adapter to make that happen: it knows which module
is in session, skips a needless ``10 03``, and sends TesterPresent (``3E 80``) while a
seed is being reviewed or an unlock is in use, for a limited time.

**Experimental:** this follows the standard and synthetic tests. It has not been
verified on a vehicle, and the Security Gateway may refuse all of it anyway.

Everything sent to the adapter must go through the keeper, or it cannot know that
another command ended the session. No printing here; the clock is injectable.
"""

from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from pacifica_obd.adapter import (
    AdapterError,
    address_module,
    configure_bus,
    reset_flow_control,
)
from pacifica_obd.elm import Elm327Error
from pacifica_obd.security import SecurityLeaseStore, normalize_module
from pacifica_obd.uds import (
    BUS_PROTOCOL,
    compute_key,
    parse_uds_frame,
    read_wait,
    request_seed,
    send_security_key,
)

#: ISO 14229 S3: the module leaves the session after this much silence.
S3_TIMEOUT_S = 5.0
#: Treat a session as over a little early rather than trust one that just lapsed.
S3_MARGIN_S = 1.0
KEEPALIVE_INTERVAL_S = 2.0
#: How long a reviewed seed or an unlock is kept alive before it is left to lapse.
HOLD_LIMIT_S = 60.0

UNLOCK_NOTICE = ("Experimental: unlock-then-write follows the UDS standard but has not been "
                 "verified on a vehicle.")

_BUS_BY_PRESET = {str(preset): bus for bus, preset in BUS_PROTOCOL.items()}
_HEX = re.compile(r"[0-9A-F]{2,}")


def _silent(lines) -> bool:
    """True for no reply at all. ``CAN ERROR`` and the like mean it was not delivered."""
    return all(line.strip().upper() in ("", "NO DATA") for line in lines or [])


def _stopped(cancel) -> bool:
    return cancel is not None and cancel.is_set()


class SessionLapsed(AdapterError):
    """The session a held seed belongs to has ended; nothing was sent."""


@dataclass
class _Active:
    bus: str
    request_id: str
    response_id: str
    last: float
    hold_until: float | None = None
    unlocked_level: int | None = None
    unlock_until: float = 0.0


@dataclass(frozen=True)
class Session:
    """What :meth:`SessionKeeper.open` found: who answers, and in what state."""

    bus: str
    request_id: str
    response_id: str
    reused: bool
    unlocked_level: int | None


class SessionKeeper:
    """An adapter wrapper that remembers which module is in an extended session.

    Use it wherever an adapter is expected (it has ``cmd``). One keeper per open
    connection; drop it when the port closes.
    """

    def __init__(self, elm, *, clock=time.monotonic, hold_limit_s: float = HOLD_LIMIT_S):
        self._elm = elm
        self._clock = clock
        self.hold_limit_s = hold_limit_s
        self._lock = threading.RLock()
        self._bus: str | None = None
        self._header: str | None = None
        self._active: _Active | None = None

    @classmethod
    def wrap(cls, elm, **kwargs) -> "SessionKeeper":
        return elm if isinstance(elm, cls) else cls(elm, **kwargs)

    def __getattr__(self, name):
        return getattr(self._elm, name)

    # -- transport -----------------------------------------------------------
    def cmd(self, command: str, wait: float | None = None) -> list[str]:
        with self._lock:
            try:
                lines = self._elm.cmd(command, wait=wait)
            except Exception:
                self._active = None  # unknown state: never assume it is still open
                raise
            self._observe(command.upper().replace(" ", ""), lines)
            return lines

    def _observe(self, command: str, lines) -> None:
        if command.startswith("ATSH"):
            self._header = command[4:]
        elif command.startswith("STP") and command[3:].isdigit():
            self._bus, self._header = _BUS_BY_PRESET.get(command[3:]), None
        elif command.startswith(("ATTP", "ATSP", "ATZ", "ATWS", "ATD")) \
                and not command.startswith("ATDP"):
            self._bus = self._header = None
        elif _HEX.fullmatch(command):
            self._observe_request(command, lines)

    def _observe_request(self, command: str, lines) -> None:
        header, uds = parse_uds_frame(lines)
        active = self._active
        ours = active is not None and (active.bus, active.request_id) == (self._bus, self._header)
        if command[:2] in ("10", "11"):
            if ours or self._header == "7DF":
                self._active = active = None  # entering any session, or a reset, relocks
            if command[:4] == "1003" and header and uds.startswith("5003") \
                    and self._bus and self._header:
                self._active = _Active(self._bus, self._header, header, self._clock())
            return
        if not ours:
            return
        if uds and uds.startswith("7F") and uds[4:6] in ("7E", "7F"):
            self._active = None  # "not supported in this session": it already ended
        elif uds or (command == "3E80" and _silent(lines)):
            active.last = self._clock()

    # -- sessions --------------------------------------------------------------
    def _current(self, bus: str, request_id: str) -> _Active | None:
        active = self._active
        if active is None or (active.bus, active.request_id) != (bus, request_id):
            return None
        if self._clock() - active.last >= S3_TIMEOUT_S - S3_MARGIN_S:
            self._active = None
            return None
        if active.unlocked_level is not None and self._clock() >= active.unlock_until:
            # Other traffic can keep the session itself alive for ever. Not reusing it
            # makes the next access send 10 03, which locks the module again.
            self._active = None
            return None
        return active

    def in_session(self, bus: str, module) -> bool:
        with self._lock:
            return self._current(bus, normalize_module(module)) is not None

    def unlocked_level(self, bus: str, module) -> int | None:
        """The level this app unlocked on that module, if the session still stands."""
        with self._lock:
            active = self._current(bus, normalize_module(module))
            return active.unlocked_level if active else None

    def open(self, bus: str, module, *, timeout_ms: int = 100,
             require_active: bool = False) -> Session:
        """Address a module and make sure it is in an extended session.

        Stricter than a read on purpose, because writes follow: the module must have
        a known response address (a broadcast cannot prove who answered) and must
        itself answer ``50 03``. An already open session is reused, since a second
        ``10 03`` would lock the module. ``require_active`` raises
        :class:`SessionLapsed` instead of opening a new one: a seed is worthless
        outside the session that issued it.
        """
        if bus not in BUS_PROTOCOL:
            raise ValueError(f"unknown bus: {bus!r}")
        rid = normalize_module(module)
        with self._lock:
            # Always re-aim, even when reusing: a write must not depend on what
            # some earlier command left selected.
            configure_bus(self, bus, timeout_ms)
            reset_flow_control(self)
            expected = address_module(self, rid)
            if expected is None:
                raise AdapterError(f"module {rid} has no known response address; refusing")
            active = self._current(bus, rid)
            if active is not None:
                return Session(bus, rid, expected, True, active.unlocked_level)
            if require_active:
                raise SessionLapsed(
                    f"the diagnostic session on module {rid} ended before the key was sent; "
                    "nothing was sent. Request a new seed to try again.")
            header, uds = parse_uds_frame(self.cmd("1003", wait=read_wait(timeout_ms)),
                                          prefer_header=expected)
            if header is None or not uds.startswith("5003"):
                raise AdapterError(f"module {rid} did not enter an extended session; refusing")
            if header != expected:
                self._active = None
                raise AdapterError(
                    f"module {rid} answered from {header}, expected {expected}; refusing")
            return Session(bus, rid, expected, False, None)

    def mark_unlocked(self, level: int) -> None:
        with self._lock:
            if self._active is not None:
                self._active.unlocked_level = int(level)
                self._active.unlock_until = self._clock() + self.hold_limit_s

    def close_session(self) -> None:
        """Forget the session and stop keeping it alive (it then lapses by itself)."""
        with self._lock:
            self._active = None

    # -- keeping it alive --------------------------------------------------------
    def hold(self, limit_s: float | None = None) -> None:
        """Keep the current session alive through :meth:`tick`, for a limited time.

        An unlock ends at the same moment, even if other requests keep the session open.
        """
        with self._lock:
            if self._active is not None:
                self._active.hold_until = self._active.unlock_until = self._clock() + (
                    self.hold_limit_s if limit_s is None else limit_s)

    def hold_remaining(self) -> float:
        """Seconds until the held session is left to lapse (0 when none is held)."""
        with self._lock:
            active = self._active
            if active is None or active.hold_until is None:
                return 0.0
            return max(0.0, active.hold_until - self._clock())

    def tick(self) -> float | None:
        """Send TesterPresent if one is due; return seconds until the next call.

        Call it from the thread that owns the adapter whenever it is idle. Returns
        None when nothing is held any more.
        """
        with self._lock:
            active = self._active
            if active is None or active.hold_until is None:
                return None
            now = self._clock()
            aimed = (self._bus, self._header) == (active.bus, active.request_id)
            if now >= active.hold_until or not aimed \
                    or self._current(active.bus, active.request_id) is None:
                active.hold_until = None
                return None
            due = active.last + KEEPALIVE_INTERVAL_S - now
            if due > 0:
                return due
            self.cmd("3E80", wait=read_wait())  # 80 = the module need not answer
            return KEEPALIVE_INTERVAL_S

    @contextmanager
    def keep_alive(self):
        """Tick in the background while this thread waits for a person to type.

        For the CLI's typed confirmation. The adapter still has one user at a time:
        the lock in :meth:`cmd` covers the overlap at the end of the block.
        """
        stop = threading.Event()

        def run() -> None:
            try:
                delay = self.tick()
                while delay is not None and not stop.wait(delay):
                    delay = self.tick()
            except (AdapterError, Elm327Error):
                pass  # the next command in the calling thread reports it

        thread = threading.Thread(target=run, name="pacifica-keepalive", daemon=True)
        thread.start()
        try:
            yield self
        finally:
            stop.set()
            thread.join(timeout=2.0)


# --------------------------------------------------------------------------- #
# held-seed unlock: one seed, reviewed, then the key against that same seed
# --------------------------------------------------------------------------- #
def prepare_unlock(keeper: SessionKeeper, leases: SecurityLeaseStore, *, bus: str, module,
                   level: int, provider, generation: str = "", timeout_ms: int = 100,
                   cancel=None) -> dict:
    """Read **one** seed, compute the key and hold both for review. Sends no key.

    ``status`` is ``preview`` (``token``, ``seed``, ``key`` and ``request`` are set),
    ``already_unlocked``, or why there is no key to send. The session is then kept
    alive by :meth:`SessionKeeper.tick`; pass ``token`` to :func:`confirm_unlock`.
    ``cancel`` set before the seed was asked for gives ``cancelled``.
    """
    epoch = leases.reserve(module, level, bus)
    session = keeper.open(bus, module, timeout_ms=timeout_ms)
    if _stopped(cancel):  # some modules count every seed request as an attempt
        return {"module": session.request_id, "bus": bus, "level": int(level), "seed": None,
                "key": None, "request": None, "token": None, "sent": False, "unlocked": False,
                "status": "cancelled", "reason": "stopped before a seed was requested"}
    seed = request_seed(keeper, level, wait=read_wait(timeout_ms),
                        expect_header=session.response_id)
    result = {**seed, "module": session.request_id, "bus": bus, "key": None,
              "request": None, "token": None, "sent": False}
    if seed["unlocked"]:
        keeper.mark_unlocked(level)
        keeper.hold()
        return result
    if seed["status"] != "ok":
        return result
    computed = compute_key(provider, level, seed["seed"])
    if computed["status"] != "ok":
        return {**result, "status": computed["status"], "reason": computed["error"]}
    lease = leases.issue(module, level, seed["seed"], bus=bus, generation=generation,
                         key_hex=computed["key_hex"], epoch=epoch)
    keeper.hold()
    return {**result, "status": "preview", "key": computed["key_hex"], "token": lease.token,
            "request": "27%02X%s" % (level + 1, computed["key_hex"]), "ttl_s": lease.ttl_s}


def confirm_unlock(keeper: SessionKeeper, leases: SecurityLeaseStore, token: str, *, bus: str,
                   module, level: int, generation: str = "", timeout_ms: int = 100,
                   strict_seed_reread: bool = False, cancel=None) -> dict:
    """Send the reviewed key once, in the session that issued its seed.

    Never asks for a second seed unless ``strict_seed_reread`` is set, and never
    re-enters the session. ``status`` is ``unlocked``, ``rejected`` (see ``nrc``),
    ``pending``, another :mod:`pacifica_obd.uds` status, or a lease refusal
    (``expired``, ``consumed``, ``session_lapsed``, …) with ``sent`` False. ``cancel``
    is checked just before the key goes out, so a Stop during the setup still counts.
    """
    def refused(status: str, reason: str) -> dict:
        return {"module": normalize_module(module), "bus": bus, "level": int(level),
                "status": status, "reason": reason, "sent": False, "unlocked": False}

    stopped = "stopped before the key was sent; nothing was sent"
    target = {"module": module, "level": level, "bus": bus, "generation": generation}
    try:
        session = keeper.open(bus, module, timeout_ms=timeout_ms, require_active=True)
    except SessionLapsed as exc:
        return refused("session_lapsed", str(exc))
    if _stopped(cancel):
        return refused("cancelled", stopped)
    wait = read_wait(timeout_ms)
    decision = leases.consume(
        token, **target, strict_seed_reread=strict_seed_reread,
        read_seed=lambda: request_seed(keeper, level, wait=wait,
                                       expect_header=session.response_id)["seed"])
    if decision:
        # Checked again at the last moment: the lease can expire in between.
        decision = leases.authorize(token, **target)
    if not decision:
        return refused(decision.status, decision.reason)
    if _stopped(cancel):  # the strict re-read above can take a while
        return refused("cancelled", stopped)
    result = send_security_key(keeper, level, decision.lease.key_hex, wait=wait,
                               expect_header=session.response_id)
    if result["unlocked"]:
        keeper.mark_unlocked(level)
        keeper.hold()
    return {**result, "module": session.request_id, "bus": bus,
            "sent": result["status"] != "not_sent"}
