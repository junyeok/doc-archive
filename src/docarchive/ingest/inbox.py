"""Inbox flow (기본 방식): everything dropped into the inbox ends up archived in the target root, with a note, and
searchable; the inbox is emptied. Deciding the folder never blocks archiving: what the organizer is unsure about goes
to <target>/분류대기 (archived and searchable) and is placed later, by the AI when it answers again or by the user.

- a file: convert (other types and unreadable documents get a name-only note) -> decide folder -> move -> note
- a folder: one unit. Its folder is decided once from its name and contents, then every file in it (any type) moves
  there keeping the inner structure. Files locked on the first pass follow later into the same place.

Invariant: at every step the original exists in exactly one place (inbox, target root, or the move journal's dst).
"""
from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from ..config import Config
from ..convert import ConvertError, ConvertResult, Section, convert_file, name_only
from ..db import add_review, log_event, now_iso
from ..paths import (IGNORED_NAMES, FileChanged, file_sig, is_document, is_ignored_dir, is_supported, long_path,
                     rel_posix, safe_filename, safe_move, sha256_file, strip_long, unique_path)
from .pipeline import free_path, index_file

PENDING_DIR = "분류대기"               # inside the target root: archived, searchable, waiting for a better folder
LEGACY_DIRS = ("분류대기", "확인필요")  # inbox sub-folders of earlier versions: their files are taken in again
FOLDER_QUIET = 30.0                   # an empty folder is removed after this long (a copy into it may be starting)


@dataclass
class Placement:
    rel_dir: str | None          # folder under the target root (posix); None = needs a human (분류대기)
    confidence: float = 1.0
    reason: str = ""
    project: str | None = None
    meta: dict | None = None     # customer / project / doc_type / year found while deciding (saved after indexing)
    suggested_dir: str | None = None  # best guess shown to the user when rel_dir is None
    confirms: tuple[str, ...] = ()    # meta fields the user confirms by accepting suggested_dir (from a rule)


# placer(cfg, conn, src_path, result) -> Placement. S4 plugs the AI organizer in here.
Placer = Callable[[Config, sqlite3.Connection, Path, ConvertResult], Placement]


def default_placer(cfg: Config, conn: sqlite3.Connection, src: Path, result: ConvertResult) -> Placement:
    inbox_rel_dir = PurePosixPath(rel_posix(cfg.inbox, src)).parent  # keep the user's sub-folders under _신규
    parts = [cfg.inbox_default_folder] + [p for p in inbox_rel_dir.parts if p not in ("", ".")]
    return Placement(rel_dir="/".join(parts), confidence=1.0, reason="기본 폴더")


@dataclass
class InboxItem:
    path: str
    action: str   # waiting | duplicate | pending | moved | partial | locked | error
    detail: str = ""
    doc_id: str | None = None
    dst: str | None = None


BLOCKED_AFTER = 1800  # seconds a stable file may refuse reading before it counts as DRM-blocked, not just open
_REASON_NOTE = re.compile(r".+\.[A-Za-z0-9]{1,6}\.사유\.txt$")  # what earlier versions wrote: '보고서.docx.사유.txt'


def _our_reason_note(p: Path) -> bool:
    """A note an earlier version left next to a parked file; a user's own '퇴사.사유.txt' is a document."""
    try:
        return bool(_REASON_NOTE.match(p.name)) and os.path.getsize(long_path(p)) < 4096
    except OSError:
        return False


def _linked(e) -> bool:
    """A symbolic link or an NTFS junction: never walked into or moved (it may point into an archive whose originals
    must stay where they are)."""
    try:
        return e.is_symlink() or bool(getattr(e, "is_junction", lambda: False)())
    except OSError:
        return True


def _inbox_items(inbox: Path) -> list[Path]:
    """Top-level files and folders of the inbox (a folder is one unit). The 분류대기/확인필요 sub-folders of earlier
    versions are opened up: what waits there is taken in again (their .사유.txt notes are dropped)."""
    items: list[Path] = []
    for e in _scan(inbox):
        p = inbox / e.name
        if _linked(e):
            continue
        if _is_dir(e):
            if is_ignored_dir(e.name):
                continue
            if e.name in LEGACY_DIRS:
                for e2 in _scan(p):
                    q = p / e2.name
                    if _linked(e2):
                        continue
                    if _our_reason_note(q):
                        _remove_quiet(q)
                    elif _is_dir(e2):
                        if not is_ignored_dir(e2.name):
                            items.append(q)
                    elif is_supported(q):
                        items.append(q)
                continue
            items.append(p)
        elif is_supported(p):
            items.append(p)
    return items


def _scan(d: Path) -> list:
    try:
        with os.scandir(long_path(d)) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def _is_dir(e) -> bool:
    try:
        return e.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _remove_quiet(p: Path) -> None:
    try:
        os.remove(long_path(p))
    except OSError:
        pass


def _tree_files(d: Path) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(long_path(d)):
        dp = Path(strip_long(dirpath))
        dirnames[:] = sorted(x for x in dirnames if not is_ignored_dir(x) and not _is_link(Path(dirpath) / x))
        out += [dp / f for f in sorted(filenames) if is_supported(dp / f) and not _is_link(Path(dirpath) / f)]
    return out


def _is_link(p: Path) -> bool:
    return os.path.islink(p) or bool(getattr(os.path, "isjunction", lambda x: False)(p))


def _prune_tree(d: Path) -> bool:
    """Remove the folders of a moved unit, deepest first: only empty ones (system clutter such as Thumbs.db does not
    keep a folder alive). True when `d` itself is gone."""
    dirs = []
    for dirpath, dirnames, filenames in os.walk(long_path(d)):
        dirnames[:] = [x for x in dirnames if not _is_link(Path(dirpath) / x)]  # a link's target is not ours
        dirs.append(dirpath)
        for f in filenames:
            if f.lower() in IGNORED_NAMES or f.startswith("._"):
                _remove_quiet(Path(strip_long(dirpath)) / f)
    for dirpath in reversed(dirs):  # deepest first
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    return not os.path.exists(long_path(d))


def _is_stable(conn: sqlite3.Connection, path: Path, seconds: float, now: float) -> bool:
    st = os.stat(long_path(path))
    key = str(path)  # no normalization: NFC and NFD names are different files on NTFS
    row = conn.execute("SELECT size, mtime, since FROM inbox_seen WHERE path=?", (key,)).fetchone()
    if row is None or row["size"] != st.st_size or row["mtime"] != st.st_mtime:
        conn.execute("INSERT OR REPLACE INTO inbox_seen(path, size, mtime, since) VALUES (?,?,?,?)",
                     (key, st.st_size, st.st_mtime, now))
        return seconds <= 0
    return now - row["since"] >= seconds


def _forget(conn, path: Path):
    conn.execute("DELETE FROM inbox_seen WHERE path=?", (str(path),))


def process_inbox(cfg: Config, conn: sqlite3.Connection, placer: Placer | None = None,
                  now: float | None = None, lock=None, on_item=None, stop=None,
                  limit: int | None = None) -> list[InboxItem]:
    """lock: held per file (the screen's organize actions can run between files).
    on_item(done, total, path, item): progress for the screen (item is None when work on `path` starts).
    stop(): True when 자동 정리 was switched off: the files not started yet wait.
    limit: at most this many items this call (the rest on the next one, so grouping runs in between)."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    if cfg.inbox is None:
        return []
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    placer = placer or default_placer
    now = time.time() if now is None else now
    target_root = cfg.root(cfg.inbox_target_root)
    with lock:
        if conn.execute("SELECT 1 FROM moves WHERE state='planned' LIMIT 1").fetchone():
            recover_interrupted_moves(conn)  # a lock from the last attempt may be gone now
        # an interrupted move that could not be settled yet (file locked): its source must not be taken in again
        unsettled = {r["src"].casefold() for r in conn.execute("SELECT src FROM moves WHERE state='planned'")}
    items = _inbox_items(cfg.inbox)
    out: list[InboxItem] = []
    for i, src in enumerate(items):
        if stop is not None and stop():
            break
        if limit is not None and i >= limit:
            break
        if on_item:
            on_item(i, len(items), src, None)
        if os.path.isdir(long_path(src)):
            item = _process_folder(cfg, conn, src, target_root, placer, lock, now, unsettled)
        elif str(src).casefold() in unsettled:
            item = InboxItem(str(src), "waiting", "중단된 이동 복구 대기(파일 잠김)")
        else:
            with lock:
                item = _guarded(src, conn, lambda: _process_file(cfg, conn, src, target_root, placer, now, lock))
        out.append(item)
        if on_item:
            on_item(i + 1, len(items), src, item)
    for d in LEGACY_DIRS:  # emptied folders of an earlier version
        try:
            os.rmdir(long_path(cfg.inbox / d))
        except OSError:
            pass
    return out


@contextlib.contextmanager
def _unlocked(lock):
    """Let go of the worker lock for a while (an AI call), taking it back after. A no-op without a real lock."""
    if lock is None or not hasattr(lock, "release"):
        yield
        return
    lock.release()
    try:
        yield
    finally:
        lock.acquire()


def _guarded(src: Path, conn: sqlite3.Connection, fn) -> InboxItem:
    try:
        return fn()
    except FileChanged:  # re-saved while we worked on it: leave it, the stability check starts over
        _forget(conn, src)
        return InboxItem(str(src), "waiting", "처리 중 파일이 바뀜(다음 회차에 다시)")
    except PermissionError as e:  # open in Word, AV scan, etc.: try again next round
        return InboxItem(str(src), "locked", f"사용 중(닫으면 처리): {e}")
    except FileNotFoundError:  # taken away meanwhile
        _forget(conn, src)
        return InboxItem(str(src), "error", "처리 중 파일이 사라짐")
    except Exception as e:
        log_event(conn, "inbox_error", path=str(src), detail=f"{type(e).__name__}: {e}")
        return InboxItem(str(src), "error", f"{type(e).__name__}: {e}")


def _convert(src: Path, cfg: Config) -> ConvertResult:
    """Documents by their text; other types, and documents we cannot read, by name (archived either way)."""
    try:
        return convert_file(src, cfg)
    except ConvertError as e:
        return name_only(src, f"내용을 읽지 못함: {e}")


def _existing_copy(cfg: Config, conn: sqlite3.Connection, src: Path, sha: str) -> tuple[str, Path] | None:
    """An archived document with the same bytes that really exists (and is not this very file).
    If no candidate proves it but some could not be read (locked), raise PermissionError: retry next round."""
    unreadable = None
    for dup in conn.execute("SELECT doc_id, root, rel_path FROM documents WHERE sha256=? AND status IN ('ok','warning')",
                            (sha,)).fetchall():
        try:
            existing = cfg.root(dup["root"]).path / Path(dup["rel_path"])
        except KeyError:
            continue
        try:
            os.stat(long_path(existing))
        except FileNotFoundError:
            continue  # really gone
        except OSError as e:
            unreadable = e  # share hiccup / access denied: we do not know
            continue
        try:
            if os.path.samefile(long_path(existing), long_path(src)):
                continue  # inbox overlaps a root: never delete the only copy
        except OSError as e:
            unreadable = e
            continue
        try:
            if sha256_file(existing) == sha:
                return dup["doc_id"], existing
        except OSError as e:
            unreadable = e  # this copy is locked right now; another candidate may still prove the duplicate
    if unreadable is not None:
        raise PermissionError(f"같은 내용의 보관본을 지금 읽을 수 없음(다음 회차에 다시): {unreadable}")
    return None


def _process_file(cfg: Config, conn: sqlite3.Connection, src: Path, target_root, placer: Placer,
                  now: float, lock=None) -> InboxItem:
    if not _is_stable(conn, src, cfg.stable_seconds, now):
        return InboxItem(str(src), "waiting", "복사가 끝났는지 확인하는 중(몇 초)")
    sig = file_sig(src)  # everything below is computed from this exact file; destructive steps re-check it
    try:
        sha = sha256_file(src)
    except PermissionError:
        seen = conn.execute("SELECT since FROM inbox_seen WHERE path=?", (str(src),)).fetchone()
        if seen is None or now - seen["since"] < BLOCKED_AFTER:
            raise  # most often still open in Word: tried again next round
        sha = None  # reading stays refused (a DRM agent): archived by name, not compared for duplicates
    hit = _existing_copy(cfg, conn, src, sha) if sha is not None else None
    if hit is not None:
        doc_id, existing = hit
        if file_sig(src) != sig:
            raise FileChanged(str(src))
        os.remove(long_path(src))
        _forget(conn, src)
        _close_legacy(conn, src)
        log_event(conn, "inbox_duplicate", doc_id=doc_id, path=str(src), detail=str(existing))
        return InboxItem(str(src), "duplicate", f"이미 보관됨: {existing}", doc_id, str(existing))

    result = _convert(src, cfg) if sha is not None else name_only(src, "내용을 읽지 못함: 읽기가 막힌 파일(DRM 등)")
    with _unlocked(lock):  # the AI reads without the worker lock (seconds to a minute on a small GPU)
        placement = placer(cfg, conn, src, result)
    if file_sig(src) != sig:
        raise FileChanged(str(src))
    from ..organize.fs import resolve_dir  # existing folders keep their real names ([2025] A식품, SAMSUNG)
    rel_dir = resolve_dir(target_root.path, placement.rel_dir) if placement.rel_dir else None
    pending = rel_dir is None
    dst = free_path(conn, target_root, target_root.path / Path(rel_dir or PENDING_DIR) / safe_filename(src.name))
    move_id = _journal(conn, f"inbox-{uuid.uuid4().hex[:12]}", src, dst, sha, placement.reason)
    _move(conn, move_id, src, dst, sha, sig)
    _forget(conn, src)
    _close_legacy(conn, src)
    cls = _class_of(rel_dir)
    try:
        out = index_file(cfg, conn, target_root, dst, sha=sha, result=result, expect_sig=sig, class_dir=cls)
    except Exception as e:
        # the original is safely in its new place; the next scan will index it. Leave a trace for the user.
        add_review(conn, "index_failed", path=str(dst), reason=f"{type(e).__name__}: {e}")
        if pending:  # still listed in 분류 대기 (by path; the next scan gives it its note)
            add_review(conn, "classify", path=str(dst), reason=placement.reason, payload=_pending_payload(placement))
        log_event(conn, "inbox_moved", path=str(dst), detail={"from": str(src), "reason": placement.reason,
                                                                "index_error": f"{type(e).__name__}: {e}"})
        return InboxItem(str(src), "moved", f"{placement.reason} (노트는 다음 스캔에서)", None, str(dst))
    conn.execute("UPDATE moves SET doc_id=? WHERE id=?", (out.doc_id, move_id))
    if cls:
        conn.execute("UPDATE documents SET class_dir=?, class_source=? WHERE doc_id=?",
                     (cls, "rule" if placement.reason.startswith("정리 기준") else "ai", out.doc_id))
    _after_placed(cfg, conn, out.doc_id, placement)
    if pending:
        add_review(conn, "classify", path=str(dst), doc_id=out.doc_id, reason=placement.reason,
                   payload=_pending_payload(placement, sha=sha))
    log_event(conn, "inbox_moved", doc_id=out.doc_id, path=str(dst), detail={"from": str(src), "reason": placement.reason})
    return InboxItem(str(src), "pending" if pending else "moved", placement.reason, out.doc_id, str(dst))


def _class_of(rel_dir: str | None) -> str | None:
    """The 분류 of a file placed in the target root: its folder, unless that is a waiting place (_신규, 분류대기)."""
    if not rel_dir or rel_dir == "." or PurePosixPath(rel_dir).parts[0] in (PENDING_DIR, "_신규", "확인필요"):
        return None
    return rel_dir


def _pending_payload(placement: Placement, **extra) -> dict:
    return {"suggestion": placement.suggested_dir, "project": placement.project,
            "confidence": round(placement.confidence, 2), "meta": placement.meta,
            "confirms": list(placement.confirms), **extra}


def _journal(conn, batch: str, src: Path, dst: Path, sha: str | None, reason: str) -> int:
    return conn.execute("INSERT INTO moves(batch_id, src, dst, sha256, state, detail, ts) VALUES (?,?,?,?,?,?,?)",
                        (batch, str(src), str(dst), sha, "planned", reason, now_iso())).lastrowid


def _move(conn, move_id: int, src: Path, dst: Path, sha: str | None, sig) -> None:
    try:
        safe_move(src, dst, sha, expected_sig=sig)
    except Exception as e:
        both = _exists3(src) != "no" and _exists3(dst) != "no"  # copy made but source not removed (or unknown)
        conn.execute("UPDATE moves SET state=?, detail=? WHERE id=?",
                     ("planned" if both else "failed", f"{type(e).__name__}: {e}", move_id))
        raise
    conn.execute("UPDATE moves SET state='done' WHERE id=?", (move_id,))


def _close_legacy(conn, src: Path) -> None:
    """An entry an earlier version left for a file parked in 입력/분류대기 or 입력/확인필요: the file is archived now."""
    conn.execute("UPDATE review SET resolved=1 WHERE path=? AND resolved=0 AND kind IN ('classify','inbox_failed')",
                 (str(src),))


# ---------------------------------------------------------------- folders: one unit each

def folder_digest(cfg: Config, folder: Path, files: list[Path], *, read: int = 3) -> ConvertResult:
    """What the organizer sees of a folder: its name, the files in it and the opening text of a few documents."""
    rels = [rel_posix(folder, f) for f in files]
    listing = "\n".join(f"- {r}" for r in rels[:40]) + (f"\n- ...(모두 {len(rels)}개)" if len(rels) > 40 else "")
    parts = [Section(md=f"폴더 안의 파일 {len(rels)}개:\n{listing}")]
    docs = [f for f in files if is_document(f)]
    for f in sorted(docs, key=lambda x: _size_or(x, 1 << 62))[:read]:
        if _size_or(f, 1 << 62) > 30 * 1024 * 1024:
            continue
        try:
            text = convert_file(f, cfg).plain_text()
        except Exception:
            continue
        if text.strip():
            parts.append(Section(heading=rel_posix(folder, f), md=text[:500]))
    newest = max((_mtime_or(f) for f in files), default=0)
    from datetime import datetime
    return ConvertResult(converter="folder", sections=parts, title=folder.name,
                         modified=datetime.fromtimestamp(newest).astimezone().isoformat(timespec="seconds") if newest else None)


def _size_or(p: Path, default: int) -> int:
    try:
        return os.path.getsize(long_path(p))
    except OSError:
        return default


def _mtime_or(p: Path) -> float:
    try:
        return os.path.getmtime(long_path(p))
    except OSError:
        return 0.0


def _tree_stable(conn, folder: Path, files: list[Path], seconds: float, now: float) -> bool:
    """A folder being copied keeps changing: its file count, total size or newest time."""
    total = sum(_size_or(f, 0) for f in files) + len(files)  # the count is in it: a new empty file changes it too
    newest = max((_mtime_or(f) for f in files), default=0.0)
    key = str(folder) + os.sep
    row = conn.execute("SELECT size, mtime, since FROM inbox_seen WHERE path=?", (key,)).fetchone()
    if row is None or row["size"] != total or row["mtime"] != newest:
        conn.execute("INSERT OR REPLACE INTO inbox_seen(path, size, mtime, since) VALUES (?,?,?,?)",
                     (key, total, newest, now))
        return seconds <= 0
    return now - row["since"] >= seconds


def _process_folder(cfg: Config, conn: sqlite3.Connection, src: Path, target_root, placer: Placer, lock, now: float,
                    unsettled: set) -> InboxItem:
    with lock:
        unit = conn.execute("SELECT * FROM inbox_units WHERE src=?", (str(src),)).fetchone()
    files = _tree_files(src)
    if any(str(f).casefold() in unsettled for f in files):
        return InboxItem(str(src), "waiting", "중단된 이동 복구 대기(파일 잠김)")
    if not files:
        quiet = now - _mtime_or(src) >= FOLDER_QUIET
        if (unit is not None or quiet) and _prune_tree(src):
            with lock:
                conn.execute("DELETE FROM inbox_units WHERE src=?", (str(src),))
                conn.execute("DELETE FROM inbox_seen WHERE path=?", (str(src) + os.sep,))
            return InboxItem(str(src), "moved", "빈 폴더를 정리함")
        return InboxItem(str(src), "waiting", "빈 폴더(복사가 시작되는 중일 수 있음)" if not quiet else
                         "폴더에 남은 파일이 있음(숨김·임시 파일)")
    shas: dict[Path, str] = {}
    if unit is None:
        with lock:
            item = _guarded(src, conn, lambda: _start_unit(cfg, conn, src, files, target_root, placer, now, shas,
                                                            lock))
        if item is not None:
            return item
        with lock:
            unit = conn.execute("SELECT * FROM inbox_units WHERE src=?", (str(src),)).fetchone()
        if unit is None:
            return InboxItem(str(src), "error", "폴더 위치를 정하지 못함")
    dst_dir = Path(unit["dst"])
    batch = f"inbox-{uuid.uuid4().hex[:12]}"
    moved, left = 0, []
    for f in files:
        rel = Path(rel_posix(src, f))
        with lock:
            r = _guarded(f, conn, lambda f=f, rel=rel: _move_unit_file(cfg, conn, f, target_root, dst_dir / rel,
                                                                       batch, unit["reason"] or "", shas.get(f)))
        if r is None:
            moved += 1
        else:
            left.append(f"{f.name}: {r.detail}")
    gone = _prune_tree(src)
    with lock:
        if gone:
            conn.execute("DELETE FROM inbox_units WHERE src=?", (str(src),))
            conn.execute("DELETE FROM inbox_seen WHERE path=?", (str(src) + os.sep,))
            _close_legacy(conn, src)
        log_event(conn, "inbox_folder", path=str(dst_dir), detail={"from": str(src), "moved": moved, "left": left[:20]})
    pending = PurePosixPath(rel_posix(target_root.path, dst_dir)).parts[:1] == (PENDING_DIR,)
    if left:
        return InboxItem(str(src), "partial", f"{moved}개 옮김, {len(left)}개 남음(사용 중이면 닫은 뒤 자동으로 따라감): "
                         + "; ".join(left[:3]), dst=str(dst_dir))
    return InboxItem(str(src), "pending" if pending else "moved", f"폴더째 {moved}개 · {unit['reason'] or ''}".rstrip(" ·"),
                     dst=str(dst_dir))


def _start_unit(cfg, conn, src: Path, files: list[Path], target_root, placer: Placer, now: float, shas: dict,
                lock=None):
    """Decide where the folder goes (once). None when decided, else an InboxItem saying why not yet."""
    if not _tree_stable(conn, src, files, cfg.stable_seconds, now):
        return InboxItem(str(src), "waiting", "복사가 끝났는지 확인하는 중(몇 초)")
    for f in files:
        sig = file_sig(f)
        shas[f] = (sig, sha256_file(f))
    if all(_existing_copy(cfg, conn, f, shas[f][1]) is not None for f in files):  # the same folder dropped again
        for f in files:  # each checked right before it goes: one re-saved meanwhile is a new version, kept
            if file_sig(f) != shas[f][0]:
                raise FileChanged(str(f))
            _remove_quiet(f)
        _prune_tree(src)
        log_event(conn, "inbox_duplicate", path=str(src), detail=f"폴더 안 {len(files)}개 모두 이미 보관됨")
        return InboxItem(str(src), "duplicate", f"폴더 안 {len(files)}개 모두 이미 보관됨")
    digest = folder_digest(cfg, src, files)
    with _unlocked(lock):  # the AI reads without the worker lock: the screen's actions go on meanwhile
        placement = placer(cfg, conn, src, digest)
    if not os.path.isdir(long_path(src)):
        raise FileNotFoundError(str(src))
    from ..organize.fs import resolve_dir
    rel_dir = resolve_dir(target_root.path, placement.rel_dir) if placement.rel_dir else None
    dst = unit_destination(target_root.path / Path(rel_dir or PENDING_DIR), src.name)
    conn.execute("INSERT INTO inbox_units(src, dst, reason, ts) VALUES (?,?,?,?)",
                 (str(src), str(dst), placement.reason, now_iso()))
    if rel_dir is None:
        add_review(conn, "classify", path=str(dst), reason=placement.reason,
                   payload=_pending_payload(placement, folder=True))
    return None


def unit_destination(parent: Path, name: str) -> Path:
    """Where a folder named `name` goes under `parent`: into `parent` itself when that already carries the name
    ('화재보험' placed in '영업/화재보험' joins it, not '영업/화재보험/화재보험'), else a new sub-folder."""
    from ..organize.fs import same_folder
    safe = safe_filename(name)
    if parent.name and same_folder(parent.name, safe):
        return parent
    return unique_path(parent / safe)


def _move_unit_file(cfg, conn, f: Path, root, target: Path, batch: str, reason: str, known: tuple | None):
    """Move one file of a unit and index it. None when done (raises like a single file: locked, changed, gone).
    known: (sig, sha) read when the unit was decided; a file changed since is hashed again."""
    sig = file_sig(f)
    sha = known[1] if known is not None and known[0] == sig else sha256_file(f)
    if file_sig(f) != sig:
        raise FileChanged(str(f))
    dst = free_path(conn, root, target)
    move_id = _journal(conn, batch, f, dst, sha, reason)
    _move(conn, move_id, f, dst, sha, sig)
    cls = _class_of(rel_posix(root.path, dst.parent))
    try:
        out = index_file(cfg, conn, root, dst, sha=sha, expect_sig=sig, class_dir=cls)
        conn.execute("UPDATE moves SET doc_id=? WHERE id=?", (out.doc_id, move_id))
        if cls:
            conn.execute("UPDATE documents SET class_dir=?, class_source='ai' WHERE doc_id=?", (cls, out.doc_id))
    except Exception as e:  # archived; the next scan makes the note
        add_review(conn, "index_failed", path=str(dst), reason=f"{type(e).__name__}: {e}")
    return None


def _after_placed(cfg: Config, conn: sqlite3.Connection, doc_id: str, placement: Placement) -> None:
    """Keep what the organizer learned (metadata, project). Best effort: the file is archived either way."""
    if not placement.meta and not placement.project:
        return
    try:
        from ..organize.meta import save_meta
        from ..organize.projects import set_doc_project
        meta = dict(placement.meta or {})
        if placement.project and not meta.get("project"):
            meta["project"] = placement.project  # otherwise 'make project notes' would undo this link
        if meta:
            save_meta(conn, doc_id, meta)
        if placement.project:
            set_doc_project(cfg, conn, doc_id, placement.project)
        if meta.get("summary") or meta.get("topic"):
            from .pipeline import rerender_note
            rerender_note(cfg, conn, doc_id)  # the AI's summary and subject into the note's properties
    except Exception as e:
        log_event(conn, "organize_meta_failed", doc_id=doc_id, detail=f"{type(e).__name__}: {e}")


def _exists3(p) -> str:
    """'yes' / 'no' / 'unknown' (os.path.exists would call an access error 'no')."""
    try:
        os.stat(long_path(p))
        return "yes"
    except FileNotFoundError:
        return "no"
    except OSError:
        return "unknown"


def recover_interrupted_moves(conn: sqlite3.Connection) -> int:
    """After a crash, settle 'planned' moves:
    dst only -> done; src only -> failed (nothing moved); both with the recorded hash -> the copy finished
    but the source was not deleted yet: delete the source, done; both but differing -> keep both, failed."""
    fixed = 0
    for m in conn.execute("SELECT * FROM moves WHERE state='planned'").fetchall():
        s3, d3 = _exists3(m["src"]), _exists3(m["dst"])
        if "unknown" in (s3, d3):
            continue  # cannot tell (share offline, access denied): decide later, never guess
        src_ok, dst_ok = s3 == "yes", d3 == "yes"
        state = "failed"
        if dst_ok and not src_ok:
            state = "done"
        elif dst_ok and src_ok and m["sha256"]:
            try:
                sig = file_sig(m["src"])
                if sha256_file(m["dst"]) == m["sha256"] and sha256_file(m["src"]) == m["sha256"] \
                        and file_sig(m["src"]) == sig:
                    os.remove(long_path(m["src"]))
                    state = "done"
            except OSError:
                state = "planned"  # still locked: try again at the next start
        if state != "planned":
            conn.execute("UPDATE moves SET state=?, detail=COALESCE(detail,'')||' (재시작 시 복구)' WHERE id=?",
                         (state, m["id"]))
            fixed += 1
    return fixed
