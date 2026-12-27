"""Minimal raw ELM327 / STN11xx transport over a serial port.

This deliberately bypasses python-OBD: it talks to the adapter at the command
level so we can issue arbitrary AT/ST commands and raw OBD/UDS requests
(e.g. ``ATSH 7E0`` + ``22F190``). It is the foundation for manufacturer-specific
(UDS) work described in docs/enhanced-diagnostics.md.

Timing: a reply ends with the adapter's ``>`` prompt, not after a fixed time. The
``wait`` of :meth:`Elm327.cmd` is how long to wait for the *next* byte, so a long
multi-frame reply is read in full, and a module that says "still working" (NRC
0x78) gets several seconds more. If the prompt never comes, the adapter is brought
back to its prompt before the next command is sent: it would otherwise treat that
command as an interrupt and drop it, leaving (for example) the previous module
addressed.
"""

from __future__ import annotations

import errno
import re
import time

import serial

try:
    from termios import error as _TermiosError
except ImportError:  # Windows
    class _TermiosError(Exception):
        """Never raised: there is no termios here."""

#: What a port that fails or is unplugged can raise. pyserial lets ``termios.error``
#: through from flush and reset, and that is not an OSError.
_PORT_ERRORS = (serial.SerialException, OSError, _TermiosError)

#: Absolute limit on one reply: a full 4095-byte ISO-TP message is ~600 frames.
MAX_REPLY_S = 15.0
#: ISO 14229 P2*: how long a module may take after each "response pending".
PENDING_WAIT_S = 5.0
#: Absolute limit when the module keeps answering "response pending".
MAX_PENDING_S = 30.0
#: How long the adapter gets to return to its prompt after an interrupted reply.
RESYNC_WAIT_S = 1.0
#: How long an adapter may take to come back from a reset.
RESET_WAIT_S = 2.0

_PENDING_LINE = re.compile(r"(?:[0-9A-F]{3}|[0-9A-F]{8})037F[0-9A-F]{2}78(?:[0-9A-F]{2})*")


class Elm327Error(RuntimeError):
    pass


class OutcomeUnknown(Elm327Error):
    """The adapter was lost during a state-changing request: it may have been carried out."""


def _still_pending(buf: bytes) -> bool:
    """True if the last complete line received is a ``7F <service> 78`` reply."""
    text = buf.decode("ascii", errors="replace").upper().replace("\n", "\r")
    lines = [line for line in text.split("\r")[:-1] if line.strip()]
    return bool(lines and _PENDING_LINE.fullmatch(lines[-1].replace(" ", "")))


class Elm327:
    """A thin, synchronous ELM327/STN command channel.

    Responses are configured with spaces ON (``ATS1``) so the header and data
    bytes are unambiguously separable by callers.
    """

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 2.0, init: bool = True):
        self.port = port
        self.timeout = timeout
        #: False when the last reply ended without a prompt (it may be cut short).
        self.last_complete = True
        try:
            self.ser = serial.Serial(port, baudrate=baudrate, timeout=0.1, write_timeout=2.0)
        except (*_PORT_ERRORS, ValueError) as exc:  # noqa: TRY003
            raise Elm327Error(f"cannot open {port}: {exc}") from exc
        if init:
            try:
                self._init()
            except Exception:
                # never leak an open port if initialization fails
                self.close()
                raise

    # -- low level ---------------------------------------------------------
    def _init(self) -> None:
        try:
            self.cmd("ATZ", wait=2.0)       # reset
            echo = self._echo_off()
            self.cmd("ATL0")                # linefeeds off
            spaces = self.cmd("ATS1")       # spaces ON -> "7E8 06 50 03 ..." is parseable
        except Elm327Error as exc:
            raise Elm327Error(f"no ELM327 adapter answered on {self.port} ({exc})") from exc
        if not all(any("OK" in line.upper() for line in reply) for reply in (echo, spaces)):
            # Some other serial device: every later read would look like a silent car.
            raise Elm327Error(f"no ELM327 adapter answered on {self.port}")

    def _echo_off(self) -> list[str]:
        """Turn echo off, and line up commands with replies first if need be.

        python-OBD resets the adapter as it closes and does not wait for the answer. That
        late banner can pass for the reply to our own reset, and then every reply is one
        behind. "OK" proves they match; without it, read on to the next prompt and ask again.
        """
        reply = self.cmd("ATE0")
        for _ in range(2):
            if any("OK" in line.upper() for line in reply):
                break
            self._drain_to_prompt(RESET_WAIT_S)
            reply = self.cmd("ATE0")
        return reply

    def _drain(self) -> None:
        """Wait until the bytes left the port; a signal (Ctrl-C) only restarts the wait."""
        while True:
            try:
                return self.ser.flush()
            except _TermiosError as exc:
                if exc.args[:1] != (errno.EINTR,):
                    raise

    def _write(self, data: bytes) -> None:
        try:
            self.ser.write(data)
            self._drain()
        except _PORT_ERRORS as exc:
            raise Elm327Error(f"serial write failed: {exc}") from exc

    def _read(self) -> bytes:
        try:
            # Not read(256): that waits out the port timeout after every short reply,
            # 0.1 s on each of a scan's ~2,000 commands.
            return self.ser.read(self.ser.in_waiting or 1)
        except _PORT_ERRORS as exc:
            raise Elm327Error(f"serial read failed: {exc}") from exc

    def _drain_to_prompt(self, limit: float) -> bytes | None:
        """Read until the prompt; None if it did not come within `limit` seconds."""
        deadline = time.monotonic() + limit
        buf = bytearray()
        while time.monotonic() < deadline:
            buf += self._read()
            if b">" in buf:
                return bytes(buf)
        return None

    def _resync(self) -> bytes:
        """Bring an adapter that is still busy back to its prompt.

        Any character interrupts a request in progress. A bare carriage return
        must not be used: on an idle adapter it *repeats the previous command*,
        which could send a write twice. A space is ignored when idle.
        """
        self._write(b" ")
        tail = self._drain_to_prompt(RESYNC_WAIT_S)
        if tail is not None:
            return tail
        # It was idle already (the prompt was lost); prove it with a harmless read.
        self._write(b"ATI\r")
        if self._drain_to_prompt(RESYNC_WAIT_S) is None:
            raise Elm327Error("the adapter stopped responding")
        return b""

    def cmd(self, command: str, wait: float | None = None) -> list[str]:
        """Send one command and return its response lines (prompt stripped).

        ``wait`` is the longest silence to accept (default: the port timeout). The
        command is sent exactly once; nothing here ever repeats it.
        """
        command = command.strip()
        if not command or not command.isascii() or not command.isprintable():
            # An empty line repeats the last command; a control character would
            # smuggle in a second one.
            raise ValueError(f"not a single adapter command: {command!r}")
        try:
            self.ser.reset_input_buffer()
        except _PORT_ERRORS as exc:
            raise Elm327Error(f"serial write failed: {exc}") from exc
        self._write((command + "\r").encode("ascii"))

        silence = wait if wait is not None else self.timeout
        started = time.monotonic()
        deadline = started + silence
        limit = started + max(silence, MAX_REPLY_S)
        buf = bytearray()
        while b">" not in buf and time.monotonic() < min(deadline, limit):
            chunk = self._read()
            if not chunk:
                continue
            buf += chunk
            now = time.monotonic()
            deadline = max(deadline, now + silence)
            if _still_pending(bytes(buf)):
                limit = started + max(silence, MAX_PENDING_S)
                deadline = max(deadline, now + PENDING_WAIT_S)

        self.last_complete = b">" in buf
        if not self.last_complete:
            buf += self._resync()

        text = bytes(buf).decode("ascii", errors="replace")
        text = text.split(">")[0]  # drop the prompt and anything after it

        lines: list[str] = []
        for raw in text.replace("\r", "\n").split("\n"):
            line = raw.strip().lstrip(">").strip()
            if not line:
                continue
            if line.upper() == command.upper():  # drop echo if it slipped through
                continue
            if not self.last_complete and line.upper() == "STOPPED":
                continue  # our own interrupt, not something the vehicle said
            lines.append(line)
        return lines

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "Elm327":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
