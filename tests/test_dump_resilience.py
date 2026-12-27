"""Partial-dump behaviour: a mid-scan adapter failure must not lose the capture.

Runs without a vehicle or an adapter (everything is mocked):

    uv run python tests/test_dump_resilience.py

Exit codes covered: ``2`` nothing could be read, ``3`` started but aborted.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from unittest import mock

from fake_elm import FakeElm, FakeModule

import pacifica_obd.cli as cli
from pacifica_obd.adapter import AdapterError
from pacifica_obd.report import dump_to_html

PARSER = cli.build_parser()


def _dump_args(out: str, *extra: str):
    return PARSER.parse_args(["dump", "--bus", "can-c", "--start", "7E0", "--end", "7E3",
                              "--out", out, "--formats", "json,html", *extra])


def _opened(elm: FakeElm):
    """Patch the adapter the UDS pass opens."""
    return mock.patch.object(cli, "open_elm", return_value=contextlib.nullcontext(elm))


def _run(args) -> int:
    try:
        cli.cmd_dump(args)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    return 0


def test_adapter_gone_at_open_writes_no_empty_report():
    out = tempfile.mkdtemp()
    args = _dump_args(out, "--no-generic")
    with mock.patch.object(cli, "open_elm", side_effect=AdapterError("device not configured")):
        dump = cli.build_vehicle_dump(args)
        assert "device not configured" in (dump["aborted"] or "")
        assert dump["totals"]["modules"] == 0 and dump["totals"]["dtcs"] is None
        assert _run(args) == 2
    assert os.listdir(out) == []


def test_partial_files_written_and_exit_code_is_three():
    out = tempfile.mkdtemp()
    # Unplugged half way through the first module's identification block.
    elm = FakeElm([FakeModule("7E0", dtcs=[("P0300", 0, 0x09)])], fail_after=16)
    with _opened(elm):
        assert _run(_dump_args(out, "--no-generic")) == 3
    assert sorted(os.listdir(out)) == ["vehicle.html", "vehicle.json"]
    with open(os.path.join(out, "vehicle.json"), encoding="utf-8") as handle:
        dump = json.load(handle)
    assert "disconnected" in dump["aborted"]
    assert [(m["request_id"], len(m["dtcs"])) for m in dump["modules"]] == [("7E0", 1)]


def test_a_failed_generic_pass_does_not_stop_the_module_pass():
    out = tempfile.mkdtemp()
    with _opened(FakeElm([FakeModule("7E0")])), \
            mock.patch.object(cli, "connect", side_effect=AdapterError("no OBD adapter")):
        dump = cli.build_vehicle_dump(_dump_args(out))
    assert dump["aborted"].startswith("generic pass failed") and len(dump["modules"]) == 1
    assert dump["generic"]["dtcs"]["stored"] is None  # not read, which is not "none"


def test_html_banner_only_when_aborted():
    base = {"vehicle": {}, "modules": [], "generic": {}, "totals": {}}
    assert "Partial capture" not in dump_to_html({**base, "aborted": None})
    assert "Partial capture" in dump_to_html({**base, "aborted": "boom"})


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all partial-dump checks passed")
