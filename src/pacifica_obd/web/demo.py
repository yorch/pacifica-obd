"""Demo mode: a synthetic vehicle + a seeded database, so the whole UI is
explorable with no car and no adapter (design §6.2).

The story, told the same way by every screen: a Pacifica Hybrid with a **misfire
that is active now** (P0300, check-engine light on), an instrument cluster that
remembers a **past fault** (U0100), and a hybrid control module that **does not
answer** when asked for its codes. Everything is obviously fake and repeatable.
No real vehicle data is ever involved, and the user's own data is never touched.
"""

from __future__ import annotations

import atexit
import math
import os
import random
import shutil
import tempfile
from datetime import datetime, timedelta, timezone

from pacifica_obd.profiles import year_from_vin
from pacifica_obd.store import Store
from pacifica_obd.uds import DTC_STATUS_BITS, dtc_state
from pacifica_obd.web.bus import (
    FAKE_VIN, FakeAdapter, FakeBackend, FakeOBD, FakeStatus, _FakeResp)

# One honest signpost for screenshots and for a user poking at the API.
DEMO_VIN = FAKE_VIN

#: Trouble-code replies: ``5902FF`` then code, failure type and status byte.
_P0300_ACTIVE = "5902FF" "0300" "00" "8B"      # failing now, confirmed, lamp on
_P0300_UNTESTED = "5902FF" "0300" "00" "50"    # just cleared: its test has not run yet
_U0100_HISTORY = "5902FF" "C100" "00" "20"     # failed since the last clear, fine now
_NO_CODES = "5902FF"

#: request ID -> (bus, response ID, reply to a trouble-code read; None = silence)
_MODULES = {
    "7E0": ("can-c", 0x7E8, _P0300_ACTIVE),    # engine
    "7E2": ("can-c", 0x7EA, None),             # hybrid control: found, but no answer
    "7E7": ("can-c", 0x7EF, _NO_CODES),        # HV battery
    "742": ("can-c", 0x4C2, _U0100_HISTORY),   # instrument cluster
    "744": ("can-c", 0x4C4, _NO_CODES),        # airbag
    "747": ("can-c", 0x4C7, _NO_CODES),        # brakes
    "75A": ("can-c", 0x4DA, _NO_CODES),        # power steering
    "783": ("can-ihs", 0x503, _NO_CODES),      # climate control, on the other bus
}


_folder: str | None = None


def discard_data() -> None:
    """Remove the folder :func:`isolate_data` made, if it did."""
    if _folder is not None:
        shutil.rmtree(_folder, ignore_errors=True)


def isolate_data() -> str:
    """Send everything this process stores to a folder of its own, for this run only.

    Database, log, reports, battery presets and assistant settings all follow
    ``PACIFICA_OBD_HOME``. A demo must neither read nor add to the user's history.
    """
    global _folder
    home = _folder = tempfile.mkdtemp(prefix="pacifica-obd-demo-")
    # The app removes it when it shuts down, since a SIGTERM ends the process without
    # running this. This covers an app that never got to run.
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    os.environ["PACIFICA_OBD_HOME"] = home
    for name in ("PACIFICA_OBD_DB", "PACIFICA_OBD_LOG", "PACIFICA_OBD_NO_LOG"):
        os.environ.pop(name, None)
    return home


def _demo_battery_dids() -> dict[str, dict[int, str]]:
    """Synthetic pack frames for the HV battery screen (``--demo`` only).

    These DIDs (``F40C``..``F40F``) are a **demo fixture**, not confirmed
    vehicle identifiers: they exist so the per-cell chart, the imbalance metric
    and the stat cards render with no car attached. A real vehicle's DID map is
    supplied by the owner through the preset editor.
    """
    offsets = [0, 1, -1, 2, 0, -2, 1, -55, 0, 1, 2, -1, 0, 1, -2, 1,
               0, 2, -1, 1, 0, 1, 2, 0, -1, 1, 0, 2, -2, 1, 0, 1]
    cells = [3800 + offset for offset in offsets]          # mV, one weak cell
    cells_hex = "62F40C" + "".join("%04X" % value for value in cells)
    # The pack sweep range (F200-F2FF) is a second demo fixture: the same shapes
    # at a *different* base, so `did-sweep --start F200 --end F2FF` finds a
    # plausible cell block with no car attached. Still synthetic, still labelled
    # unverified by the UI.
    sweep_cells_hex = "62F20C" + "".join("%04X" % value for value in cells)
    return {
        "7E7": {                                            # BPCM: cells, pack, temps
            0xF40C: cells_hex,
            0xF40D: "62F40D0DDF",                            # 3551 × 0.1 = 355.1 V
            0xF40F: "62F40F161B",                            # 22 °C … 27 °C
            0xF20C: sweep_cells_hex,                         # 32 cells, one weak
            0xF20D: "62F20D0DDF",                            # 3551 × 0.1 = 355.1 V
            0xF20E: "62F20E00B0",                            # SoC: 176 × 0.5 = 88.0 %
            0xF20F: "62F20F0226",                            # 550 × 0.1 = 55.0 °C
        },
        "7E2": {0xF40E: "62F40E00B0",                        # HCP SoC: 176 × 0.5 = 88.0 %
                0xF20E: "62F20E00B0"},                       # sweep-range SoC
    }


class DemoOBD(FakeOBD):
    """The demo engine: codes can be cleared, and it then behaves like a car that was.

    The live values show a running engine. The two checks before clearing find it off,
    or that step could never be tried here.
    """

    def __init__(self, adapter: FakeAdapter, **kwargs):
        super().__init__(**kwargs)
        self._adapter = adapter

    def query(self, command, force: bool = False):
        name = getattr(command, "name", "")
        fixed = {"ENGINE_SPEED_CHECK": "410C0000", "VEHICLE_SPEED_CHECK": "410D00",
                 "CLEAR_DTC": "44"}.get(name)
        if fixed is None:
            return super().query(command, force)
        self.queried.append(name)
        if name == "CLEAR_DTC":
            # The permanent code stays until the engine has tested itself again.
            self.values.update(STATUS=FakeStatus(), GET_DTC=[])
            self.values["STATUS"].DTC_count = 0
            self.values["STATUS"].misfire.complete = False
            self.replies = {"020200": "4202000000"}
            self._adapter.dtcs["7E0"] = _P0300_UNTESTED
        return _FakeResp(None, fixed)


def demo_backend() -> FakeBackend:
    """The synthetic adapter used by ``--demo`` (and by the tests).

    For the security screen, ``744`` resolves with variant 64 while ``747`` stays
    ambiguous without one. Writes are refused until the module was unlocked, as on
    a real one.
    """
    adapter = FakeAdapter(
        vin=DEMO_VIN,
        modules={rid: response for rid, (_bus, response, _codes) in _MODULES.items()},
        buses={rid: bus for rid, (bus, _response, _codes) in _MODULES.items()},
        dtcs={rid: codes for rid, (_bus, _response, codes) in _MODULES.items() if codes},
        dids=_demo_battery_dids(),
        require_unlock=True,
    )
    misfire = [("P0300", "Random/Multiple Cylinder Misfire Detected")]
    conn = DemoOBD(adapter, vin=DEMO_VIN, values={
        "STATUS": FakeStatus(mil=True), "GET_DTC": misfire, "GET_PERMANENT_DTC": misfire,
    }, replies={  # the freeze frame stored with P0300: 1,726 rpm at 50 km/h, warm engine
        "020200": "4202000300", "020400": "42040066", "020500": "4205007B",
        "020C00": "420C001AF8", "020D00": "420D0032", "021100": "42110033",
        "024200": "4242003840",
    })
    return FakeBackend(adapter=adapter, conn=conn)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class _Seeder:
    """Adds sessions that happened in the past, oldest first (IDs follow time)."""

    def __init__(self, store: Store):
        self.store = store
        self.now = datetime.now(timezone.utc)

    def session(self, command: str, *, age: timedelta, lasted: timedelta, fill) -> None:
        store = self.store
        started = self.now - age
        session_id = store.start_session(command, {"demo": True}, "/dev/cu.demo")
        store.finish_session(session_id, "ok", DEMO_VIN)
        fill(session_id, started)
        # Rows are stamped as they are written; move them to when this "happened".
        store._execute("UPDATE sessions SET started_at = ?, ended_at = ? WHERE id = ?",
                       (_iso(started), _iso(started + lasted), session_id))
        for table in ("events", "modules", "dtcs", "dtc_reads", "readings"):
            store._execute(f"UPDATE {table} SET ts = ? WHERE session_id = ?",
                           (_iso(started + lasted / 2), session_id))


def _codes(*codes: tuple[str, str]) -> list[dict]:
    return [{"code": code, "failure_type": "00", "status": status, "state": dtc_state(status),
             "flags": [name for bit, name in DTC_STATUS_BITS if int(status, 16) & bit]}
            for code, status in codes]


def seed_store(store: Store | None) -> None:
    """Seed a database with two vehicles and a short history of one of them.

    Idempotent: a database that already has a vehicle is left alone, so restarting
    ``--demo`` never duplicates rows.
    """
    if store is None or not store.available or store.vehicles():
        return
    store.upsert_vehicle(
        "2C4RC1BG0MR000002", make="Chrysler", model="Pacifica", year=2021,
        profile_id="chrysler-pacifica-ru-gas", powertrain="gas", nickname="Loaner",
    )
    store.upsert_vehicle(
        DEMO_VIN, make="Chrysler", model="Pacifica Hybrid", year=year_from_vin(DEMO_VIN),
        profile_id="chrysler-pacifica-ru-phev", powertrain="phev", nickname="Demo van",
    )
    seeder = _Seeder(store)

    def add_reads(session_id: int, codes: dict[str, list[dict]]) -> None:
        for rid, (bus, response, _reply) in _MODULES.items():
            store.add_module(session_id, DEMO_VIN, bus, {
                "request_id": rid, "response_id": "%03X" % response, "kind": "positive"})
            status = "no_response" if rid == "7E2" else "ok"
            store.add_dtcs(session_id, DEMO_VIN, bus, rid, codes.get(rid, []),
                           read_status=status)

    def before(session_id: int, _started: datetime) -> None:
        # The misfire was only suspected, and the cluster had just lost the engine.
        add_reads(session_id, {"7E0": _codes(("P0300", "04")), "742": _codes(("U0100", "2F"))})

    def drive(session_id: int, started: datetime) -> None:
        store.add_samples(session_id, DEMO_VIN, _demo_samples(started), log=False)

    def capture(session_id: int, _started: datetime) -> None:
        add_reads(session_id, {"7E0": _codes(("P0300", "8B")), "742": _codes(("U0100", "20"))})
        vin_hex = DEMO_VIN.encode().hex().upper()
        for rid, did, name, hex_value, text in (
            ("7E0", "F190", "VIN", vin_hex, DEMO_VIN),
            ("7E0", "F187", "Spare part number", "504152542D31323334", "PART-1234"),
            ("7E0", "F188", "ECU software number", "535730303031", "SW0001"),
            ("7E2", "F190", "VIN", vin_hex, DEMO_VIN),
            ("7E7", "F191", "ECU hardware number", "485730303037", "HW0007"),
        ):
            store.add_reading(session_id, DEMO_VIN, "can-c", rid, did, name, hex_value, text,
                              "ok", None, category="module-info")

    minute = timedelta(minutes=1)
    seeder.session("dtc-all", age=timedelta(days=6), lasted=minute, fill=before)
    seeder.session("watch", age=timedelta(hours=20), lasted=30 * minute, fill=drive)
    seeder.session("capture", age=62 * minute, lasted=3 * minute, fill=capture)


def _demo_samples(started: datetime) -> list[dict]:
    """A 30-minute recorded drive at one reading every two seconds."""
    rng = random.Random(20211018)
    signals = [
        ("PCM", "0C", "RPM", "rpm",
         lambda phase: 800 + 220 * math.sin(phase) + rng.uniform(-12, 12)),
        ("PCM", "05", "COOLANT_TEMP", "degC",
         lambda phase: 88 + 5 * math.sin(phase / 3.0) + rng.uniform(-0.4, 0.4)),
        ("PCM", "0D", "SPEED", "km/h", lambda phase: max(0.0, 42 + 42 * math.sin(phase * 0.5))),
        ("PCM", "42", "CONTROL_MODULE_VOLTAGE", "V",
         lambda phase: 14.1 + 0.15 * math.sin(phase * 2.0) + rng.uniform(-0.03, 0.03)),
        ("7E7", "F40D", "BPCM_pack_voltage", "V", lambda phase: 352 + 8 * math.sin(phase / 4.0)),
    ]
    rows = []
    for index in range(900):
        ts = _iso(started + timedelta(seconds=2 * index))
        for module, did, name, unit, signal in signals:
            value = round(signal(index / 30.0), 3)
            rows.append({"bus": "can-c", "module": module, "did": did, "name": name,
                         "value_num": value, "value_text": str(value), "unit": unit, "ts": ts})
    return rows
