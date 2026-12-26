"""Open things for the user. The app runs in the user's session, so it can launch apps directly."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from ..paths import long_path


class OpenError(Exception):
    """Could not open; message is shown to the user."""


def obsidian_uri(vault_name: str, note_rel: str, anchor: str | None = None) -> str:
    target = str(PurePosixPath(note_rel).with_suffix(""))
    if anchor:
        target += "#" + anchor
    return f"obsidian://open?vault={quote(vault_name, safe='')}&file={quote(target, safe='')}"


def _short_path(p: str) -> str:
    """Windows 8.3 alias for paths the shell cannot open (> 260 chars). Same path if none exists."""
    if sys.platform != "win32":
        return p
    import ctypes
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetShortPathNameW(long_path(p), buf, len(buf))  # type: ignore[attr-defined]
    from ..paths import strip_long
    return strip_long(buf.value if 0 < n < len(buf) else p)


def _launch(target: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
    except OSError as e:  # no app associated, access denied, ...
        raise OpenError(f"열 수 없음: {e.strerror or e}") from e


def _exists(path: Path) -> bool:
    return os.path.exists(long_path(path))


def open_file(path: Path) -> None:
    if not _exists(path):
        raise FileNotFoundError(str(path))
    target = str(path)
    if sys.platform == "win32" and len(target) >= 260:
        target = _short_path(target)
        if len(target) >= 260:
            raise OpenError("경로가 너무 길어 Windows가 열 수 없습니다(폴더 이름을 줄여 주세요)")
    _launch(target)


def reveal_in_folder(path: Path) -> None:
    exists = _exists(path)
    try:
        if sys.platform == "win32":
            if exists:
                target = _short_path(str(path)) if len(str(path)) >= 260 else str(path)
                if len(target) >= 260:
                    raise OpenError("경로가 너무 길어 탐색기가 열 수 없습니다(폴더 이름을 줄여 주세요)")
                # one string with quotes: commas/spaces in names must not split the /select argument
                subprocess.Popen(f'explorer /select,"{target}"')
            else:
                os.startfile(str(path.parent))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)] if exists else ["open", str(path.parent)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError as e:
        raise OpenError(f"폴더를 열 수 없음: {e.strerror or e}") from e


def open_uri(uri: str) -> None:
    _launch(uri)
