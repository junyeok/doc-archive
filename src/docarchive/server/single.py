"""One running instance per data folder (two ingestors would race on the inbox and the move journal)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

_held = []  # keep the handle alive for the life of the process


def acquire_instance_lock(app_dir: Path):
    app_dir.mkdir(parents=True, exist_ok=True)
    f = open(app_dir / "instance.lock", "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()).encode())
    f.flush()
    _held.append(f)
    return f


def release_instance_lock(handle) -> None:
    if handle in _held:
        _held.remove(handle)
    try:
        handle.close()
    except OSError:
        pass
