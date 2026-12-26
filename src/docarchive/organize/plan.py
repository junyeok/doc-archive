"""Reorganize originals: rules + metadata -> plan (preview) -> execute only chosen items -> undo by batch.

Safety: nothing moves without an executed plan whose rules version is approved; every move is journaled in `moves`
before it happens (planned -> done/failed), files are never deleted or overwritten, locked files are skipped."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from pathlib import Path, PurePosixPath

from ..config import Config
from ..db import log_event, now_iso, transaction
from ..ingest.pipeline import relocate_document
from ..paths import FileChanged, file_id, file_sig, long_path, rel_posix, safe_move, unique_path
from . import rules as rules_mod
from .fs import resolve_dir, same_folder


def make_plan(cfg: Config, conn: sqlite3.Connection, version: int) -> dict:
    """Which documents the rules file elsewhere. A plan item moves the note to its new 분류 folder; an original moves
    only when it is in the target root (what came in through the inbox). The existing archive's originals stay."""
    from .classes import clean_class
    rs = rules_mod.get(conn, version)
    if rs is None:
        raise KeyError(f"규칙 버전 {version} 없음")
    ruleset = rs["rules"]
    roots = ruleset.get("roots") or [r.name for r in cfg.roots]
    plan_id = "plan-" + uuid.uuid4().hex[:10]
    items = []
    rows = conn.execute(
        "SELECT d.doc_id, d.root, d.rel_path, d.ext, d.class_dir, m.customer, m.project, m.doc_type, m.year "
        "FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id WHERE d.status<>'missing' ORDER BY d.root, d.rel_path"
    ).fetchall()
    known_roots = {r.name for r in cfg.roots}
    for r in rows:
        if r["root"] not in roots or r["root"] not in known_roots:
            continue
        meta = {k: r[k] for k in ("customer", "project", "doc_type", "year")}
        hit = rules_mod.target_for(ruleset, r["rel_path"], r["ext"] or "", meta)
        folder = clean_class(cfg, hit[0]) if hit else None
        if folder is None or (r["class_dir"] and same_folder(folder, r["class_dir"])):
            continue
        items.append((plan_id, r["doc_id"], r["root"], r["class_dir"] or "", folder, f"규칙 '{hit[1]}'", "proposed"))
    with transaction(conn):
        conn.execute("INSERT INTO plans(plan_id, rules_version, created_at, state) VALUES (?,?,?,?)",
                     (plan_id, version, now_iso(), "draft"))
        conn.executemany("INSERT INTO plan_items(plan_id, doc_id, root, src_rel, dst_rel, reason, state) "
                         "VALUES (?,?,?,?,?,?,?)", items)
    return get_plan(conn, plan_id)


def get_plan(conn: sqlite3.Connection, plan_id: str) -> dict:
    p = conn.execute("SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
    if p is None:
        raise KeyError(plan_id)
    items = [dict(r) for r in conn.execute(
        "SELECT pi.*, d.rel_path AS name FROM plan_items pi LEFT JOIN documents d ON d.doc_id=pi.doc_id "
        "WHERE pi.plan_id=? ORDER BY pi.id", (plan_id,))]
    for i in items:
        i["name"] = PurePosixPath(i["name"] or "").name
    new_dirs = sorted({i["dst_rel"] for i in items})
    return {"plan_id": plan_id, "rules_version": p["rules_version"], "created_at": p["created_at"], "state": p["state"],
            "items": items, "summary": {"moves": len(items), "folders": new_dirs[:200],
                                        "by_state": _count(items, "state")}}


def _count(items, key):
    out: dict[str, int] = {}
    for i in items:
        out[i[key]] = out.get(i[key], 0) + 1
    return out


def execute(cfg: Config, conn: sqlite3.Connection, plan_id: str, item_ids: list[int] | None = None,
            lock=None) -> dict:
    """lock: taken per item (searches can run between moves); the caller keeps the background worker paused."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    with lock:
        return_value = _execute_prepare(conn, plan_id, item_ids)
    items, batch = return_value
    done = skipped = failed = 0
    emptied: set[Path] = set()
    version = conn.execute("SELECT rules_version FROM plans WHERE plan_id=?", (plan_id,)).fetchone()[0]
    stopped = False
    for it in items:
        with lock:
            rs = rules_mod.get(conn, version)
            if rs is None or not rs["approved"]:  # approval withdrawn meanwhile: stop here
                stopped = True
                break
            state, detail = _move_one(cfg, conn, it, batch)
            conn.execute("UPDATE plan_items SET state=?, detail=?, batch_id=? WHERE id=?",
                         (state if state != "busy" else "proposed", detail, batch if state == "done" else None, it["id"]))
        if state == "done":
            done += 1
        elif state in ("skipped", "busy"):
            skipped += 1
        else:
            failed += 1
    with lock:
        left = conn.execute("SELECT COUNT(*) FROM plan_items WHERE plan_id=? AND state='proposed'", (plan_id,)).fetchone()[0]
        conn.execute("UPDATE plans SET state=? WHERE plan_id=?", ("executed" if not left else "draft", plan_id))
        log_event(conn, "organize_executed", detail={"plan": plan_id, "batch": batch, "done": done, "skipped": skipped,
                                                     "failed": failed})
        return {"batch_id": batch, "done": done, "skipped": skipped, "failed": failed, "stopped": stopped,
                "plan": get_plan(conn, plan_id)}


def _execute_prepare(conn: sqlite3.Connection, plan_id: str, item_ids: list[int] | None):
    p = conn.execute("SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
    if p is None:
        raise KeyError(plan_id)
    rs = rules_mod.get(conn, p["rules_version"])
    if rs is None or not rs["approved"]:
        raise PermissionError("승인하지 않은 규칙으로 만든 계획은 실행할 수 없습니다")
    items = conn.execute("SELECT * FROM plan_items WHERE plan_id=? AND state='proposed' ORDER BY id", (plan_id,)).fetchall()
    if item_ids is not None:
        want = {int(i) for i in item_ids}
        items = [i for i in items if i["id"] in want]
    return items, "org-" + uuid.uuid4().hex[:10]


def _move_one(cfg: Config, conn: sqlite3.Connection, it, batch: str) -> tuple[str, str | None]:
    from .classes import set_class
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (it["doc_id"],)).fetchone()
    if row is None or row["status"] == "missing":
        return "skipped", "원본 파일이 없음"
    if (row["class_dir"] or "") != (it["src_rel"] or ""):
        return "skipped", "계획 이후 다른 곳으로 분류됨"
    try:
        set_class(cfg, conn, it["doc_id"], it["dst_rel"], source="rule", batch=batch, reason=it["reason"])
    except PermissionError:
        return "busy", "파일이 사용 중(닫고 다시 실행하면 옮김)"
    except FileChanged:
        return "busy", "처리 중 파일이 바뀜(다시 실행)"
    except Exception as e:
        return "failed", f"{type(e).__name__}: {e}"
    return "done", None


def undo(cfg: Config, conn: sqlite3.Connection, batch_id: str, lock=None, upto: int | None = None) -> dict:
    """Put a batch back where it was filed (rules, grouped subjects, the AI's or the user's filing)."""
    from .classes import undo_batch
    if batch_id.startswith("inbox-"):
        raise ValueError("입력 폴더로 들어온 것 자체는 되돌리지 않습니다(다시 들어오기만 함)")
    return undo_batch(cfg, conn, batch_id, lock=lock, upto=upto)


def batches(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    from .classes import batches as class_batches
    return class_batches(conn, limit)


def _root_of(cfg: Config, p: Path):
    for r in cfg.roots:
        try:
            Path(os.path.abspath(p)).relative_to(os.path.abspath(r.path))
            return r
        except ValueError:
            continue
    return None


def _prune_empty(d: Path, stop: set[Path]) -> None:
    """Remove folders the organizer emptied (never a root, never a folder with anything left in it)."""
    stop = {Path(os.path.abspath(s)) for s in stop}
    d = Path(os.path.abspath(d))
    while d not in stop and any(s in d.parents for s in stop):
        try:
            os.rmdir(long_path(d))
        except OSError:
            return
        d = d.parent
