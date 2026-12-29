"""Save pictures of the terminal UI as SVG, against the tests' fake adapter.

Called by ``take.js``: ``python tools/screenshots/tui.py OUT_DIR``. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from fake_elm import FakeElm, FakeModule  # noqa: E402

from pacifica_obd.diag_session import SessionKeeper  # noqa: E402
from pacifica_obd.store import Store  # noqa: E402
from pacifica_obd.tui import PacificaTui  # noqa: E402

SIZE = (150, 46)


def fake_adapter() -> FakeElm:
    """The same story as the web demo: an active misfire and a past cluster fault."""
    return FakeElm([
        FakeModule("7E0", dtcs=[("P0300", 0x00, 0x8B)]),
        FakeModule("7E7"),
        FakeModule("742", dtcs=[("U0100", 0x00, 0x20)]),
        FakeModule("744"),
        FakeModule("747"),
    ], clock=time.monotonic)


async def take(out: Path, home: Path) -> None:
    app = PacificaTui(store=Store(home / "tui.db", home / "tui.jsonl"))
    try:
        async with app.run_test(size=SIZE) as pilot:
            async def idle() -> None:
                deadline = time.monotonic() + 60
                await pilot.pause(0.1)
                while app._busy is not None or app._lock.locked():
                    if time.monotonic() > deadline:
                        raise SystemExit("the terminal UI did not finish its read in time")
                    await pilot.pause(0.05)
                await pilot.pause(0.2)

            app._adopt_adapter(SessionKeeper(fake_adapter()), "/dev/cu.fake", None, "fake")
            app.set_focus(None)
            await pilot.press("d")
            await idle()
            (out / "tui-codes.svg").write_text(app.export_screenshot(), encoding="utf-8")
            app.action_clear_log()
            await pilot.press("k")
            await idle()
            (out / "tui-check.svg").write_text(app.export_screenshot(), encoding="utf-8")
            await pilot.press("question_mark")
            await pilot.pause(0.3)
            (out / "tui-help.svg").write_text(app.export_screenshot(), encoding="utf-8")
    finally:
        app.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="pacifica-shots-") as folder:
        os.environ["PACIFICA_OBD_HOME"] = folder
        asyncio.run(take(Path(sys.argv[1]), Path(folder)))
