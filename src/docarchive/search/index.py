"""FTS5 index over note sections. Kept in sync through the ingest pipeline hook; fully rebuildable."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path, PurePosixPath

from . import textproc as tp

INDEX_VERSION = "4"  # bump when tokenization changes (codes regex etc.): the FTS index is rebuilt on start

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  morph, bigram, codes, head_morph, head_bigram,
  tokenize = "unicode61 remove_diacritics 0 tokenchars '-_/.'"
);
CREATE TABLE IF NOT EXISTS fts_map(rowid INTEGER PRIMARY KEY, doc_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_fts_map_doc ON fts_map(doc_id);
CREATE TABLE IF NOT EXISTS glossary(
  id INTEGER PRIMARY KEY,
  group_id INTEGER NOT NULL,
  term TEXT NOT NULL,
  UNIQUE(group_id, term)
);
CREATE INDEX IF NOT EXISTS idx_glossary_term ON glossary(term);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Statement by statement (executescript would COMMIT an open transaction)."""
    for stmt in FTS_SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def _head_text(doc, section_heading: str | None) -> str:
    name = PurePosixPath(doc["rel_path"]).stem
    folder = " ".join(PurePosixPath(doc["rel_path"]).parent.parts)
    parts = [name, doc["title"] or "", section_heading or "", doc["author"] or "", folder]
    return " ".join(p for p in parts if p)


def index_doc(conn: sqlite3.Connection, doc_id: str) -> int:
    """(Re)index one document's sections. Called by the ingest pipeline after every change."""
    ensure_schema(conn)
    old = [r[0] for r in conn.execute("SELECT rowid FROM fts_map WHERE doc_id=?", (doc_id,))]
    if old:
        conn.executemany("DELETE FROM fts WHERE rowid=?", [(r,) for r in old])
        conn.execute("DELETE FROM fts_map WHERE doc_id=?", (doc_id,))
    doc = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if doc is None or doc["status"] == "failed":
        return 0
    n = 0
    for s in conn.execute("SELECT sec_id, heading, text FROM sections WHERE doc_id=? ORDER BY ord", (doc_id,)):
        head = _head_text(doc, s["heading"])
        body = s["text"] or ""
        conn.execute(
            "INSERT INTO fts(rowid, morph, bigram, codes, head_morph, head_bigram) VALUES (?,?,?,?,?,?)",
            (
                s["sec_id"],
                " ".join(tp.morph_tokens_long(body)),
                " ".join(tp.bigrams(body)),
                " ".join(tp.codes(body + " " + head)),
                " ".join(tp.morph_tokens(head)),
                " ".join(tp.bigrams(head)),
            ),
        )
        conn.execute("INSERT INTO fts_map(rowid, doc_id) VALUES (?,?)", (s["sec_id"], doc_id))
        n += 1
    _bump_gen(conn)
    return n


def _bump_gen(conn) -> None:
    """Change counter for caches built from the index (typo vocabulary)."""
    conn.execute("INSERT INTO kv(k, v) VALUES ('index_gen', '1') "
                 "ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + 1")


def ensure_index_version(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT v FROM kv WHERE k='index_version'").fetchone()
    if row is not None and row[0] == INDEX_VERSION:
        return
    if conn.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
        rebuild_index(conn)
    conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('index_version', ?)", (INDEX_VERSION,))


def rebuild_index(conn: sqlite3.Connection) -> int:
    from ..db import transaction
    load_glossary_words(conn)
    total = 0
    with transaction(conn):
        conn.execute("DROP TABLE IF EXISTS fts")
        conn.execute("DROP TABLE IF EXISTS fts_map")
        conn.execute("DROP TABLE IF EXISTS fts_vocab")
        conn.execute("DROP TABLE IF EXISTS fts_vocab_col")
        ensure_schema(conn)
        for (doc_id,) in conn.execute("SELECT doc_id FROM documents WHERE status != 'failed'").fetchall():
            total += index_doc(conn, doc_id)
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('index_version', ?)", (INDEX_VERSION,))
    return total


def load_glossary_words(conn: sqlite3.Connection) -> None:
    ensure_schema(conn)
    tp.add_user_words([r[0] for r in conn.execute("SELECT term FROM glossary")])


GLOSSARY_FILE = "용어집.txt"


def glossary_backup(cfg, groups: list[list[str]]) -> None:
    """Plain-text copy next to the DB (one group per line) so a lost DB does not lose what the user typed."""
    from ..paths import atomic_write_text
    atomic_write_text(cfg.app_dir / GLOSSARY_FILE, "".join(", ".join(g) + "\n" for g in groups))


def restore_glossary(cfg, conn: sqlite3.Connection) -> int:
    """Empty glossary table + backup file present (DB was lost) -> load the backup."""
    ensure_schema(conn)
    if cfg is None or conn.execute("SELECT 1 FROM glossary LIMIT 1").fetchone():
        return 0
    f = cfg.app_dir / GLOSSARY_FILE
    if not f.exists():
        return 0
    from ..db import transaction
    n = 0
    with transaction(conn):
        raw = f.read_bytes()
        try:
            text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp949", errors="replace")  # edited in Notepad and saved as ANSI
        for gid, line in enumerate(text.splitlines(), 1):
            terms = [t.strip() for t in line.split(",") if t.strip()]
            for t in dict.fromkeys(terms):
                conn.execute("INSERT OR IGNORE INTO glossary(group_id, term) VALUES (?,?)", (gid, tp.nfc(t)))
                n += 1
    return n


# ---------------------------------------------------------------- rebuild from the vault (DB lost)

def _safe_rel(rel) -> str | None:
    """A note's source_rel must be a plain relative path inside its root (no drive, no '..', no absolute)."""
    if not isinstance(rel, str) or not rel.strip():
        return None
    r = rel.strip().replace("\\", "/")
    p = PurePosixPath(r)
    if r.startswith("/") or (len(r) > 1 and r[1] == ":") or ".." in p.parts or r.startswith("//"):
        return None
    return p.as_posix()


def rebuild_from_vault(cfg, conn: sqlite3.Connection) -> int:
    """Recreate documents + sections from the notes alone (no re-conversion), then the FTS index.
    Notes that are not ours or look wrong are skipped and reported in the events log, never trusted."""
    import os

    import yaml

    from ..db import log_event, transaction
    from ..paths import file_id, is_ignored_dir, long_path, strip_long

    roots = {r.name: r for r in cfg.roots}
    count, skipped = 0, []
    unknown_roots: set[str] = set()
    restore_glossary(cfg, conn)
    with transaction(conn):
        for dirpath, dirnames, filenames in os.walk(long_path(cfg.vault)):
            dirnames[:] = [d for d in dirnames if not is_ignored_dir(d)]  # .trash, .obsidian
            for fn in filenames:
                if not fn.endswith(".md"):
                    continue
                md = Path(strip_long(dirpath)) / fn
                try:
                    raw = Path(long_path(md)).read_bytes()
                    try:
                        text = raw.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        text = raw.decode("cp949", errors="replace")  # saved as ANSI by an editor
                    if not text.startswith("---\n"):
                        continue
                    end = text.find("\n---\n", 4)
                    if end < 0:
                        continue
                    fm = yaml.safe_load(text[4:end])
                    if not isinstance(fm, dict) or not fm.get("doc_id"):
                        continue  # a user's own note
                    rel = _safe_rel(fm.get("source_rel"))
                    root = roots.get(fm.get("root"))
                    ext = str(fm.get("type") or "").lower().lstrip(".")
                    ext = "." + ext if ext else ""  # any file type: other files have name-only notes
                    if root is None and rel is not None:
                        unknown_roots.add(str(fm.get("root")))
                    if rel is None or root is None or PurePosixPath(rel).suffix.lower() != ext:
                        skipped.append(f"{md.name}: 원본 경로·문서함·형식 확인 실패")
                        continue
                    body = text[end + 5:]
                    secs = parse_note_sections(body)
                    note_rel = md.relative_to(cfg.vault).as_posix()
                    doc_id = str(fm["doc_id"])
                    src = root.path / Path(rel)
                    size = fid = None
                    try:  # identity for move detection; mtime stays empty so the next scan re-checks the hash
                        st = os.stat(long_path(src))
                        size, fid = st.st_size, file_id(st)
                    except OSError:
                        pass
                    status = fm.get("status") if fm.get("status") in ("ok", "warning", "failed", "missing") else "ok"
                    if status != "missing" and size is None:
                        status = "missing"
                    project_id = None
                    proj = fm.get("project")
                    if isinstance(proj, str) and proj.strip("[] "):
                        inner = proj.strip()
                        inner = inner[2:-2] if inner.startswith("[[") and inner.endswith("]]") else inner.strip("[]")
                        name = (inner.split("|", 1)[1] if "|" in inner else inner).strip()  # [[_프로젝트/x|이름]]
                        row = conn.execute("SELECT project_id FROM projects WHERE name=?", (name,)).fetchone()
                        if row is None:
                            import uuid
                            project_id = "prj-" + uuid.uuid4().hex[:10]
                            conn.execute("INSERT INTO projects(project_id, name, created_at) VALUES (?,?,datetime('now'))",
                                         (project_id, name))
                        else:
                            project_id = row[0]
                    warnings = fm.get("warnings") if isinstance(fm.get("warnings"), list) else []
                    excluded = fm.get("excluded") if isinstance(fm.get("excluded"), list) else []
                    conn.execute("DELETE FROM sections WHERE doc_id=?", (doc_id,))
                    conn.execute(
                        """INSERT OR REPLACE INTO documents(doc_id, root, rel_path, file_id, size, mtime, sha256, ext,
                           title, author, created, modified, revision, status, status_detail, note_path, excluded,
                           convert_sig, project_id, first_seen, updated_at)
                           VALUES (?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))""",
                        (doc_id, root.name, rel, fid, size, _s(fm.get("sha256")), ext, _s(fm.get("title")),
                         _s(fm.get("author")), _s(fm.get("created")), _s(fm.get("modified")),
                         int(fm.get("revision") or 1), status, "; ".join(map(str, warnings)) or None, note_rel,
                         json.dumps(excluded, ensure_ascii=False), cfg.convert_signature, project_id),
                    )
                    conn.executemany(
                        "INSERT INTO sections(doc_id, ord, heading, level, anchor, loc, text) VALUES (?,?,?,?,?,?,?)",
                        [(doc_id, i, h, lvl, a, json.dumps(loc), t) for i, (h, lvl, a, loc, t) in enumerate(secs)],
                    )
                    count += 1
                except Exception as e:  # one odd note must not stop the recovery
                    skipped.append(f"{md.name}: {type(e).__name__}: {e}")
        _restore_project_ids(cfg, conn)
        rebuild_index(conn)
        log_event(conn, "rebuilt_from_vault", detail={"documents": count, "skipped": skipped[:50],
                                                       "unknown_roots": sorted(unknown_roots)})
    cfg._restore_unknown_roots = sorted(unknown_roots)  # read by restore_if_db_lost
    return count


def _restore_project_ids(cfg, conn: sqlite3.Connection) -> None:
    """Generated project notes carry their project_id: give restored projects their old ids back, so the notes stay
    recognised as ours (and keep being updated) after a DB loss."""
    import yaml

    from ..organize.projects import MARKER, PROJECT_DIR
    pdir = cfg.vault / PROJECT_DIR
    if not pdir.is_dir():
        return
    for md in pdir.glob("*.md"):
        try:
            text = md.read_text(encoding="utf-8")
            end = text.find("\n---", 4)
            fm = yaml.safe_load(text[4:end]) if text.startswith("---\n") and end > 0 else None
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(fm, dict) or fm.get("generated_by") != MARKER or not fm.get("project_id") or not fm.get("project"):
            continue
        pid, name = str(fm["project_id"]), str(fm["project"])
        rel = md.relative_to(cfg.vault).as_posix()
        row = next((r for r in conn.execute("SELECT project_id, name FROM projects")
                    if tp.nfc(r[1]).casefold() == tp.nfc(name).casefold()), None)
        if row is None:
            conn.execute("INSERT OR IGNORE INTO projects(project_id, name, note_path, created_at) "
                         "VALUES (?,?,?,datetime('now'))", (pid, name, rel))
        elif row[0] != pid:
            conn.execute("UPDATE documents SET project_id=? WHERE project_id=?", (pid, row[0]))
            conn.execute("UPDATE projects SET project_id=?, note_path=? WHERE project_id=?", (pid, rel, row[0]))


def _note_roots(cfg) -> set[str]:
    """Root names written in our notes (front matter parsed like the restore does)."""
    out: set[str] = set()
    for md in cfg.vault.rglob("*.md"):
        if any(p.startswith(".") for p in md.relative_to(cfg.vault).parts):
            continue
        fm = _front_matter(md)
        if fm and fm.get("doc_id") and fm.get("root"):
            out.add(str(fm["root"]))
    return out


def vault_has_notes(cfg) -> bool:
    """Does the vault hold notes written by us (frontmatter with doc_id)? Used to detect a lost DB."""
    if not cfg.vault.exists():
        return False
    for md in cfg.vault.rglob("*.md"):
        if any(p.startswith(".") for p in md.relative_to(cfg.vault).parts):
            continue
        fm = _front_matter(md)
        if fm and fm.get("doc_id") and fm.get("source_rel"):
            return True
    return False


def _front_matter(md) -> dict | None:
    """YAML front matter of a note, read whole (a long title must not hide doc_id or cut a character in half)."""
    import yaml
    try:
        raw = md.read_bytes()
    except OSError:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp949", errors="replace")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    try:
        fm = yaml.safe_load(text[4:end])
    except yaml.YAMLError:
        return None
    return fm if isinstance(fm, dict) else None


class RestoreError(RuntimeError):
    """Our notes are in the vault but the DB could not be rebuilt from them: scanning now would duplicate notes."""


def restore_if_db_lost(cfg, conn: sqlite3.Connection) -> int:
    """Empty documents table but our notes in the vault -> rebuild from the notes before any scan
    (a scan first would give every file a new doc_id and a second note). Raises RestoreError if that fails."""
    if conn.execute("SELECT 1 FROM documents LIMIT 1").fetchone() or not vault_has_notes(cfg):
        return 0
    # check BEFORE writing anything: a partial restore would make the next start look like a normal DB and scan
    unknown = sorted(_note_roots(cfg) - {r.name for r in cfg.roots})
    if unknown:
        raise RestoreError(f"보관함 노트의 문서함 이름({', '.join(unknown)})이 설정에 없습니다. 설정의 문서함 이름을 "
                           "노트와 같게 고친 뒤 다시 시작하세요. 노트가 중복되지 않도록 수집을 멈춥니다.")
    try:
        n = rebuild_from_vault(cfg, conn)
    except Exception as e:
        raise RestoreError(f"보관함 노트에서 DB를 복구하지 못했습니다: {type(e).__name__}: {e}") from e
    unknown = getattr(cfg, "_restore_unknown_roots", [])
    if unknown:  # a renamed root: scanning it now would give all its files second notes
        raise RestoreError(f"보관함 노트의 문서함 이름({', '.join(unknown)})이 설정에 없습니다. 설정의 문서함 이름을 "
                           "노트와 같게 고친 뒤 다시 시작하세요. 노트가 중복되지 않도록 수집을 멈춥니다.")
    if n == 0:
        names = sorted({str(r.name) for r in cfg.roots})
        raise RestoreError("보관함에 이 프로그램의 노트가 있지만 하나도 복구하지 못했습니다(노트의 문서함 이름이 "
                           f"설정({', '.join(names)})과 다른지 확인). 노트가 중복되지 않도록 수집을 멈춥니다.")
    return n


def _s(v):
    return None if v is None else str(v)


def parse_note_sections(body: str):
    """Inverse of render_note: headings and PDF page anchors start sections."""
    import re
    secs = []
    cur = ["", 0, None, {}, []]
    page_re = re.compile(r"^p\.(\d+) \^p\1$")
    head_re = re.compile(r"^(#{1,6}) (.+)$")
    slide_re = re.compile(r"^슬라이드 (\d+)")

    def flush():
        txt = "\n".join(cur[4]).strip()
        if cur[0] or txt:
            secs.append((cur[0], cur[1], cur[2], cur[3], txt))

    lines = body.split("\n")
    if lines and lines[0].startswith("[원본 열기]("):
        lines = lines[1:]
    for line in lines:
        if line == "## 내 메모":
            break  # the user's own memo (kept across rewrites) is not the document's text
        m = head_re.match(line)
        pm = page_re.match(line)
        if m and not (len(m.group(1)) == 3 and m.group(2).strip() == "발표자 노트"):
            flush()
            heading = m.group(2).strip()
            sm = slide_re.match(heading)
            cur = [heading, len(m.group(1)), None, {"slide": int(sm.group(1))} if sm else {}, []]
        elif pm:
            flush()
            n = int(pm.group(1))
            cur = ["", 0, f"^p{n}", {"page": n}, [line]]
        else:
            cur[4].append(line)
    flush()
    return secs
