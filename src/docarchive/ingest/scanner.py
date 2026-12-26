"""Full reconcile of a root: new / changed / moved / missing. Safe to interrupt and re-run (state per file in DB)."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config, Root
from ..db import log_event
from ..paths import file_id, is_ignored_dir, is_supported, long_path, rel_posix, safe_name, sha256_file, strip_long
from .pipeline import index_file, mark_missing, relocate_document


@dataclass
class ScanStats:
    seen: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    moved: int = 0
    missing: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def walk_supported(root: Path, skip: set[Path] | None = None, errors: list | None = None):
    """Supported files under root. Folders that cannot be read are reported in `errors` (as paths), so the
    caller does not mistake their documents for deleted ones."""
    skip = {s.resolve() for s in (skip or set())}

    def onerror(e: OSError):
        if errors is not None:
            errors.append(Path(strip_long(e.filename or str(root))))

    for dirpath, dirnames, filenames in os.walk(long_path(root), onerror=onerror):
        dp = Path(strip_long(dirpath))
        dirnames[:] = [d for d in dirnames if not is_ignored_dir(d) and (dp / d).resolve() not in skip]
        for f in filenames:
            p = dp / f
            if is_supported(p):
                yield p


def _under(rel: str, prefixes: list[str]) -> bool:
    return any(p == "." or rel == p or rel.startswith(p + "/") for p in prefixes)


def ensure_target_root(cfg: Config, conn: sqlite3.Connection, root: Root) -> bool:
    """Does the root exist (after creating it if allowed)? A target root that was never used is created, as
    `check` promises ("처음 실행 때 만듦"). One that already has documents or notes is not: a missing folder then
    means an unplugged drive or a rename, and a new empty folder would mark every document missing."""
    if root.path.exists():
        return True
    if root.mode != "target":
        return False
    if conn.execute("SELECT 1 FROM documents WHERE root=? LIMIT 1", (root.name,)).fetchone():
        return False
    if (cfg.vault / safe_name(root.name)).exists():  # notes from before (DB lost and not yet restored)
        return False
    try:
        root.path.mkdir(parents=True)
    except OSError:
        return False
    return True


def scan_root(cfg: Config, conn: sqlite3.Connection, root: Root, progress=None, force: bool = False,
              lock=None) -> ScanStats:
    """lock: held per file, not for the whole scan (a first scan of a large root can take hours). Rows are
    re-read before moves/missing so a change made meanwhile (organize, undo) is respected."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    stats = ScanStats()
    if not ensure_target_root(cfg, conn, root):
        stats.errors.append(f"문서함 경로 없음: {root.path}")
        return stats
    skip = {cfg.vault, cfg.app_dir} | ({cfg.inbox} if cfg.inbox else set())
    current: dict[str, Path] = {}
    unreadable: list[Path] = []
    for p in walk_supported(root.path, skip, unreadable):
        current[rel_posix(root.path, p)] = p
    stats.seen = len(current)
    blind = []  # folders we could not list: their documents are neither moved nor missing this round
    for d in unreadable:
        try:
            blind.append(rel_posix(root.path, d))
        except ValueError:
            blind.append(".")
        stats.errors.append(f"폴더를 읽을 수 없음: {d}")
    with lock:
        rows = {r["rel_path"]: r for r in conn.execute("SELECT * FROM documents WHERE root=?", (root.name,))}
    gone = {rel: r for rel, r in rows.items() if rel not in current and not _under(rel, blind)}
    new = [rel for rel in current if rel not in rows]
    relocated: list[str] = []
    keep: set[str] = set()  # vanished docs we could not settle: not marked missing this round

    # moved/renamed: same NTFS file id first, then same size+hash among vanished docs
    by_fid = {r["file_id"]: r for r in gone.values() if r["file_id"]}
    for rel in list(new):
        p = current[rel]
        match = None
        try:
            st = os.stat(long_path(p))
            match = by_fid.get(file_id(st))
            if match is None:
                same_size = [r for r in gone.values() if r["size"] == st.st_size and r["sha256"]]
                if same_size:
                    sha = sha256_file(p)
                    match = next((r for r in same_size if r["sha256"] == sha), None)
            if match is not None and match["rel_path"] in gone:
                with lock:
                    fresh = conn.execute("SELECT * FROM documents WHERE doc_id=?", (match["doc_id"],)).fetchone()
                    if fresh is None or fresh["root"] != root.name or fresh["rel_path"] != match["rel_path"]:
                        continue  # moved by someone else meanwhile
                    relocate_document(cfg, conn, fresh, root, p)
                gone.pop(match["rel_path"], None)
                by_fid.pop(match["file_id"], None)
                new.remove(rel)
                relocated.append(rel)  # content may have changed too: index_file below re-checks the hash
                stats.moved += 1
        except Exception as e:  # locked/unreadable file: skip it, keep its possible old doc out of "missing"
            stats.errors.append(f"{rel}: {type(e).__name__}: {e}")
            log_event(conn, "scan_error", path=str(p), detail=f"{type(e).__name__}: {e}")
            if rel in new:
                new.remove(rel)
            if match is not None:
                keep.add(match["rel_path"])
            else:
                keep.update(r["rel_path"] for r in gone.values() if r["size"] == _size(p))

    todo = new + relocated + [rel for rel in current if rel in rows]
    relocated_set = set(relocated)
    for i, rel in enumerate(todo, 1):
        try:
            with lock:
                out = index_file(cfg, conn, root, current[rel], force=force, verify_hash=rel in relocated_set)
            setattr(stats, out.action, getattr(stats, out.action) + 1)
        except Exception as e:  # one bad file must not stop the scan
            stats.errors.append(f"{rel}: {type(e).__name__}: {e}")
            log_event(conn, "scan_error", path=str(current[rel]), detail=str(e))
        if progress:
            progress(i, len(todo), rel)

    for rel, r in gone.items():
        if rel in keep:
            continue
        try:
            with lock:
                fresh = conn.execute("SELECT * FROM documents WHERE doc_id=?", (r["doc_id"],)).fetchone()
                if fresh is None or fresh["root"] != root.name or fresh["rel_path"] != rel \
                        or os.path.exists(long_path(root.path / Path(rel))):
                    continue  # moved by the organizer meanwhile, or back already
                mark_missing(cfg, conn, fresh)
            stats.missing += 1
        except Exception as e:
            stats.errors.append(f"{rel}: {type(e).__name__}: {e}")
    with lock:
        log_event(conn, "scan_done", path=str(root.path), detail=stats.__dict__ | {"errors": stats.errors[:20]})
    return stats


def _size(p: Path) -> int | None:
    try:
        return os.stat(long_path(p)).st_size
    except OSError:
        return None


def handle_path_event(cfg: Config, conn: sqlite3.Connection, path: Path) -> str | None:
    """Incremental update for one path from the file watcher (created/modified/deleted)."""
    for root in cfg.roots:
        try:
            path.resolve().relative_to(root.path.resolve())
        except ValueError:
            continue
        rel = rel_posix(root.path, path)
        if os.path.exists(long_path(path)):
            if not is_supported(path):
                return None
            row = conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?", (root.name, rel)).fetchone()
            if row is None:
                st = os.stat(long_path(path))
                cand = conn.execute("SELECT * FROM documents WHERE root=? AND file_id=?", (root.name, file_id(st))).fetchone()
                if cand is not None and not os.path.exists(long_path(root.path / Path(cand["rel_path"]))):
                    relocate_document(cfg, conn, cand, root, path)
                    index_file(cfg, conn, root, path, verify_hash=True)  # renamed and edited at once
                    return "moved"
            return index_file(cfg, conn, root, path).action
        row = conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?", (root.name, rel)).fetchone()
        if row is not None:
            mark_missing(cfg, conn, row)
            return "missing"
        return None
    return None
