"""Folder names as they really are on disk.

Windows (and macOS) compare names case-insensitively and Unicode forms differ between Mac and Windows, so a target
like '영업/Samsung' must become the existing '영업/SAMSUNG', and an existing '[2025] A식품' must be used as is
(safe_name would turn it into '_2025_ A식품' and create a second folder). Only steps that do not exist yet are
sanitized."""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from ..paths import long_path, safe_name
from ..search import textproc as tp


def _key(name: str) -> str:
    return tp.nfc(name).casefold().rstrip(". ")


def split_rel(rel: str) -> list[str] | None:
    """Relative folder -> parts; None if absolute, drive-qualified or climbing out ('..')."""
    if not isinstance(rel, str) or not rel.strip():
        return None
    t = rel.strip().replace("\\", "/")
    if t.startswith("/") or re.match(r"^[A-Za-z]:", t):
        return None
    parts = [p.strip() for p in PurePosixPath(t).parts if p.strip() not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return parts


def resolve_dir(root: Path, rel: str) -> str | None:
    """Map each step to an existing folder with the same name (case/NFC-insensitive); new steps get safe names."""
    parts = split_rel(rel)
    if parts is None:
        return None
    cur = root
    out: list[str] = []
    exists = True
    for p in parts:
        name = None
        if exists:
            try:
                with os.scandir(long_path(cur)) as it:
                    want = {_key(p), _key(safe_name(p))}
                    loose = None
                    for e in it:
                        if not e.is_dir(follow_symlinks=False):
                            continue
                        if _key(e.name) in want:
                            name = e.name
                            break
                        if loose is None and _key(safe_name(e.name)) in want:  # '[2025] A식품' ~ '_2025_ A식품'
                            loose = e.name
                    name = name or loose
            except OSError:
                pass
        if name is None:
            exists = False
            name = safe_name(p)
        out.append(name)
        cur = cur / name
    return "/".join(out)


def same_folder(a: str, b: str) -> bool:
    return [_key(x) for x in PurePosixPath(a).parts] == [_key(x) for x in PurePosixPath(b).parts]
