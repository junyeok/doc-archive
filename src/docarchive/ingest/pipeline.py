"""Index one source file: convert -> note -> sections -> documents row. Idempotent."""
from __future__ import annotations

import json
import re
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from ..config import Config, Root
from ..convert import ConvertError, ConvertResult, convert_file, name_only
from ..db import add_review, log_event, now_iso, transaction
from ..paths import NO_TEXT_NOTE, FileChanged, file_id, file_sig, long_path, rel_posix, sha256_file
from ..vault.notes import (class_note_path, delete_note, move_note, note_rel_path, render_note, set_note_status,
                           write_note)

# Hook set by the search layer (S2) so the index stays in sync: fn(conn, doc_id) / fn(conn, doc_id, None) on delete
_index_hooks: list = []


def register_index_hook(fn) -> None:
    if fn not in _index_hooks:
        _index_hooks.append(fn)


def _notify(conn, doc_id: str) -> None:
    from ..search.index import index_doc  # search index always follows the documents table
    index_doc(conn, doc_id)
    for fn in _index_hooks:
        fn(conn, doc_id)


@dataclass
class IndexOutcome:
    doc_id: str
    action: str  # created | updated | unchanged | failed | moved


def doc_by_path(conn: sqlite3.Connection, root: str, rel: str):
    return conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?", (root, rel)).fetchone()


def expected_note(conn: sqlite3.Connection, root_name: str, rel: str, doc_id: str, class_dir: str | None,
                  vault: Path | None = None) -> str:
    """Where the note belongs: in its subject folder once filed, else next to where its original is.
    vault: also avoid a note file there that is not this document's (one the user wrote by hand)."""
    taken = _note_taken(conn, doc_id, vault)
    return class_note_path(class_dir, rel, doc_id, taken) if class_dir else note_rel_path(root_name, rel, doc_id, taken)


_WAITING = {"_신규", "분류대기", "확인필요"}


def target_class(cfg: Config, root: Root, rel: str) -> str | None:
    """In the target root the folders are the 분류 tree: a file there is filed where it lies (put there by the
    program or by hand in Explorer), unless that is a waiting place. Link roots are not filed by their folders."""
    if root.mode != "target" or root.name != cfg.inbox_target_root:
        return None
    parent = PurePosixPath(rel).parent
    if str(parent) in ("", ".") or parent.parts[0] in _WAITING:
        return None
    return str(parent)


_LEGACY_NOTE = re.compile(r"__[0-9a-f]{8}\.md$")


def _keep_note(row) -> bool:
    """A note stays where it is (filed by the AI, a rule or the user, or renamed in Obsidian) unless it still has the
    old 'name__1a2b3c4d.md' form, which is renamed once."""
    return bool(row and row["note_path"]) and not _LEGACY_NOTE.search(row["note_path"])


def index_file(cfg: Config, conn: sqlite3.Connection, root: Root, abs_path: Path, *, sha: str | None = None,
               result: ConvertResult | None = None, force: bool = False,
               expect_sig: tuple[int, int, int] | None = None, verify_hash: bool = False,
               class_dir: str | None = None) -> IndexOutcome:
    """expect_sig: (size, mtime_ns, ino) the given sha/result were computed from. If the file no longer matches,
    they are discarded and the file is converted again (it was re-saved in between). A different inode alone
    (copied across volumes, or replaced) means: re-hash and keep the result only if the bytes are the same.
    verify_hash: skip the size/mtime shortcut (used right after a rename was detected)."""
    rel = rel_posix(root.path, abs_path)
    st = os.stat(long_path(abs_path))
    sig_before = (st.st_size, st.st_mtime_ns, st.st_ino)
    if expect_sig is not None:
        if expect_sig[:2] != sig_before[:2]:
            sha, result = None, None
        elif expect_sig[2] != sig_before[2] and sha is not None and sha256_file(abs_path) != sha:
            sha, result = None, None
    fid = file_id(st)
    row = doc_by_path(conn, root.name, rel)
    if row is None and fid:
        # renamed in case only ('ABC.txt' -> 'abc.txt'): NTFS sees one file; the document keeps its identity
        alt = conn.execute("SELECT * FROM documents WHERE root=? AND lower(rel_path)=lower(?) AND rel_path<>? "
                           "AND file_id=?", (root.name, rel, rel, fid)).fetchone()
        if alt is not None:
            conn.execute("UPDATE documents SET rel_path=?, updated_at=? WHERE doc_id=?", (rel, now_iso(), alt["doc_id"]))
            row = doc_by_path(conn, root.name, rel)
    sig = cfg.convert_signature
    if row and not force and not verify_hash and row["size"] == st.st_size and row["mtime"] == st.st_mtime \
            and row["convert_sig"] == sig and row["status"] in ("ok", "warning"):
        _ensure_note(cfg, conn, row)
        return IndexOutcome(row["doc_id"], "unchanged")
    blocked = None
    if not sha:
        try:
            sha = sha256_file(abs_path)
        except PermissionError:
            # some DRM agents refuse to let other programs read at all: still found by name (identity by size+time)
            sha, blocked = f"unreadable:{st.st_size}-{st.st_mtime_ns}", "읽기가 막힌 파일(DRM 등)"
            result = None
    if row and not force and row["sha256"] == sha and row["convert_sig"] == sig and row["status"] in ("ok", "warning"):
        conn.execute("UPDATE documents SET size=?, mtime=?, file_id=?, updated_at=? WHERE doc_id=?",
                     (st.st_size, st.st_mtime, fid, now_iso(), row["doc_id"]))
        _ensure_note(cfg, conn, row)
        return IndexOutcome(row["doc_id"], "unchanged")

    doc_id = row["doc_id"] if row else str(uuid.uuid4())
    revision = (row["revision"] + (1 if row["sha256"] != sha else 0)) if row else 1
    if class_dir is None and not (row and row["class_dir"]):
        class_dir = target_class(cfg, root, rel)
    if _keep_note(row):
        note_rel = row["note_path"]
    else:
        note_rel = expected_note(conn, root.name, rel, doc_id, class_dir or (row["class_dir"] if row else None),
                                 cfg.vault)
    failed = None
    try:
        if blocked:
            raise ConvertError(blocked)
        result = result or convert_file(abs_path, cfg)
    except ConvertError as e:
        # unreadable: archived anyway with a name-only note (found by name, listed for the user to look at);
        # 관리 > 전체 다시 점검 reads it again once the cause (LibreOffice, a broken file) is fixed
        failed = str(e)
        result = name_only(abs_path, f"내용을 읽지 못함: {failed}")
    _check_unchanged(abs_path, sig_before)  # re-saved while converting: old text must not stick to new bytes
    if failed is None and getattr(result, "converter", "") != "name":
        import re as _re
        body = _re.sub(r"p\.\d+|\^p\d+|\s+", "", "".join(s.md for s in result.sections))
        if not body and NO_TEXT_NOTE not in result.warnings:
            result.warnings.append(NO_TEXT_NOTE)  # a scan without OCR, an empty file: found by name, not read
    if not result.modified:  # TXT / metadata-less PDF: the file's own time is the best date we have
        result.modified = datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")

    status = result.status
    project = _project_name(conn, row) if row else None
    # new content under the same name: the AI's old summary and subject no longer describe it (read again); cleared
    # with the new text in one transaction below, and left out of the note now
    stale = bool(row) and row["sha256"] != sha and not row["class_dir"] and _has_table(conn, "meta")
    reading = {} if stale else _reading(conn, doc_id)
    text = render_note(doc_id=doc_id, root_name=root.name, rel_path=rel, abs_source=abs_path, sha256=sha,
                       revision=revision, result=result, status=status, project=project, **reading)
    # note first, then one DB transaction: a crash in between leaves the row unchanged -> next scan redoes it
    write_note(cfg.vault, note_rel, text)
    try:
        with transaction(conn):
            _upsert(conn, doc_id, root.name, rel, fid, st, sha, result, revision, status,
                    "; ".join(result.warnings) or None, note_rel, sig)
            conn.execute("DELETE FROM sections WHERE doc_id=?", (doc_id,))
            if stale:
                conn.execute("UPDATE meta SET topic=NULL, summary=NULL WHERE doc_id=? AND COALESCE(source, '')<>'user'",
                             (doc_id,))
            if class_dir and not (row and row["class_dir"]):
                conn.execute("UPDATE documents SET class_dir=?, class_source=COALESCE(class_source, 'folder') "
                             "WHERE doc_id=?", (class_dir, doc_id))
            conn.executemany(
                "INSERT INTO sections(doc_id, ord, heading, level, anchor, loc, text) VALUES (?,?,?,?,?,?,?)",
                [(doc_id, i, s.heading, s.level, s.anchor, json.dumps(s.loc), s.md) for i, s in enumerate(result.sections)],
            )
            _notify(conn, doc_id)
            if failed is None:
                conn.execute("UPDATE review SET resolved=1 WHERE doc_id=? AND kind='convert_failed' AND resolved=0",
                             (doc_id,))
                log_event(conn, "indexed", doc_id=doc_id, path=str(abs_path),
                          detail={"revision": revision, "status": status})
            else:
                from ..convert import DRM_NOTE
                if DRM_NOTE not in failed and "DRM" not in failed:  # DRM documents are many and expected: counted
                    _review_failure(conn, doc_id, str(abs_path), failed)  # on the screen, not listed one by one
                log_event(conn, "convert_failed", doc_id=doc_id, path=str(abs_path), detail=failed)
    except BaseException:
        if not row or row["note_path"] != note_rel:  # a note nobody points to would linger in the vault
            delete_note(cfg.vault, note_rel)
        raise
    if row and row["note_path"] and row["note_path"] != note_rel:
        delete_note(cfg.vault, row["note_path"])
    return IndexOutcome(doc_id, "updated" if row else "created")


def _note_taken(conn: sqlite3.Connection, doc_id: str, vault: Path | None = None):
    """Another document's note already has this path (compared without case, as Windows does), or a file the user
    made sits there: neither is overwritten."""
    def taken(rel: str) -> bool:
        if conn.execute("SELECT 1 FROM documents WHERE lower(note_path)=lower(?) AND doc_id<>? LIMIT 1",
                        (rel, doc_id)).fetchone() is not None:
            return True
        if vault is None:
            return False
        p = vault / Path(rel)
        if not os.path.exists(long_path(p)):
            return False
        try:
            from ..vault.notes import read_frontmatter
            return str((read_frontmatter(p) or {}).get("doc_id") or "") != doc_id
        except Exception:
            return True  # unreadable: not ours to replace
    return taken


def _check_unchanged(path: Path, sig_before) -> None:
    if file_sig(path) != sig_before:
        raise FileChanged(f"변환 중 파일이 바뀜(다음 스캔에서 다시 처리): {path}")


def _review_failure(conn, doc_id: str, path: str, reason: str) -> None:
    """One open review item per failing document: repeated scans refresh it instead of piling up."""
    cur = conn.execute("UPDATE review SET reason=?, path=?, ts=? WHERE doc_id=? AND kind='convert_failed' AND resolved=0",
                       (reason, path, now_iso(), doc_id))
    if cur.rowcount == 0:
        add_review(conn, "convert_failed", path=path, doc_id=doc_id, reason=reason)


def _ensure_note(cfg: Config, conn: sqlite3.Connection, row) -> None:
    """A deleted (or never written, e.g. vault moved) note is regenerated from the DB, no re-conversion."""
    if row["note_path"] and not os.path.exists(long_path(cfg.vault / Path(row["note_path"]))):
        rerender_note(cfg, conn, row["doc_id"])


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _upsert(conn, doc_id, root, rel, fid, st, sha, result, revision, status, detail, note_rel, sig):
    now = now_iso()
    vals = dict(
        doc_id=doc_id, root=root, rel_path=rel, file_id=fid, size=st.st_size, mtime=st.st_mtime, sha256=sha,
        ext=Path(rel).suffix.lower(), title=result.title if result else None,
        author=result.author if result else None, created=result.created if result else None,
        modified=result.modified if result else None, revision=revision, status=status, status_detail=detail,
        note_path=note_rel, convert_sig=sig if result else None,
        excluded=json.dumps(result.excluded, ensure_ascii=False) if result else None, updated_at=now,
    )
    exists = conn.execute("SELECT 1 FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if exists:
        sets = ", ".join(f"{k}=:{k}" for k in vals if k != "doc_id")
        conn.execute(f"UPDATE documents SET {sets} WHERE doc_id=:doc_id", vals)
    else:
        vals["first_seen"] = now
        cols = ", ".join(vals)
        conn.execute(f"INSERT INTO documents({cols}) VALUES ({', '.join(':' + k for k in vals)})", vals)


def free_path(conn: sqlite3.Connection, root, path: Path) -> Path:
    """A destination free on disk AND in the DB: a document whose file is gone ('원본 없음') still owns its path, and
    taking it over would give the new file the old one's identity (or break the move half way)."""
    cand, i = path, 2
    while os.path.exists(long_path(cand)) or conn.execute(
            "SELECT 1 FROM documents WHERE root=? AND rel_path=?", (root.name, rel_posix(root.path, cand))).fetchone():
        cand = path.with_name(f"{path.stem} ({i}){path.suffix}")
        i += 1
    return cand


def result_from_db(conn: sqlite3.Connection, row) -> ConvertResult:
    """Rebuild the last conversion from stored sections (no re-conversion needed after a move)."""
    secs = conn.execute("SELECT heading, level, anchor, loc, text FROM sections WHERE doc_id=? ORDER BY ord",
                        (row["doc_id"],)).fetchall()
    from ..convert.model import Section
    res = ConvertResult(
        converter="db",
        sections=[Section(heading=s["heading"] or "", level=s["level"], md=s["text"], loc=json.loads(s["loc"] or "{}"),
                          anchor=s["anchor"]) for s in secs],
        title=row["title"], author=row["author"], created=row["created"], modified=row["modified"],
        excluded=json.loads(row["excluded"] or "[]"),
        warnings=[w for w in (row["status_detail"] or "").split("; ") if w] if row["status"] == "warning" else [],
    )
    return res


def _reading(conn, doc_id: str) -> dict:
    """The AI's summary and subject for the note's properties (and its subject tag)."""
    try:
        m = conn.execute("SELECT summary, topic FROM meta WHERE doc_id=?", (doc_id,)).fetchone()
    except sqlite3.OperationalError:
        return {}
    return {"summary": m["summary"], "topic": m["topic"]} if m else {}


def _project_name(conn, row) -> str | None:
    if not row["project_id"] or not _has_table(conn, "projects"):
        return None
    p = conn.execute("SELECT name FROM projects WHERE project_id=?", (row["project_id"],)).fetchone()
    return p["name"] if p else None


def rerender_note(cfg: Config, conn: sqlite3.Connection, doc_id: str) -> None:
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if not row or row["status"] not in ("ok", "warning") or not row["note_path"]:
        return
    root = cfg.root(row["root"])
    text = render_note(doc_id=doc_id, root_name=root.name, rel_path=row["rel_path"],
                       abs_source=root.path / Path(row["rel_path"]), sha256=row["sha256"], revision=row["revision"],
                       result=result_from_db(conn, row), status=row["status"], project=_project_name(conn, row),
                       **_reading(conn, doc_id))
    write_note(cfg.vault, row["note_path"], text)


def relocate_document(cfg: Config, conn: sqlite3.Connection, row, root: Root, new_abs: Path) -> IndexOutcome:
    """Source was renamed/moved (same file): keep doc_id, move the note, refresh its frontmatter. No re-conversion."""
    new_rel = rel_posix(root.path, new_abs)
    # in the target root a file moved by hand is filed where it now lies; elsewhere a filed note stays in its subject
    # folder and one not filed yet follows its original
    new_class = row["class_dir"]
    if root.mode == "target" and root.name == cfg.inbox_target_root:
        new_class = target_class(cfg, root, new_rel)
    if new_class != row["class_dir"]:
        new_note = expected_note(conn, root.name, new_rel, row["doc_id"], new_class, cfg.vault)
    elif row["class_dir"] and _keep_note(row):
        new_note = row["note_path"]
    else:
        new_note = expected_note(conn, root.name, new_rel, row["doc_id"], row["class_dir"], cfg.vault)
    st = os.stat(long_path(new_abs))
    if row["note_path"]:
        move_note(cfg.vault, row["note_path"], new_note)
    new_ext = Path(new_rel).suffix.lower()
    try:
        with transaction(conn):
            # mtime is left as it was: if the file was also edited, the next index_file sees a different mtime
            # and re-checks the hash instead of trusting the old text
            conn.execute("UPDATE documents SET root=?, rel_path=?, note_path=?, file_id=?, ext=?, updated_at=?, "
                         "class_dir=? WHERE doc_id=?", (root.name, new_rel, new_note if row["note_path"] else None,
                                                       file_id(st), new_ext, now_iso(), new_class, row["doc_id"]))
            if row["status"] == "missing":
                _restore_status(conn, row["doc_id"])
            if new_ext != (row["ext"] or ""):  # a.txt -> a.pdf: same file id, different format: convert again
                conn.execute("UPDATE documents SET convert_sig=NULL WHERE doc_id=?", (row["doc_id"],))
            log_event(conn, "moved", doc_id=row["doc_id"], path=str(new_abs), detail={"from": row["rel_path"]})
            _notify(conn, row["doc_id"])
    except BaseException:
        if row["note_path"]:  # DB still points at the old place: put the note back there too
            move_note(cfg.vault, new_note, row["note_path"])
        raise
    rerender_note(cfg, conn, row["doc_id"])
    return IndexOutcome(row["doc_id"], "moved")


def _restore_status(conn, doc_id: str) -> None:
    """missing -> what it was: failed if never converted, warning if it has a reason, else ok."""
    conn.execute("UPDATE documents SET status=CASE WHEN convert_sig IS NULL THEN 'failed' "
                 "WHEN status_detail IS NOT NULL AND status_detail<>'' THEN 'warning' ELSE 'ok' END WHERE doc_id=?",
                 (doc_id,))


def mark_missing(cfg: Config, conn: sqlite3.Connection, row) -> None:
    if row["status"] == "missing":
        return
    if row["note_path"]:  # note first: if it is locked, the DB stays as is and the next scan tries again
        set_note_status(cfg.vault, row["note_path"], "missing")
    try:
        with transaction(conn):  # status_detail is kept: it holds the failure/warning reason to restore later
            conn.execute("UPDATE documents SET status='missing', updated_at=? WHERE doc_id=?",
                         (now_iso(), row["doc_id"]))
            _notify(conn, row["doc_id"])
            log_event(conn, "missing", doc_id=row["doc_id"], path=row["rel_path"])
    except BaseException:
        if row["note_path"]:
            try:
                set_note_status(cfg.vault, row["note_path"], row["status"])
            except OSError:
                pass
        raise
