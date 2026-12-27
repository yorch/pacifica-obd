"""Run every ``tests/test_*.py`` in parallel: ``uv run python tests/run_all.py``.

Each file is a standalone script. It gets its own temporary ``PACIFICA_OBD_HOME``,
and the caller's ``PACIFICA_OBD_*`` and AI-key variables are removed, so a run
never reads or writes real data and never picks up a real key.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
TIMEOUT_S = 600
KEY_VARS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")


def clean_env(home: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("PACIFICA_OBD_") and name not in KEY_VARS}
    env["PACIFICA_OBD_HOME"] = home
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run(path: Path) -> tuple[Path, bool, float, str]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pacifica-test-") as home:
        try:
            done = subprocess.run(
                [sys.executable, str(path)], cwd=TESTS.parent, env=clean_env(home),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=TIMEOUT_S, encoding="utf-8", errors="replace",
            )
            ok, output = done.returncode == 0, done.stdout
        except subprocess.TimeoutExpired as exc:
            partial = exc.stdout or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            ok, output = False, f"{partial}\ntimed out after {TIMEOUT_S} s\n"
    return path, ok, time.monotonic() - started, output


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the standalone test files.")
    parser.add_argument("-j", "--jobs", type=int, default=min(4, os.cpu_count() or 1),
                        help="test files run at once (default: up to 4)")
    args = parser.parse_args()
    paths = sorted(TESTS.glob("test_*.py"))
    failed: list[tuple[Path, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        for future in as_completed([pool.submit(run, path) for path in paths]):
            path, ok, seconds, output = future.result()
            print(f"{'PASS' if ok else 'FAIL'} {path.name} ({seconds:.0f}s)", flush=True)
            if not ok:
                failed.append((path, output))
    for path, output in sorted(failed):
        print(f"\n===== {path.name} =====\n{output}")
    print(f"\n{len(paths) - len(failed)}/{len(paths)} test files passed")
    return 1 if failed or not paths else 0


if __name__ == "__main__":
    sys.exit(main())
