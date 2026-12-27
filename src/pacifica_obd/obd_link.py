"""python-OBD's query interface over a raw adapter that is already open.

:mod:`obd_generic` reads through a python-OBD connection, which wants to own the serial
port. A front end that keeps one :class:`elm.Elm327` open (the TUI) uses this instead, so
there is a single set of generic reads and decoders and the port never changes hands.
No printing here.
"""

from __future__ import annotations

from obd.protocols import ISO_15765_4_11bit_500k
from obd.protocols.protocol import Message

from pacifica_obd.adapter import address_module, configure_bus, reset_flow_control
from pacifica_obd.obd_guard import command_text
from pacifica_obd.uds import read_wait

#: Generic OBD-II is only served on the powertrain bus.
OBD_BUS = "can-c"
#: The functional address: every emissions module answers, as with python-OBD itself.
OBD_BROADCAST = 0x7DF


class CanProtocol(ISO_15765_4_11bit_500k):
    """python-OBD's 11-bit CAN parser, without its two ways of losing a module's answer.

    It drops the whole reply when a module first says "still working" (NRC 78), and
    drops a damaged reply without a word, so another module's "no codes" looks like the
    car's. Here the pending notice is skipped, and what could not be put together is
    kept as an unparsed message, like the ones python-OBD makes of ``NO DATA``.
    """

    def __init__(self, lines_0100):
        self._damaged: list[Message] = []
        super().__init__(lines_0100)

    def __call__(self, lines):
        self._damaged = []
        return super().__call__(lines) + self._damaged

    def parse_message(self, message) -> bool:
        final = [frame for frame in message.frames
                 if not (frame.data[:2] == b"\x03\x7f" and frame.data[3:4] == b"\x78")]
        message.frames = final or message.frames
        try:
            if super().parse_message(message):
                return True
        except IndexError:  # a one-byte reply to mode 03
            pass
        self._damaged.append(Message(message.frames))
        return False


class ElmObd:
    """The part of ``obd.OBD`` that :mod:`obd_generic` uses.

    Build one per operation: it aims the adapter at the car and asks which PIDs exist,
    so an ignition that was turned on since the last one is noticed. Adapter failures
    raise, they are never an empty reply.
    """

    def __init__(self, elm, *, port: str | None = None, timeout_ms: int = 100):
        import obd

        self._elm = elm
        self._port = port
        self._wait = read_wait(timeout_ms)
        configure_bus(elm, OBD_BUS, timeout_ms)
        reset_flow_control(elm)
        address_module(elm, OBD_BROADCAST)
        first = elm.cmd("0100", wait=self._wait)
        self._parse = CanProtocol(first)
        self.supported_commands: set = set()
        for base, getter in enumerate((obd.commands.PIDS_A, obd.commands.PIDS_B,
                                       obd.commands.PIDS_C)):
            response = getter(self._parse(first)) if base == 0 else self.query(getter)
            if response.is_null():
                break
            found = [base * 0x20 + i + 1 for i, bit in enumerate(response.value) if bit]
            self.supported_commands |= {obd.commands[1][pid] for pid in found
                                        if obd.commands.has_pid(1, pid)}
            if (base + 1) * 0x20 not in found:  # the car has no further PID list
                break

    def query(self, command, force: bool = False):  # noqa: ARG002 - python-OBD's signature
        return command(self._parse(self._elm.cmd(command_text(command), wait=self._wait)))

    def status(self) -> str:
        # Whether the car itself answers is worked out by obd_generic.link_state().
        return "Car Connected"

    def port_name(self) -> str | None:
        return self._port

    def protocol_name(self) -> str:
        return "ISO 15765-4 (CAN 11/500)"
