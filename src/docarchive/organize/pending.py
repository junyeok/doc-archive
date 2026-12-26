"""분류대기: what the organizer was unsure about is archived in <target>/분류대기 (with notes, searchable) and waits
for a better folder. The AI judges it again when it answers (automatically, or by '다시 판단'); the user can pick a
folder (the choice is kept as an example for the next decisions). A dropped folder waits as one unit."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath

from ..config import Config
from ..db import log_event, now_iso, under
from ..ingest.inbox import PENDING_DIR, _after_placed, _pending_payload, _tree_files, folder_digest
from ..ingest.pipeline import result_from_db
from ..paths import long_path, rel_posix
from .fs import resolve_dir, same_folder
from .meta import save_meta
from .placer import clean_folder, existing_folders
from .projects import set_doc_project


def _in_pending(rel: str) -> bool:
    return PurePosixPath(rel).parts[:1] == (PENDING_DIR,)


def _current(cfg: Config, conn: sqlite3.Connection, r) -> tuple[str, object]:
    """('file', document row) / ('folder', Path) for an open entry, or ('gone', None) when it no longer waits:
    taken away, or already moved out of 분류대기 (by the user in Explorer, an organize plan, ...)."""
    payload = json.loads(r["payload"] or "{}")
    root = cfg.root(cfg.inbox_target_root)
    if payload.get("folder"):
        p = Path(r["path"] or "")
        try:
            inside = _in_pending(rel_posix(root.path, p))
        except ValueError:
            inside = False
        return ("folder", p) if inside and os.path.isdir(long_path(p)) else ("gone", None)
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (r["doc_id"],)).fetchone() if r["doc_id"] else None
    if row is None and not r["doc_id"] and r["path"]:  # its note could not be made at first: found by its path
        try:
            row = conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?",
                               (root.name, rel_posix(root.path, Path(r["path"])))).fetchone()
        except ValueError:
            row = None
    if row is None or row["root"] != root.name or not _in_pending(row["rel_path"]) \
            or not os.path.exists(long_path(root.path / Path(row["rel_path"]))):
        return "gone", None
    return "file", row


def list_pending(cfg: Config, conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM review WHERE kind='classify' AND resolved=0 ORDER BY id DESC LIMIT 500").fetchall():
        kind, cur = _current(cfg, conn, r)
        if kind == "gone":
            continue  # only shown, never closed here: a dropped folder is listed before its files arrive (the worker
            # closes what is really gone when it judges again)
        payload = json.loads(r["payload"] or "{}")
        root = cfg.root(cfg.inbox_target_root)
        path = cur if kind == "folder" else root.path / Path(cur["rel_path"])
        out.append({"id": r["id"], "path": str(path), "name": Path(path).name + ("/" if kind == "folder" else ""),
                    "folder": kind == "folder", "doc_id": None if kind == "folder" else cur["doc_id"],
                    "files": len(_tree_files(Path(path))) if kind == "folder" else None,
                    "reason": r["reason"], "suggestion": payload.get("suggestion"), "project": payload.get("project"),
                    "confidence": payload.get("confidence"), "meta": payload.get("meta"), "exists": True, "ts": r["ts"]})
    return out


def folders(cfg: Config, conn: sqlite3.Connection) -> list[str]:
    if not cfg.inbox_target_root:
        return []
    from .classes import class_folders
    return class_folders(cfg, conn, limit=500)


def resolve(cfg: Config, conn: sqlite3.Connection, review_id: int, rel_dir: str) -> dict:
    """The user picked a folder: move the waiting file or folder there (its notes follow)."""
    r = conn.execute("SELECT * FROM review WHERE id=? AND kind='classify'", (review_id,)).fetchone()
    if r is None:
        raise KeyError(review_id)
    if r["resolved"]:
        raise ValueError("이미 처리한 항목입니다")
    from .classes import clean_class
    folder = clean_folder(rel_dir)
    folder = clean_class(cfg, folder, depth=None) if folder else None  # not the inbox, a root's mirror, a reserved one
    root = cfg.root(cfg.inbox_target_root)
    folder = resolve_dir(root.path, folder) if folder else None  # an existing folder keeps its real name
    if folder is None:
        raise ValueError("넣을 폴더를 문서함 안의 경로로 적어 주세요(분류대기·_신규는 안 됨)")
    kind, cur = _current(cfg, conn, r)
    if kind == "gone":
        conn.execute("UPDATE review SET resolved=1 WHERE id=?", (review_id,))
        raise FileNotFoundError("분류대기에 없습니다(이미 옮겨졌거나 지워짐)")
    payload = json.loads(r["payload"] or "{}")
    batch = f"user-{uuid.uuid4().hex[:10]}"
    dst, left = file_item(cfg, conn, kind, cur, folder, source="user", batch=batch, reason="분류대기에서 직접 지정")
    if left:
        raise PermissionError("사용 중이라 옮기지 못한 파일: " + ", ".join(left[:5]))
    if kind == "folder":
        doc_id, summary = None, cur.name
    else:
        doc_id = cur["doc_id"]
        _confirm_meta(cfg, conn, doc_id, payload, folder)
        meta = payload.get("meta") or {}
        summary = " · ".join(x for x in [PurePosixPath(dst.name).stem, meta.get("customer"), meta.get("doc_type")] if x)
    conn.execute("UPDATE review SET resolved=1 WHERE id=?", (review_id,))
    conn.execute("INSERT INTO examples(ts, summary, folder, doc_id) VALUES (?,?,?,?)",
                 (now_iso(), summary[:120], folder, doc_id))
    log_event(conn, "pending_resolved", doc_id=doc_id, path=str(dst), detail={"folder": folder})
    return {"doc_id": doc_id, "dst": str(dst), "folder": folder}


def file_item(cfg: Config, conn: sqlite3.Connection, kind: str, cur, folder: str, *, source: str, batch: str,
              reason: str) -> tuple[Path, list[str]]:
    """File a waiting document (or a waiting dropped folder, keeping its inner folders) under `folder`: notes and,
    in the target root, the originals move. Returns (where it went, files left behind because they are in use)."""
    from ..ingest.inbox import unit_destination
    from .classes import set_class
    root = cfg.root(cfg.inbox_target_root)
    if kind == "file":
        out = set_class(cfg, conn, cur["doc_id"], folder, source=source, batch=batch, reason=reason)
        return root.path / Path(out["rel"]), []
    unit_rel = rel_posix(root.path, cur)
    base = rel_posix(root.path, unit_destination(root.path / Path(folder), cur.name))
    left: list[str] = []
    # files of this folder still in the inbox (locked, still copying) follow it to its new place
    conn.execute("UPDATE inbox_units SET dst=? WHERE dst=?", (str(root.path / Path(base)), str(cur)))
    rows = conn.execute("SELECT doc_id, rel_path FROM documents WHERE root=? AND rel_path LIKE ? ESCAPE '\\' "
                        "AND status IN ('ok','warning')", (root.name, under(unit_rel))).fetchall()
    for row in rows:
        if PurePosixPath(row["rel_path"]).parts[:len(PurePosixPath(unit_rel).parts)] != PurePosixPath(unit_rel).parts:
            continue  # LIKE ignores ASCII case: 'a_1' is another folder
        inner = str(PurePosixPath(row["rel_path"]).parent.relative_to(unit_rel))
        target = base if inner == "." else f"{base}/{inner}"
        try:
            set_class(cfg, conn, row["doc_id"], target, source=source, batch=batch, reason=reason)
        except (PermissionError, OSError) as e:
            left.append(f"{PurePosixPath(row['rel_path']).name}: {type(e).__name__}")
    from ..ingest.inbox import _prune_tree
    _prune_tree(cur)
    return root.path / Path(base), left


def _confirm_meta(cfg: Config, conn: sqlite3.Connection, doc_id: str, payload: dict, folder: str) -> None:
    meta = dict(payload.get("meta") or {})
    if meta.get("customer"):
        fc = dict(meta.get("field_conf") or {})
        sug = payload.get("suggestion")
        if sug and same_folder(folder, sug) and "customer" in (payload.get("confirms") or []):
            fc["customer"] = 1.0  # the user accepted a rule's folder built from that customer: known from now on
        # any other choice says nothing sure about the customer: it is kept as sure as it was
        meta["field_conf"] = fc
    if payload.get("project") and not meta.get("project"):
        meta["project"] = payload["project"]
    if meta:
        save_meta(conn, doc_id, meta | {"source": meta.get("source", "rules")})
    if payload.get("project"):
        set_doc_project(cfg, conn, doc_id, payload["project"])


def rejudge(cfg: Config, conn: sqlite3.Connection, placer, review_id: int | None = None, limit: int | None = None,
            lock=None, after: int = 0, stop=None) -> dict:
    """Judge waiting items again (the AI answers now, rules were approved, folders were chosen meanwhile).
    Confident answers move the item; the others stay with the new suggestion. Stops when the AI does not answer.
    after/limit: items by id after `after`, `limit` of them; 'last_id' and 'more' say where to go on."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    with lock:
        q = "SELECT * FROM review WHERE kind='classify' AND resolved=0"
        if review_id is None:  # put back by 되돌리기: waits until the user files it (no AI decision over theirs)
            q += " AND COALESCE(payload, '') NOT LIKE '%\"held\": true%'"
        rows = conn.execute(q + " AND id=?", (review_id,)).fetchall() if review_id is not None else \
            conn.execute(q + " AND id>? ORDER BY id" + (f" LIMIT {int(limit)}" if limit else ""), (after,)).fetchall()
    if review_id is not None and not rows:
        raise KeyError(review_id)
    root = cfg.root(cfg.inbox_target_root)
    if not os.path.isdir(long_path(root.path)):  # the drive is away: nothing is "gone", nothing is closed
        return {"moved": 0, "still": len(rows), "gone": 0, "ai_failed": False, "last_id": after, "more": True,
                "offline": True}
    moved = still = gone = 0
    ai_failed = False
    failed_id = None
    last = after
    for r in rows:
        if stop is not None and stop():  # 자동 정리 switched off: the rest waits (from here on, next time)
            break
        last = r["id"]
        with lock:
            kind, cur = _current(cfg, conn, r)
            if kind == "gone":
                conn.execute("UPDATE review SET resolved=1 WHERE id=?", (r["id"],))
                gone += 1
                continue
            if kind == "folder":
                src, result = cur, folder_digest(cfg, cur, _tree_files(cur))
            else:
                src, result = root.path / Path(cur["rel_path"]), result_from_db(conn, cur)
            from .placer import guidance_sig
            rules_before = guidance_sig(conn)
        placement = placer(cfg, conn, src, result)  # the AI reads without the lock: the screen's actions go on
        if (placement.meta or {}).get("source") == "fallback":
            ai_failed = True  # the AI does not answer: the rest would get the same non-answer
            failed_id = r["id"]
            break  # (the server answers: re-judging starts only when it does) this item is skipped next time
        with lock:
            again = conn.execute("SELECT resolved FROM review WHERE id=?", (r["id"],)).fetchone()
            kind2, cur2 = _current(cfg, conn, r)
            if again is None or again[0] or kind2 != kind or (kind == "file" and (
                    cur2["rel_path"] != cur["rel_path"] or cur2["sha256"] != cur["sha256"])) \
                    or guidance_sig(conn) != rules_before:
                continue  # resolved, moved, re-saved, or the rules changed meanwhile: this answer is stale
            cur = cur2
            rel_dir = resolve_dir(root.path, placement.rel_dir) if placement.rel_dir else None
            if rel_dir is None:
                if kind == "file":
                    _after_placed(cfg, conn, cur["doc_id"], placement)  # its summary and subject are kept all the same
                payload = json.loads(r["payload"] or "{}")
                conn.execute("UPDATE review SET reason=?, payload=? WHERE id=?",
                             (placement.reason, json.dumps(_pending_payload(placement, folder=payload.get("folder") or
                                                                            None), ensure_ascii=False), r["id"]))
                still += 1
                continue
            batch = "ai-" + datetime.now().strftime("%Y%m%d")  # one row a day in 분류 기록, undone together
            if kind == "file":
                _after_placed(cfg, conn, cur["doc_id"], placement)
            try:
                dst, left = file_item(cfg, conn, kind, cur, rel_dir, source="ai", batch=batch, reason=placement.reason)
            except (PermissionError, FileNotFoundError, OSError):
                still += 1  # in use: next time
                continue
            if left:
                still += 1
                continue
            conn.execute("UPDATE review SET resolved=1 WHERE id=?", (r["id"],))
            log_event(conn, "pending_rejudged", path=str(dst), detail={"folder": rel_dir, "reason": placement.reason})
            moved += 1
    stopped = stop is not None and stop()
    return {"moved": moved, "still": still, "gone": gone, "ai_failed": ai_failed, "last_id": last, "failed_id": failed_id,
            "more": (bool(limit) and len(rows) == limit and not ai_failed) or stopped}
