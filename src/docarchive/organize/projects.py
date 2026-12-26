"""Projects: documents that belong together (from metadata) get a project note in the vault, without moving files.

Project notes live in vault/_프로젝트/<name>.md, are fully generated (marker in frontmatter) and list the documents
grouped by kind. Document notes link back through their `project: "[[name]]"` frontmatter."""
from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path, PurePosixPath

import yaml

from ..config import Config
from ..db import log_event, now_iso, transaction
from ..ingest.pipeline import rerender_note
from ..paths import atomic_write_text, long_path, safe_name
from ..search import textproc as tp

PROJECT_DIR = "_프로젝트"
MARKER = "docarchive-project"


def _pkey(name: str) -> str:
    return tp.nfc(name).strip().casefold()


def project_note_rel(name: str) -> str:
    return f"{PROJECT_DIR}/{safe_name(name)}.md"


def project_link(name: str) -> str:
    """Wiki link that works whatever characters the name has ('A/S 개선' lives in 'A_S 개선.md')."""
    alias = name.replace("|", " ").replace("]]", "] ]")
    return f"[[{PROJECT_DIR}/{safe_name(name)}|{alias}{' ' if alias.endswith(']') else ''}]]"


def ensure_project(conn: sqlite3.Connection, name: str, customer: str | None = None) -> str:
    """Same project whatever the case/Unicode form ('ERP 구축' = 'erp 구축'); each gets its own note file."""
    name = tp.nfc(name).strip()[:80]
    for row in conn.execute("SELECT project_id, name FROM projects"):
        if _pkey(row["name"]) == _pkey(name):
            return row["project_id"]
    pid = "prj-" + uuid.uuid4().hex[:10]
    rel = project_note_rel(name)
    taken = {(r[0] or "").casefold() for r in conn.execute("SELECT note_path FROM projects")}
    i = 2
    while rel.casefold() in taken:  # different names that sanitize to the same file name
        rel = f"{PROJECT_DIR}/{safe_name(name)} ({i}).md"
        i += 1
    conn.execute("INSERT INTO projects(project_id, name, customer, note_path, created_at) VALUES (?,?,?,?,?)",
                 (pid, name, customer, rel, now_iso()))
    return pid


def set_doc_project(cfg: Config, conn: sqlite3.Connection, doc_id: str, name: str | None) -> bool:
    """Returns True if the document's project changed. The link and the note are changed together: if the note
    cannot be rewritten (locked), the DB change is rolled back and the error raised."""
    row = conn.execute("SELECT project_id FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if row is None:
        return False
    with transaction(conn):
        pid = ensure_project(conn, name) if name and name.strip() else None
        if row["project_id"] == pid:
            return False
        conn.execute("UPDATE documents SET project_id=? WHERE doc_id=?", (pid, doc_id))
        rerender_note(cfg, conn, doc_id)
    return True


def refresh(cfg: Config, conn: sqlite3.Connection, lock=None) -> dict:
    """Assign projects from metadata (also clearing ones removed there), then (re)write every project note.
    Notes of empty projects are removed (only our generated ones). One bad document does not stop the rest."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    changed = failed = 0
    with lock:
        rows = conn.execute("SELECT m.doc_id, m.project, m.customer FROM meta m JOIN documents d ON d.doc_id=m.doc_id "
                            "WHERE d.status<>'missing'").fetchall()
    for r in rows:
        with lock:
            try:
                if r["project"]:
                    pid = ensure_project(conn, r["project"], r["customer"])
                    if r["customer"]:
                        conn.execute("UPDATE projects SET customer=COALESCE(customer, ?) WHERE project_id=?",
                                     (r["customer"], pid))
                if set_doc_project(cfg, conn, r["doc_id"], r["project"] or None):
                    changed += 1
            except Exception as e:
                failed += 1
                log_event(conn, "project_link_failed", doc_id=r["doc_id"], detail=f"{type(e).__name__}: {e}")
    with lock:
        written, removed = write_project_notes(cfg, conn)
    return {"documents_changed": changed, "documents_failed": failed, "notes_written": written,
            "notes_removed": removed}


def write_project_notes(cfg: Config, conn: sqlite3.Connection) -> tuple[int, int]:
    written = removed = 0
    for p in conn.execute("SELECT * FROM projects ORDER BY name").fetchall():
        docs = conn.execute(
            "SELECT d.doc_id, d.rel_path, d.root, d.title, d.note_path, d.status, "
            "coalesce(d.modified, d.created, '') dt, m.doc_type FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id "
            "WHERE d.project_id=? ORDER BY dt DESC", (p["project_id"],)).fetchall()
        path = cfg.vault / Path(p["note_path"] or project_note_rel(p["name"]))
        try:
            if not docs:
                if _ours(path, p["project_id"]):
                    os.remove(long_path(path))
                    removed += 1
                continue
            if os.path.exists(long_path(path)) and not _ours(path, p["project_id"]):
                continue  # a note we did not write (or cannot read): never overwrite it
            text = render_project_note(p, docs)
            try:
                with open(long_path(path), encoding="utf-8") as f:
                    if f.read() == text:
                        continue  # unchanged: not rewritten (the background step runs this every few minutes)
            except OSError:
                pass
            atomic_write_text(path, text)
            written += 1
        except OSError as e:
            log_event(conn, "project_note_failed", path=str(path), detail=f"{type(e).__name__}: {e}")
    return written, removed


def _ours(path: Path, project_id: str) -> bool:
    """Only a note whose YAML front matter says we generated it for this very project."""
    try:
        with open(long_path(path), encoding="utf-8") as f:
            text = f.read(4000)
    except (OSError, UnicodeDecodeError):
        return False
    if not text.startswith("---\n"):
        return False
    end = text.find("\n---", 4)
    try:
        fm = yaml.safe_load(text[4:end]) if end > 0 else None
    except yaml.YAMLError:
        return False
    return isinstance(fm, dict) and fm.get("generated_by") == MARKER and fm.get("project_id") == project_id


def render_project_note(p, docs) -> str:
    fm = {"project": p["name"], "project_id": p["project_id"], "customer": p["customer"], "documents": len(docs),
          "generated_by": MARKER, "updated": now_iso()}
    fm = {k: v for k, v in fm.items() if v not in (None, "")}
    out = ["---", yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).rstrip(), "---", f"# {p['name']}", "",
           "> 자동으로 만든 노트입니다. 다시 만들 때 덮어쓰므로 메모는 다른 노트에 적어 주세요.", ""]
    groups: dict[str, list] = {}
    for d in docs:
        groups.setdefault(d["doc_type"] or "기타", []).append(d)
    for kind in sorted(groups, key=lambda k: (k == "기타", k)):
        out.append(f"## {kind} ({len(groups[kind])})")
        for d in groups[kind]:
            name = PurePosixPath(d["rel_path"]).name
            link = f"[[{PurePosixPath(d['note_path']).with_suffix('')}|{name}]]" if d["note_path"] else name
            where = str(PurePosixPath(d["rel_path"]).parent)
            extra = " · 원본 없음" if d["status"] == "missing" else ""
            out.append(f"- {link} · {d['dt'][:10] or '날짜 없음'} · {d['root']}/{where}{extra}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
