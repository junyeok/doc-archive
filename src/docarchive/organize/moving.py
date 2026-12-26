"""Moving archived files and folders inside a root, keeping notes and the move journal right (분류대기 -> a folder)."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from ..config import Config, Root
from ..db import now_iso
from ..ingest.pipeline import free_path, index_file, relocate_document
from ..paths import file_sig, is_ignored_dir, is_supported, long_path, rel_posix, safe_filename, safe_move, strip_long, unique_path


def _journaled(conn, batch: str, doc_id, src: Path, dst: Path, sha, reason: str) -> None:
    sig = file_sig(src)
    move_id = conn.execute(
        "INSERT INTO moves(batch_id, doc_id, src, dst, sha256, state, detail, ts) VALUES (?,?,?,?,?,?,?,?)",
        (batch, doc_id, str(src), str(dst), sha, "planned", reason, now_iso())).lastrowid
    try:
        safe_move(src, dst, expected_sig=sig)
    except Exception as e:
        conn.execute("UPDATE moves SET state='failed', detail=? WHERE id=?", (f"{type(e).__name__}: {e}", move_id))
        raise
    conn.execute("UPDATE moves SET state='done' WHERE id=?", (move_id,))


def move_doc(cfg: Config, conn: sqlite3.Connection, row, root: Root, dst_dir: Path, batch: str, reason: str,
             name: str | None = None) -> Path:
    """Move one archived file into dst_dir (an absolute folder in the same root), as `name` if given (undo puts back
    the name it had); its note follows."""
    src = root.path / Path(row["rel_path"])
    if not os.path.exists(long_path(src)):
        raise FileNotFoundError(f"파일이 없습니다: {src}")
    dst = free_path(conn, root, dst_dir / safe_filename(name or src.name))
    _journaled(conn, batch, row["doc_id"], src, dst, row["sha256"], reason)
    relocate_document(cfg, conn, row, root, dst)
    return dst


def move_folder(cfg: Config, conn: sqlite3.Connection, root: Root, folder: Path, dst_parent: Path, batch: str,
                reason: str) -> tuple[Path, list[str]]:
    """Move a whole archived folder under dst_parent, keeping its inner structure. (new folder, files left behind)"""
    if not os.path.isdir(long_path(folder)):
        raise FileNotFoundError(f"폴더가 없습니다: {folder}")
    from ..ingest.inbox import unit_destination
    dst = unit_destination(dst_parent, folder.name)
    left: list[str] = []
    for dirpath, dirnames, filenames in os.walk(long_path(folder)):
        dp = Path(strip_long(dirpath))
        dirnames[:] = [d for d in dirnames if not is_ignored_dir(d)]
        for fn in filenames:
            f = dp / fn
            if not is_supported(f):
                continue
            target = dst / Path(rel_posix(folder, f))
            row = conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?",
                               (root.name, rel_posix(root.path, f))).fetchone()
            try:
                _journaled(conn, batch, row["doc_id"] if row else None, f, unique_path(target),
                           row["sha256"] if row else None, reason)
            except (OSError, Exception) as e:
                left.append(f"{fn}: {type(e).__name__}")
                continue
            moved_to = target if os.path.exists(long_path(target)) else None
            try:
                if row is not None and moved_to is not None:
                    relocate_document(cfg, conn, row, root, moved_to)
                elif moved_to is not None:
                    index_file(cfg, conn, root, moved_to)
            except Exception:
                pass  # moved and journaled; the next scan re-links it by file id
    from ..ingest.inbox import _prune_tree
    _prune_tree(folder)
    return dst, left
