"""One fake adapter and car for tests (not a test itself). Synthetic data only.

Three layers, use the highest that covers what you test:

* :class:`FakeElm` has ``cmd()``, for anything that takes an adapter. It honours the
  selected bus, header and receive filter: a reply the real adapter would hide is
  hidden here too, so forgetting to address a module fails the test.
* :class:`FakeSerial` is a serial port with a clock, for ``elm.py`` timing.
* :func:`serve_pty` puts a :class:`FakeElm` behind a real pseudo-terminal, so the
  CLI, python-OBD and pyserial run unchanged against it.

::

    elm = FakeElm([FakeModule("744", dtcs=[("B0001", 0x00, 0x09)])])
    elm.cmd("STP 33"); address_module(elm, "744"); read_dtcs(elm)
"""

from __future__ import annotations

import os
import threading

FAKE_VIN = "1C4TESTPAC1F1CA21"  # not a real vehicle; starts and ends with stripped chars
_BUS = {"33": "can-c", "53": "can-ihs"}


def frames(header: str, payload_hex: str) -> list[str]:
    """ISO-TP frames for a payload, as spaced adapter lines."""
    data = bytes.fromhex(payload_hex)
    if len(data) <= 7:
        chunks = [bytes([len(data)]) + data]
    else:
        chunks = [bytes([0x10 | len(data) >> 8, len(data) & 0xFF]) + data[:6]]
        for index, start in enumerate(range(6, len(data), 7), 1):
            chunks.append((bytes([0x20 | index & 0x0F]) + data[start:start + 7]).ljust(8, b"\0"))
    return [f"{header} {chunk.hex(' ').upper()}" for chunk in chunks]


def dtc_hex(code: str) -> str:
    return "%04X" % ("PCBU".index(code[0]) << 14 | int(code[1:], 16))


class FakeModule:
    """One control unit. ``dtcs`` are ``(code, failure type, status byte)``.

    ``replies`` maps an exact request (``"22F190"``) to a payload, a list of lines
    sent as they are, or None for silence; it wins over everything else. ``s3``
    seconds without a request end the session, which also locks the module.
    """

    def __init__(self, request, *, response=None, bus="can-c", dtcs=(), dids=None,
                 replies=None, needs_session=False, seed="1234", key="ABCD", s3=5.0):
        self.request = int(str(request), 16)
        if response is None:
            obd_block = 0x7E0 <= self.request <= 0x7E7
            response = "%03X" % (self.request + 8 if obd_block else self.request - 0x280)
        self.response = response
        self.bus = bus
        self.dtcs = list(dtcs)
        self.dids = {0xF190: FAKE_VIN.encode().hex(), **(dids or {})}
        self.replies = dict(replies or {})
        self.needs_session = needs_session
        self.seed, self.key, self.s3 = seed, key, s3
        self.session_until = 0.0
        self.seed_sent = self.unlocked = False
        self.received: list[str] = []
        self.written: dict[int, str] = {}

    def answer(self, request: str, now: float):
        self.received.append(request)
        if now >= self.session_until:
            self.session_until, self.unlocked, self.seed_sent = 0.0, False, False
        in_session = self.session_until > 0
        if in_session:
            self.session_until = now + self.s3
        if request in self.replies:
            return self.replies[request]
        service, sub = request[:2], request[2:4]
        if service == "10":
            self.unlocked = self.seed_sent = False
            self.session_until = now + self.s3 if sub == "03" else 0.0
            return "50" + sub + "003201F4"
        if service == "3E":
            return None if sub == "80" else "7E00"
        if service == "19":
            return "5902FF" + "".join(dtc_hex(code) + "%02X%02X" % (failure, status)
                                      for code, failure, status in self.dtcs)
        if service == "22":
            if self.needs_session and not in_session:
                return "7F227F"
            data = self.dids.get(int(request[2:6], 16))
            return "7F2231" if data is None else "62" + request[2:6] + data
        if service == "27":
            if not in_session:
                return "7F277F"
            if int(sub, 16) % 2:
                self.seed_sent = True
                return "67" + sub + ("0" * len(self.seed) if self.unlocked else self.seed)
            if not self.seed_sent:
                return "7F2724"
            self.seed_sent = False
            self.unlocked = request[4:] == self.key
            return "67" + sub if self.unlocked else "7F2735"
        if service in ("2E", "31"):
            if not self.unlocked:
                return "7F" + service + "33"
            if service == "2E":
                self.written[int(request[2:6], 16)] = request[6:]
                return "6E" + request[2:6]
            return "71" + request[2:8]
        return "7F" + service + "11"


class FakeCar:
    """Generic OBD-II behaviour of the engine controller at 7E0."""

    def __init__(self, *, vin=FAKE_VIN, stored=(), pending=(), permanent=(), mil=False,
                 obd=None):
        def codes(positive, items):
            return None if items is None else \
                positive + "%02X" % len(items) + "".join(map(dtc_hex, items))

        self.obd = {
            "0100": "4100BE3FA813", "0120": "412080000001", "0140": "414040000000",
            "0101": "4101%02X076100" % ((0x80 if mil else 0) | len(stored or ())),
            "0105": "41057B", "010C": "410C1AF8", "010D": "410D00", "0111": "411133",
            "0142": "41423138",
            "020200": "420200" + (dtc_hex(stored[0]) if stored else "0000"),
            "020C00": "420C001AF8", "020500": "4205007B",
            "03": codes("43", stored), "07": codes("47", pending),
            "0A": codes("4A", permanent), "04": "44",
            "0902": None if vin is None else "490201" + vin.encode().hex(),
            **(obd or {}),
        }  # a value of None is silence


class FakeElm:
    """The adapter. ``sent`` lists every command, ``bus_log`` what reached a module.

    ``fail_after`` unplugs it after that many commands; ``reject`` is a set of
    command prefixes answered with ``?``.
    """

    def __init__(self, modules=(), car: FakeCar | None = None, *, clock=None, reject=(),
                 fail_after: int | None = None):
        self.modules = list(modules)
        self.car = car
        self.clock = clock or (lambda: 0.0)
        self.reject = tuple(reject)
        self.fail_after = fail_after
        self.sent: list[str] = []
        self.bus_log: list[tuple[str, str]] = []
        self.closed = False
        self._reset()

    def _reset(self):
        self.bus, self.header, self.filter = "can-c", 0x7DF, None

    def cmd(self, command: str, wait: float | None = None) -> list[str]:
        from pacifica_obd.elm import Elm327Error

        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise Elm327Error("serial write failed: device disconnected")
        self.sent.append(command)
        return self.reply(command)

    def reply(self, command: str) -> list[str]:
        text = command.upper().replace(" ", "")
        if self.reject and text.startswith(self.reject):
            return ["?"]
        if text.startswith(("AT", "ST")):
            return self._setting(text)
        return self._request(text)

    def _setting(self, text: str) -> list[str]:
        fixed = {"ATI": "ELM327 v1.4b", "STI": "STN1170 v4.3.2", "ATRV": "12.4V",
                 "ATDPN": "A6", "STPRS": "AUTO, CAN", "STPR": "0"}
        if text in fixed:
            return [fixed[text]]
        if text in ("ATZ", "ATWS"):
            self._reset()
            return [fixed["ATI"]]
        try:
            if text.startswith("ATSH"):
                self.header = int(text[4:], 16)
            elif text == "ATAR" or text == "ATCRA":
                self.filter = None
            elif text.startswith("ATCRA"):
                self.filter = "%03X" % int(text[5:], 16)
        except ValueError:
            return ["?"]
        if text.startswith("STP") and text[3:].isdigit():
            self.bus = _BUS.get(text[3:], "other")
        elif text.startswith("ATTP"):
            self.bus = "can-c"
        return ["OK"]

    def _request(self, text: str) -> list[str]:
        if len(text) % 2:
            text = text[:-1]  # python-OBD appends the expected frame count
        lines: list[str] = []
        if self.car and self.header in (0x7DF, 0x7E0) and self.bus == "can-c":
            payload = self.car.obd.get(text)
            if payload:
                return self._visible("7E8", payload)
            if text[:2] < "10":
                return ["NO DATA"]
        for module in self.modules:
            if module.bus != self.bus or self.header not in (module.request, 0x7DF):
                continue
            self.bus_log.append(("%03X" % module.request, text))
            payload = module.answer(text, self.clock())
            if payload is not None:
                lines += self._visible(module.response, payload)
        return lines or ["NO DATA"]

    def _visible(self, response: str, payload) -> list[str]:
        """Drop what the real adapter would: without ATCRA only +8 is accepted."""
        accepted = self.filter or ("%03X" % (self.header + 8) if self.header != 0x7DF else None)
        if accepted != response and not (accepted is None and 0x7E8 <= int(response, 16) <= 0x7EF):
            return []
        return list(payload) if isinstance(payload, list) else frames(response, payload)

    def close(self) -> None:
        self.closed = True


class FakeClock:
    """A clock tests can move; also usable as ``time.sleep``."""

    def __init__(self, now: float = 100.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSerial:
    """A serial port whose bytes arrive at set times on a :class:`FakeClock`.

    ``script`` maps a command to ``[(delay, text), …]``; the last text should end
    with ``>``. Reproduces the two ELM behaviours that lose or repeat commands: a
    byte received while busy interrupts (``STOPPED``), and a bare carriage return
    when idle repeats the last command.
    """

    def __init__(self, clock: FakeClock, script: dict[str, list[tuple[float, str]]]):
        self.clock, self.script = clock, script
        self.executed: list[str] = []
        self._due: list[tuple[float, bytes]] = []
        self._line = b""
        self._last = "ATI"
        self.timeout = 0.1

    def write(self, data: bytes) -> int:
        if self._due:  # busy: any character interrupts, and is itself swallowed
            self._due = [(self.clock.now + 0.01, b"STOPPED\r\r>")]
            return len(data)
        self._line += data
        while b"\r" in self._line:
            line, self._line = self._line.split(b"\r", 1)
            command = line.decode("ascii").replace(" ", "").upper() or self._last
            self._last = command
            self.executed.append(command)
            at = self.clock.now
            for delay, text in self.script.get(command, [(0.01, "OK\r\r>")]):
                at += delay
                self._due.append((at, text.encode("ascii")))
        return len(data)

    def read(self, _size: int = 1) -> bytes:
        limit = self.clock.now + self.timeout
        if self._due and self._due[0][0] <= limit:
            at, data = self._due.pop(0)
            self.clock.now = max(self.clock.now, at)
            return data
        self.clock.now = limit
        return b""

    @property
    def in_waiting(self) -> int:
        return sum(len(data) for at, data in self._due if at <= self.clock.now)

    def flush(self) -> None: ...

    def reset_input_buffer(self) -> None:
        self._due = [item for item in self._due if item[0] > self.clock.now]

    def close(self) -> None: ...


def serve_pty(elm: FakeElm, *, drop_after_reset: bool = False):
    """Serve ``elm`` on a pseudo-terminal: returns ``(port path, stop())``.

    With ``drop_after_reset`` what arrived while it was resetting is lost, not queued.
    """
    import pty
    import select
    import tty

    master, slave = pty.openpty()
    tty.setraw(master)
    tty.setraw(slave)
    stopping = threading.Event()

    def run() -> None:
        buffer, last = b"", "ATI"
        while not stopping.is_set():
            if not select.select([master], [], [], 0.05)[0]:
                continue
            try:
                buffer += os.read(master, 1024)
            except OSError:
                continue
            while b"\r" in buffer:
                line, buffer = buffer.split(b"\r", 1)
                last = line.decode("latin-1").strip() or last
                elm.sent.append(last)
                answer = "\r".join(elm.reply(last)) + "\r\r>"
                if drop_after_reset and last.upper() == "ATZ":
                    buffer = b""
                    while select.select([master], [], [], 0)[0]:
                        os.read(master, 1024)
                os.write(master, answer.encode())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join(timeout=2)
        os.close(master)
        os.close(slave)

    return os.ttyname(slave), stop
