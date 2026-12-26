"""Where a document is filed (분류). The note moves to '<분류 폴더>/이름 (형식).md' in the vault; the original moves too
only when it lives in the target root (what came in through the inbox, whose folders are the 분류 tree). Originals in
link roots (the existing archive) never move: their notes start next to the original's folder and are filed later.

Every change is journaled (class_moves) so a batch can be undone; notes moved by the user in Obsidian are taken as
the user's 분류 (see note_moved)."""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path, PurePosixPath

from ..config import Config
from ..db import log_event, now_iso, under
from ..paths import is_ignored_dir, long_path, rel_posix, safe_name
from .fs import resolve_dir, same_folder, split_rel

RESERVED = {"_프로젝트", "_주제", ".obsidian", ".trash"}
UNSORTED = {"_신규", "분류대기", "확인필요"}
MAX_DEPTH = 3

# notes this process moved a moment ago: the vault watcher must not take them for moves made in Obsidian
_recent: dict[str, float] = {}
_recent_lock = threading.Lock()


def _remember(rel: str) -> None:
    with _recent_lock:
        now = time.time()
        _recent[rel.casefold()] = now
        for k in [k for k, t in _recent.items() if now - t > 120]:
            del _recent[k]


def moved_by_us(rel: str) -> bool:
    with _recent_lock:
        t = _recent.get(rel.casefold())
        return t is not None and time.time() - t < 120


def clean_class(cfg: Config, v, depth: int | None = MAX_DEPTH) -> str | None:
    """A 분류 folder as typed or proposed: relative, at most `depth` levels (the AI's; a folder the user made in
    Obsidian keeps all of its levels), not a root's mirror or a system folder."""
    parts = split_rel(v) if isinstance(v, str) else None
    if not parts or parts[0] in UNSORTED or parts[0] in RESERVED:
        return None
    if parts[0] in {r.name for r in cfg.roots} or parts[0] in {safe_name(r.name) for r in cfg.roots}:
        return None  # those folders hold the notes not filed yet (next to their originals)
    t = _target(cfg)
    if t is not None and cfg.inbox is not None:  # an inbox kept inside the target root is never a 분류 folder
        try:
            inbox_rel = PurePosixPath(rel_posix(t.path, cfg.inbox)).parts
        except ValueError:
            inbox_rel = ()
        if inbox_rel and inbox_rel[0] != ".." and tuple(x.casefold() for x in parts[:len(inbox_rel)]) == \
                tuple(x.casefold() for x in inbox_rel):
            return None
    return resolve_class(cfg, "/".join(parts[:depth] if depth else parts))


def resolve_class(cfg: Config, folder: str) -> str:
    """Existing folders keep their real names ('영업/Samsung' -> the existing '영업/SAMSUNG', '[2025] A식품' as is):
    the target root's folders first (they are the 분류 tree of its originals), then the vault's; new steps get safe
    names."""
    t = _target(cfg)
    found = resolve_dir(t.path, folder) if t is not None else None
    if found and os.path.isdir(long_path(t.path / Path(found))):
        return found
    in_vault = resolve_dir(cfg.vault, folder)
    if in_vault and os.path.isdir(long_path(cfg.vault / Path(in_vault))):
        return in_vault
    return found or in_vault or folder


def class_folders(cfg: Config, conn: sqlite3.Connection, limit: int = 80) -> list[str]:
    """분류 folders that exist: filed notes' folders (and their parents) and folders made in the vault by hand."""
    seen: dict[str, None] = {}
    for (c,) in conn.execute("SELECT DISTINCT class_dir FROM documents WHERE class_dir IS NOT NULL "
                             "AND status IN ('ok','warning')"):
        parts = PurePosixPath(c).parts
        for n in range(1, len(parts) + 1):
            seen.setdefault("/".join(parts[:n]))
    mirrors = {safe_name(r.name) for r in cfg.roots}
    try:
        with os.scandir(long_path(cfg.vault)) as it:
            for e in sorted(it, key=lambda e: e.name):
                if e.is_dir(follow_symlinks=False) and not is_ignored_dir(e.name) and e.name not in mirrors \
                        and e.name not in RESERVED and e.name not in UNSORTED:
                    seen.setdefault(e.name)
    except OSError:
        pass
    return sorted(seen, key=lambda f: (f.count("/"), f))[:limit]


def folder_contents(conn: sqlite3.Connection, folders: list[str], per: int = 3) -> dict[str, list[str]]:
    """A few document names in each 분류 folder: what it is about (so it is not judged by its name alone)."""
    out: dict[str, list[str]] = {}
    for f in folders:
        rows = conn.execute("SELECT rel_path FROM documents WHERE (class_dir=? OR class_dir LIKE ? ESCAPE '\\') "
                            "AND status IN ('ok','warning') ORDER BY updated_at DESC LIMIT ?",
                            (f, under(f), per)).fetchall()
        out[f] = [PurePosixPath(r[0]).stem[:40] for r in rows]
    return out


def _target(cfg: Config):
    try:
        r = cfg.root(cfg.inbox_target_root) if cfg.inbox_target_root else None
    except KeyError:
        return None
    return r if r is not None and r.mode == "target" else None


def physical_dir(cfg: Config, class_dir: str | None, row) -> str | None:
    """For an original in the target root: the folder it belongs in (its 분류; 분류대기 when not filed)."""
    t = _target(cfg)
    if t is None or row["root"] != t.name:
        return None
    if class_dir:
        return class_dir
    cur = PurePosixPath(row["rel_path"]).parts
    return None if cur[:1] and cur[0] in UNSORTED else "분류대기"  # already waiting somewhere unsorted: stays


def set_class(cfg: Config, conn: sqlite3.Connection, doc_id: str, class_dir: str | None, *, source: str,
              batch: str, reason: str = "", move_original: bool = True) -> dict:
    """File a document under `class_dir` (None: unfile it). Returns {'note', 'rel'}. Raises like a file move when
    the original is in use (nothing is changed then)."""
    from ..ingest.pipeline import expected_note, rerender_note
    from ..vault.notes import move_note
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if row is None:
        raise KeyError(doc_id)
    old_class, old_rel = row["class_dir"], row["rel_path"]
    root = cfg.root(row["root"])
    want = physical_dir(cfg, class_dir, row) if move_original else None
    if want is not None and not same_folder(str(PurePosixPath(row["rel_path"]).parent), want):
        from .moving import move_doc
        conn.execute("UPDATE documents SET class_dir=? WHERE doc_id=?", (class_dir, doc_id))  # the note stays put
        try:
            move_doc(cfg, conn, row, root, root.path / Path(want), batch, reason or "분류")
        except BaseException:
            conn.execute("UPDATE documents SET class_dir=? WHERE doc_id=?", (old_class, doc_id))
            raise
        _prune(root.path / Path(old_rel).parent, root.path)
        row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    new_note = expected_note(conn, root.name, row["rel_path"], doc_id, class_dir, cfg.vault)
    if row["note_path"] and new_note != row["note_path"]:
        _remember(new_note)
        move_note(cfg.vault, row["note_path"], new_note)
    # unfiled by 되돌리기: remembered ('undo'), so the gathering step does not put it straight back
    kept = source if class_dir or source == "undo" else None
    conn.execute("UPDATE documents SET class_dir=?, class_source=?, note_path=COALESCE(?, note_path), updated_at=? "
                 "WHERE doc_id=?", (class_dir, kept, new_note if row["note_path"] else None, now_iso(), doc_id))
    conn.execute("INSERT INTO class_moves(batch_id, doc_id, old_class, new_class, old_rel, new_rel, source, ts, sha256) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", (batch, doc_id, old_class, class_dir, old_rel, row["rel_path"], source,
                                                now_iso(), row["sha256"]))
    conn.execute("UPDATE review SET resolved=1 WHERE doc_id=? AND kind='classify' AND resolved=0 AND ?",
                 (doc_id, 1 if class_dir else 0))
    try:
        rerender_note(cfg, conn, doc_id)
    except Exception:
        pass  # the note is regenerated on the next scan
    return {"note": new_note, "rel": row["rel_path"]}


def _prune(d: Path, stop: Path) -> None:
    d, stop = Path(os.path.abspath(d)), Path(os.path.abspath(stop))
    while d != stop and stop in d.parents:
        try:
            os.rmdir(long_path(d))
        except OSError:
            return
        d = d.parent


def undo_batch(cfg: Config, conn: sqlite3.Connection, batch_id: str, lock=None, upto: int | None = None) -> dict:
    """Put every document of a batch back where it was filed (originals in the target root move back too).
    upto: only the moves the user saw (a day's AI batch keeps growing after the list was shown)."""
    import contextlib
    import uuid
    lock = lock or contextlib.nullcontext()
    with lock:
        rows = conn.execute("SELECT * FROM class_moves WHERE batch_id=? AND state='done' AND id<=? ORDER BY id DESC",
                            (batch_id, upto if upto is not None else 2 ** 62)).fetchall()
    if not rows:
        raise KeyError(batch_id)
    back, skipped, notes = 0, 0, []
    ub = "undo-" + batch_id
    for m in rows:
        with lock:
            cur = conn.execute("SELECT class_dir FROM documents WHERE doc_id=?", (m["doc_id"],)).fetchone()
            if cur is None or (cur["class_dir"] or None) != (m["new_class"] or None):
                skipped += 1
                notes.append(f"{m['doc_id'][:8]}: 그 뒤에 다시 분류됨")
                continue
            row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (m["doc_id"],)).fetchone()
            if physical_dir(cfg, m["old_class"], row) is not None and m["sha256"] and row["sha256"] != m["sha256"]:
                skipped += 1  # another file was saved under that name since: not ours to move back
                notes.append(f"{PurePosixPath(row['rel_path']).name}: 그 뒤에 내용이 바뀐 파일이라 건너뜀")
                continue
            if physical_dir(cfg, m["old_class"], row) is not None:  # the original would move: is it still the same file?
                from ..paths import file_id
                p = cfg.root(row["root"]).path / Path(row["rel_path"])
                try:
                    same = not row["file_id"] or file_id(os.stat(long_path(p))) == row["file_id"]
                except OSError:
                    same = False
                if not same:
                    skipped += 1
                    notes.append(f"{p.name}: 같은 이름의 다른 파일로 바뀌어 건너뜀")
                    continue
            try:
                # the original (target root) goes back exactly where it was, with the name it had; then the note
                physical = physical_dir(cfg, m["old_class"], row) is not None
                if physical and row["rel_path"] != m["old_rel"]:
                    from .moving import move_doc
                    root = cfg.root(row["root"])
                    move_doc(cfg, conn, row, root, root.path / Path(m["old_rel"]).parent, ub, "되돌림",
                             name=PurePosixPath(m["old_rel"]).name)
                    _prune(root.path / Path(row["rel_path"]).parent, root.path)
                set_class(cfg, conn, m["doc_id"], m["old_class"], source="undo", batch=ub, reason="되돌림",
                          move_original=False)
            except (OSError, KeyError) as e:
                skipped += 1
                notes.append(f"{m['doc_id'][:8]}: {type(e).__name__}")
                continue
            conn.execute("UPDATE class_moves SET state='undone' WHERE id=?", (m["id"],))
            back += 1
            if m["old_class"] and not m["new_class"]:  # a 'take it out of this folder' undone: no longer refused
                conn.execute("DELETE FROM refusals WHERE doc_id=? AND folder=?", (m["doc_id"], m["old_class"]))
            now_row = conn.execute("SELECT root, rel_path FROM documents WHERE doc_id=?", (m["doc_id"],)).fetchone()
            parts = PurePosixPath(now_row["rel_path"]).parts if now_row else ()
            if now_row and now_row["root"] == cfg.inbox_target_root and parts[:1] == ("분류대기",):
                from ..db import add_review  # back in 분류대기: listed there again for the user to file (held: the
                base = cfg.root(now_row["root"]).path  # AI does not decide over the 되돌리기)
                if len(parts) >= 3:  # a file of a dropped folder: one entry for the folder, it moves as one
                    unit = str(base / parts[0] / parts[1])
                    if not conn.execute("SELECT 1 FROM review WHERE path=? AND kind='classify' AND resolved=0",
                                        (unit,)).fetchone():
                        add_review(conn, "classify", path=unit, reason="되돌림: 넣을 폴더를 직접 고르세요",
                                   payload={"folder": True, "held": True})
                elif not conn.execute("SELECT 1 FROM review WHERE doc_id=? AND kind='classify' AND resolved=0",
                                      (m["doc_id"],)).fetchone():
                    add_review(conn, "classify", path=str(base / Path(now_row["rel_path"])), doc_id=m["doc_id"],
                               reason="되돌림: 넣을 폴더를 직접 고르세요", payload={"held": True})
    with lock:
        log_event(conn, "class_undone", detail={"batch": batch_id, "back": back, "skipped": skipped})
    return {"batch_id": batch_id, "back": back, "skipped": skipped, "notes": notes[:50]}


def batches(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    """Batches a person may want to undo: rules (정리 기준), folders made from gathered subjects, the AI's filing."""
    out = []
    for r in conn.execute("SELECT batch_id, MIN(ts) ts, COUNT(*) n, SUM(state='done') done, SUM(state='undone') undone, "
                          "MAX(id) last_id, "
                          "MIN(source) source FROM class_moves WHERE batch_id NOT LIKE 'undo-%' GROUP BY batch_id "
                          "ORDER BY MIN(id) DESC LIMIT ?", (limit,)):
        kind = {"rule": "정리 기준", "group": "주제로 묶음", "ai": "AI 분류", "user": "직접 지정"}.get(r["source"], r["source"])
        rows = conn.execute("SELECT COALESCE(new_rel, old_rel) rel, new_class FROM class_moves WHERE batch_id=? "
                            "ORDER BY id LIMIT 200", (r["batch_id"],)).fetchall()
        folders = list(dict.fromkeys(x["new_class"] for x in rows if x["new_class"]))
        out.append(dict(r) | {"kind": kind, "undoable": (r["done"] or 0) > 0,
                              "names": [PurePosixPath(x["rel"]).name for x in rows[:3] if x["rel"]],
                              "folders": folders[:5]})
    return out


def note_moved(cfg: Config, conn: sqlite3.Connection, note_abs: Path, only_root: str | None = None) -> str | None:
    """A note found somewhere else than where the DB has it: the user moved (or renamed) it in Obsidian. Its new
    folder becomes the document's 분류 (an original in the target root follows), and the choice is kept as an
    example for the next decisions. Returns the doc_id when something changed."""
    from ..vault.notes import read_frontmatter
    try:
        rel = rel_posix(cfg.vault, note_abs)
    except ValueError:
        return None
    if rel.startswith("..") or moved_by_us(rel) or not rel.endswith(".md"):
        return None
    if any(is_ignored_dir(x) or x in RESERVED for x in PurePosixPath(rel).parts[:-1]):
        return None  # Obsidian's .trash (a deleted note), .obsidian, the program's own folders: not a filing
    try:
        fm = read_frontmatter(note_abs)
    except Exception:
        return None
    doc_id = (fm or {}).get("doc_id")
    if not doc_id:
        return None
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (str(doc_id),)).fetchone()
    if row is None or (row["note_path"] or "").casefold() == rel.casefold():
        return None
    if only_root is not None and row["root"] != only_root:
        return None  # another archive's note: not part of this (partial) check
    if row["note_path"] and os.path.exists(long_path(cfg.vault / Path(row["note_path"]))):
        return None  # a copy, not a move: the DB's note is still there
    parent = str(PurePosixPath(rel).parent)
    new_class = clean_class(cfg, parent, depth=None) if parent != "." else None
    conn.execute("UPDATE documents SET note_path=? WHERE doc_id=?", (rel, row["doc_id"]))
    _remember(rel)
    import uuid
    try:
        set_class(cfg, conn, row["doc_id"], new_class, source="user", batch="user-" + uuid.uuid4().hex[:8],
                  reason="Obsidian에서 옮김")
    except OSError as e:  # the original is in use: the note keeps its place, the original follows later
        log_event(conn, "note_move_original_busy", doc_id=row["doc_id"], detail=str(e))
        conn.execute("UPDATE documents SET class_dir=?, class_source='user' WHERE doc_id=?", (new_class, row["doc_id"]))
        from ..db import add_review
        add_review(conn, "original_follow", doc_id=row["doc_id"], reason="원본이 사용 중이라 나중에 따라감",
                   payload={"class": new_class})
    # keep the user's file name: set_class may have put the note under its standard name
    cur = conn.execute("SELECT note_path FROM documents WHERE doc_id=?", (row["doc_id"],)).fetchone()
    if cur and cur["note_path"] != rel and str(PurePosixPath(cur["note_path"]).parent) == parent:
        from ..vault.notes import move_note
        _remember(rel)
        move_note(cfg.vault, cur["note_path"], rel)
        conn.execute("UPDATE documents SET note_path=? WHERE doc_id=?", (rel, row["doc_id"]))
    if new_class:
        m = conn.execute("SELECT topic, doc_type FROM meta WHERE doc_id=?", (row["doc_id"],)).fetchone()
        summary = " · ".join(x for x in [PurePosixPath(row["rel_path"]).stem, m["topic"] if m else None,
                                         m["doc_type"] if m else None] if x)
        conn.execute("INSERT INTO examples(ts, summary, folder, doc_id) VALUES (?,?,?,?)",
                     (now_iso(), summary[:120], new_class, row["doc_id"]))
    log_event(conn, "note_moved_by_user", doc_id=row["doc_id"], path=rel, detail={"class": new_class})
    return row["doc_id"]


def follow_originals(cfg: Config, conn: sqlite3.Connection, lock=None, limit: int = 20) -> int:
    """Originals that could not follow their note (open in Word when the user moved the note): try again."""
    import contextlib
    import json
    lock = lock or contextlib.nullcontext()
    done = 0
    with lock:
        rows = conn.execute("SELECT * FROM review WHERE kind='original_follow' AND resolved=0 ORDER BY id LIMIT ?",
                            (limit,)).fetchall()
    for r in rows:
        with lock:
            want = json.loads(r["payload"] or "{}").get("class")
            doc = conn.execute("SELECT * FROM documents WHERE doc_id=?", (r["doc_id"],)).fetchone()
            if doc is None or (doc["class_dir"] or None) != (want or None):
                conn.execute("UPDATE review SET resolved=1 WHERE id=?", (r["id"],))  # filed elsewhere since
                continue
            try:
                set_class(cfg, conn, doc["doc_id"], want, source="user", batch="user-follow", reason="원본 따라감")
            except OSError:
                continue  # still in use
            conn.execute("UPDATE review SET resolved=1 WHERE id=?", (r["id"],))
            done += 1
    return done


def reconcile_vault(cfg: Config, conn: sqlite3.Connection, lock=None, only_root: str | None = None) -> int:
    """Find notes moved in Obsidian while the program was off (at start and every night)."""
    import contextlib
    from ..paths import strip_long
    lock = lock or contextlib.nullcontext()
    with lock:
        known = {r[0].casefold() for r in conn.execute("SELECT note_path FROM documents WHERE note_path IS NOT NULL")}
    changed = 0
    for dirpath, dirnames, filenames in os.walk(long_path(cfg.vault)):
        dirnames[:] = [d for d in dirnames if not is_ignored_dir(d) and d not in RESERVED]
        for fn in filenames:
            if not fn.endswith(".md"):
                continue
            p = Path(strip_long(dirpath)) / fn
            if rel_posix(cfg.vault, p).casefold() in known:
                continue  # where the DB has it: only the others need their front matter read
            with lock:
                if note_moved(cfg, conn, p, only_root):
                    changed += 1
    return changed
