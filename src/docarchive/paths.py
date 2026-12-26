"""Path, filename and file-identity helpers (Windows-aware)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import sys
import unicodedata
from pathlib import Path, PurePosixPath

SUPPORTED_EXTS = {".docx", ".doc", ".pptx", ".ppt", ".txt", ".pdf"}   # documents whose text becomes the note
# never handed to the OS to open (a note can be edited by anyone; opening one of these would run it)
# SQL condition (table alias d) for documents the background AI reads: text documents that were read and have text.
# Photos, archives, spreadsheets, DRM and unreadable documents keep their name-only note (found by name).
READABLE_SQL = ("d.ext IN (" + ",".join(f"'{e}'" for e in sorted(SUPPORTED_EXTS)) + ") "
                "AND COALESCE(d.status_detail, '') NOT LIKE '%내용을 읽지 못함%' "
                "AND COALESCE(d.status_detail, '') NOT LIKE '%글자가 거의 없음%'")
NO_TEXT_NOTE = "글자가 거의 없음(스캔한 문서일 수 있음)"
RUNNABLE_EXTS = {".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msi",
                 ".msp", ".scr", ".pif", ".lnk", ".url", ".reg", ".hta", ".cpl", ".jar", ".dll", ".sys", ".appref-ms"}
IGNORED_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}
IGNORED_DIRS = {"$recycle.bin", "system volume information", ".obsidian", ".trash", ".git"}

_WIN_FORBIDDEN = '<>:"/\\|?*'
_OBSIDIAN_BAD = "#^[]|%"
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
IS_WINDOWS = sys.platform == "win32"


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def safe_name(name: str, max_len: int = 120) -> str:
    """Filename safe for Windows and for Obsidian wiki-links."""
    name = nfc(name)
    out = []
    for ch in name:
        if ch in _WIN_FORBIDDEN or ch in _OBSIDIAN_BAD or ord(ch) < 32:
            out.append("_")
        else:
            out.append(ch)
    s = "".join(out).strip().rstrip(". ")
    if not s:
        s = "_"
    if s.split(".")[0].lower() in _RESERVED:
        s = "_" + s
    return s[:max_len].rstrip(". ") or "_"


def safe_filename(name: str, max_len: int = 120) -> str:
    """safe_name for a file: trims the stem, never the extension (a.txt must stay .txt)."""
    name = nfc(name)
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or len(ext) > 10:
        return safe_name(name, max_len)
    ext = safe_name(ext, 10)
    return safe_name(stem, max(1, max_len - len(ext) - 1)) + "." + ext


def safe_heading(text: str) -> str:
    """Heading text that survives Obsidian heading links ([[note#heading]])."""
    t = nfc(text).replace("\n", " ").strip()
    for ch in "#|^[]":
        t = t.replace(ch, " ")
    t = t.replace("%%", "%")
    t = re.sub(r"<(?=[A-Za-z/!?])", "‹", t)  # no raw HTML in a heading line
    return re.sub(r"\s+", " ", t).strip()


def is_ignored_file(name: str) -> bool:
    low = name.lower()
    return (
        low in IGNORED_NAMES
        or name.startswith("~$")
        or name.startswith(".~lock.")
        or name.startswith(".")
        or low.endswith((".tmp", ".part", ".crdownload"))
    )


def is_document(path: Path | str) -> bool:
    """Text is extracted into the note. Other files are archived too, with a note that carries their name."""
    return Path(path).suffix.lower() in SUPPORTED_EXTS


def is_supported(path: Path) -> bool:
    """Archived and searchable: every file except temporary/system ones (documents by text, the rest by name)."""
    return not is_ignored_file(path.name)


def is_ignored_dir(name: str) -> bool:
    return name.lower() in IGNORED_DIRS or name.startswith(".")


def rel_posix(root: Path, path: Path) -> str:
    """Path relative to root, '/'-separated. No Unicode normalization: the DB path must open the real file
    (a Mac-made NFD name on NTFS is a different name than its NFC form). Search normalizes on its own."""
    return PurePosixPath(Path(os.path.relpath(strip_long(str(path)), strip_long(str(root)))).as_posix()).as_posix()


def _long_win(s: str) -> str:
    import ntpath
    if s.startswith("\\\\?\\"):
        return s
    s = ntpath.abspath(s) if IS_WINDOWS else ntpath.normpath(s)
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s[2:]
    return "\\\\?\\" + s


def long_path(p: Path | str) -> str:
    """For OS calls only (open/stat/rename/walk start). On Windows every absolute path gets the \\\\?\\ prefix,
    so folders deeper than 260 chars work whatever the root length. Never feed the result to relpath/compare:
    use strip_long() on paths that come back from os.walk."""
    s = str(p)
    if not IS_WINDOWS:
        return s
    return _long_win(s)


def strip_long(s: str) -> str:
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def file_sig(path: Path | str) -> tuple[int, int, int]:
    """(size, mtime_ns, inode): changes when the file is re-saved. Compared before destructive steps."""
    st = os.stat(long_path(path))
    return (st.st_size, st.st_mtime_ns, st.st_ino)


class FileChanged(Exception):
    """The file changed while we were working on it; caller retries later."""


def file_id(st: os.stat_result) -> str:
    # NTFS file index on Windows (st_ino is populated since Python 3.5), inode elsewhere
    return f"{st.st_dev}:{st.st_ino}"


def sha256_file(path: Path | str, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def unique_path(path: Path) -> Path:
    """a.docx -> a (2).docx if taken."""
    if not os.path.exists(long_path(path)):
        return path
    stem, suf = path.stem, path.suffix
    i = 2
    while True:
        cand = path.with_name(f"{stem} ({i}){suf}")
        if not os.path.exists(long_path(cand)):
            return cand
        i += 1


def _force_remove(path: Path | str) -> None:
    lp = long_path(path)
    try:
        os.remove(lp)
    except PermissionError:
        os.chmod(lp, stat.S_IWRITE | stat.S_IREAD)  # copy2 copies the read-only attribute too
        os.remove(lp)


def same_device(a: Path, b: Path) -> bool:
    try:
        return os.stat(long_path(a)).st_dev == os.stat(long_path(b)).st_dev
    except OSError:
        return False


def safe_move(src: Path, dst: Path, expected_sha: str | None = None,
              expected_sig: tuple[int, int, int] | None = None) -> None:
    """Move a file without ever losing it or leaving two copies.

    Same volume: atomic rename. Other volume: copy to temp, verify hash, rename, then delete source; if the
    source cannot be deleted (locked/read-only share) the copy is removed again and the error re-raised.
    expected_sig: the source must still be this exact file (else FileChanged, nothing touched).
    Raises FileExistsError if dst exists (callers pick a unique name first).
    """
    if os.path.exists(long_path(dst)):
        raise FileExistsError(str(dst))
    if expected_sig is not None and file_sig(src) != expected_sig:
        raise FileChanged(str(src))
    os.makedirs(long_path(dst.parent), exist_ok=True)
    if same_device(src, dst.parent):
        os.rename(long_path(src), long_path(dst))  # rename (not replace): never overwrite
        return
    sig0 = expected_sig or file_sig(src)
    tmp = dst.with_name(dst.name + ".docarchive-tmp")
    try:
        shutil.copy2(long_path(src), long_path(tmp))
        if expected_sha is not None and sha256_file(tmp) != expected_sha:
            raise IOError(f"hash mismatch after copy: {src} -> {dst}")
        if os.path.exists(long_path(dst)):
            raise FileExistsError(str(dst))
        os.rename(long_path(tmp), long_path(dst))
    except BaseException:
        try:
            _force_remove(tmp)
        except OSError:
            pass
        raise
    try:
        changed = file_sig(src) != sig0
    except OSError:
        changed = True
    if changed:  # re-saved/replaced during the copy: the source was not touched, drop our copy
        _force_remove(dst)
        raise FileChanged(str(src))
    try:
        os.remove(long_path(src))
    except BaseException:
        # the delete may or may not have happened: drop our copy only if the very same source file is still
        # there (an interrupt right after the delete, or a new file saved under that name, must not cost the
        # only remaining copy of what we moved)
        try:
            still_there = file_sig(src) == sig0
        except OSError:
            still_there = False
        if still_there:
            try:
                _force_remove(dst)
            except OSError:
                pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    os.makedirs(long_path(path.parent), exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(long_path(tmp), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(long_path(tmp), long_path(path))
