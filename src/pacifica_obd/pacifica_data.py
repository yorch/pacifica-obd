"""Bundled Pacifica (RU-platform) diagnostic dataset.

This package ships one JSON resource, ``data/pacifica.json``, that IS the
project's dataset: module addressing, per-module data items, writable
configuration and a DTC text table for the Chrysler Pacifica (RU) family in
gas and hybrid/PHEV form.  It is read through :mod:`importlib.resources`, so it
works from a source checkout or an installed wheel/zip.  There is no external
database, no user-supplied path and no network access.

Schema
------
``pacifica.json`` is one JSON object with these top-level keys:

``modules``
    ``list[dict]``.  One entry per addressed ECU:

    * ``name``          human-readable unit name
    * ``ecu``           stable ECU identifier (e.g. ``"BODY_CHRYSLER"``)
    * ``years``         applicable model-year span, clamped to 2017-2027
    * ``powertrain``    ``"gas"`` or ``"phev"``
    * ``bus``           ``"can-c"`` or ``"can-ihs"``
    * ``inittype``      raw upstream bus code (7 = CAN-C, 9 = CAN-IHS)
    * ``ecu_address``   raw ECU byte address
    * ``request``       request CAN ID, ``"0xNNN"`` hex
    * ``response``      response CAN ID, ``"0xNNN"`` hex
    * ``response_rule`` ``"request+8"``, ``"request-0x280"``, ``"request+1"``
                        or ``"explicit"`` (how ``response`` relates to
                        ``request``)
    * ``adapter``       required adapter index
    * ``baudrate``      bus bit rate
    * ``device_ids``    upstream device identifiers for this ECU
    * ``options``       upstream applicability labels (e.g. ``"MY2017 PowerNet"``)

``dids``
    ``dict[str, list[dict]]`` keyed by ECU.  Data items the dataset ties to a
    module: ``{"kind", "name", "unit"}`` where ``kind`` is ``"pid"`` (live-data
    parameter) or ``"routine"`` (actuator/diagnostic routine).  ``unit`` may be
    ``None``.

``adaptations``
    ``dict[str, list[dict]]`` keyed by ECU.  Writable configuration entries:
    ``{"request", "bit", "size", "name", "group", "array", "values"}`` where
    ``size`` is the field width in bits and ``values`` is the list of allowed
    labels (``None`` when the field is numeric/free-form).

``dtc_text``
    ``dict[str, str]`` mapping an uppercase hex DTC code (e.g. ``"0CD1"``) to a
    short English description.  The key is the raw 16-bit code: its top two bits
    are the P/C/B/U letter, so U0100 is ``"C100"``.  Look codes up through
    :func:`dtc_text`, which does that conversion.

``seed_key``
    Marker: per-ECU identifiers exist, and the built-in PowerNet seed->key
    algorithms plus their selector ship in :mod:`pacifica_obd.fca_keys` (an
    external ``--provider FILE`` remains supported).

Public API
----------
:func:`dataset`, :func:`modules`, :func:`module_row`, :func:`ecu_for_request`,
:func:`dids`, :func:`adaptations`, :func:`dtc_text`, :func:`enrich_dtcs`.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib import resources

_RESOURCE = "pacifica.json"

__all__ = ["dataset", "modules", "module_row", "ecu_for_request", "dids", "adaptations",
           "dtc_text", "enrich_dtcs"]

_DTC = re.compile(r"([PCBU])([0-9A-F]{4})")


@lru_cache(maxsize=1)
def dataset() -> dict:
    """Return the whole bundled dataset (parsed once, then cached).

    The returned structures are shared, cached and treated as read-only; do not
    mutate them in place.
    """
    resource = resources.files("pacifica_obd").joinpath("data", _RESOURCE)
    return json.loads(resource.read_text(encoding="utf-8"))


def modules() -> list[dict]:
    """Every addressed Pacifica ECU (gas and hybrid; OBD-II block and CAN-IHS)."""
    return dataset()["modules"]


def module_row(request_id: int | str) -> dict | None:
    """The dataset entry for a request CAN ID (``0x744`` / ``"744"``), or None."""
    try:
        want = request_id if isinstance(request_id, int) else int(str(request_id), 16)
    except ValueError:
        return None
    return next((row for row in modules() if int(row["request"], 16) == want), None)


def ecu_for_request(request_id: int | str) -> str | None:
    """The dataset's ECU name for a request CAN ID (``744`` -> ``ORC_PN``)."""
    row = module_row(request_id)
    return row["ecu"] if row else None


def _lookup(mapping: dict, module: str) -> list[dict]:
    """Case-insensitive ECU lookup; returns ``[]`` for an unknown module."""
    if module in mapping:
        return mapping[module]
    wanted = module.strip().upper()
    for key, value in mapping.items():
        if key.upper() == wanted:
            return value
    return []


def dids(module: str) -> list[dict]:
    """Data items for ``module`` (case-insensitive ECU id); ``[]`` if none."""
    return _lookup(dataset()["dids"], module)


def adaptations(module: str) -> list[dict]:
    """Writable configuration entries for ``module``; ``[]`` if none."""
    return _lookup(dataset()["adaptations"], module)


def dtc_text(code: str | None) -> str | None:
    """Short English text for a trouble code, or None if unknown.

    Pass the whole code, letter included (``"U0100"``): P0100 and U0100 are
    unrelated faults. Four raw hex digits (``"C100"``, optional ``0x``) also work.
    """
    key = str(code or "").strip().upper().removeprefix("0X").split("-")[0]
    match = _DTC.fullmatch(key)
    if match:
        key = "%04X" % ("PCBU".index(match[1]) << 14 | int(match[2], 16) & 0x3FFF)
    return dataset()["dtc_text"].get(key)


def enrich_dtcs(dtcs: list[dict]) -> list[dict]:
    """Attach a description to each DTC record that has none (in place)."""
    for dtc in dtcs:
        if dtc.get("description") is None:
            dtc["description"] = dtc_text(dtc.get("code"))
    return dtcs
