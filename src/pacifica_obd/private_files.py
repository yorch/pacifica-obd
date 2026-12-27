"""Create files and folders only their owner can read.

The data dir holds VINs, trouble-code history and, if opted in, AI conversations, so
it must not follow a permissive umask. Tightening an existing file is best effort:
some filesystems have no permissions, and that must not break a command.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

FILE_MODE = 0o600
DIR_MODE = 0o700


def tighten(path: Path | str, mode: int = FILE_MODE) -> None:
    """Remove group/other access if there is any. Never raises.

    Only from a regular file or a folder of our own. ``/dev/null`` as the log, or
    ``/tmp`` as the data dir, belongs to everybody: run as root, a chmod there would
    break other programs.
    """
    try:
        found = os.stat(path).st_mode
        private = stat.S_ISREG(found) or (stat.S_ISDIR(found) and not found & stat.S_ISVTX)
        if private and found & 0o077:
            os.chmod(path, mode)
    except OSError:
        pass


def _is_special(path: Path) -> bool:
    """True for a device or a pipe, which must be written to and never replaced."""
    try:
        found = os.stat(path).st_mode
    except OSError:
        return False
    return not (stat.S_ISREG(found) or stat.S_ISDIR(found))


def make_dir(path: Path | str) -> Path:
    """Create (or tighten) a folder of this app's own as 0700."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    tighten(path, DIR_MODE)
    return path


def ensure_file(path: Path | str) -> None:
    """Create ``path`` empty as 0600 if missing, else tighten it.

    Call it before handing a path to a library that would create it with the umask
    (sqlite3): there is then no moment at which the file is readable by others.
    """
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, FILE_MODE))
    tighten(path)


def write_text(path: Path | str, text: str) -> None:
    """Write a 0600 file atomically: never truncated, never briefly readable."""
    path = Path(path)
    if _is_special(path):  # such as --out /dev/stdout
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(text)
        return
    handle, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:  # mkstemp makes it 0600
            stream.write(text)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
