"""SQLite storage. archive.db is rebuildable from the vault + roots except moves/review/rules history."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(
  doc_id TEXT PRIMARY KEY,
  root TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  file_id TEXT,
  size INTEGER,
  mtime REAL,
  sha256 TEXT,
  ext TEXT,
  title TEXT,
  author TEXT,
  created TEXT,
  modified TEXT,
  revision INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL,            -- ok | warning | failed | missing
  status_detail TEXT,
  note_path TEXT,
  convert_sig TEXT,
  excluded TEXT,                   -- json list
  project_id TEXT,
  first_seen TEXT,
  updated_at TEXT,
  class_dir TEXT,                  -- where the note is filed in the vault (NULL: next to its original's folder)
  class_source TEXT,               -- ai | rule | user | inbox
  UNIQUE(root, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_doc_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_doc_fileid ON documents(root, file_id);

CREATE TABLE IF NOT EXISTS sections(
  sec_id INTEGER PRIMARY KEY,
  doc_id TEXT NOT NULL,
  ord INTEGER NOT NULL,
  heading TEXT,
  level INTEGER NOT NULL DEFAULT 0,
  anchor TEXT,
  loc TEXT,
  text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sec_doc ON sections(doc_id);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,
  doc_id TEXT,
  path TEXT,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS review(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,              -- convert_failed | classify | inbox_failed
  path TEXT,
  doc_id TEXT,
  reason TEXT,
  payload TEXT,
  resolved INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS moves(
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,
  doc_id TEXT,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  sha256 TEXT,
  state TEXT NOT NULL,             -- planned | done | failed | undone
  detail TEXT,
  ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_moves_batch ON moves(batch_id);

CREATE TABLE IF NOT EXISTS inbox_seen(
  path TEXT PRIMARY KEY,
  size INTEGER,
  mtime REAL,
  since REAL
);

-- what the user told the AI about filing (from the chat or the guidance list); read with every decision
CREATE TABLE IF NOT EXISTS guidance(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  text TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);

-- a change of where a note is filed (and, for the target root, where its original is): undo by batch
CREATE TABLE IF NOT EXISTS class_moves(
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,
  doc_id TEXT NOT NULL,
  old_class TEXT,
  new_class TEXT,
  old_rel TEXT,                    -- where the original was (it moves only in the target root)
  new_rel TEXT,
  source TEXT,
  ts TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'done'  -- done | undone
);
CREATE INDEX IF NOT EXISTS idx_class_moves_batch ON class_moves(batch_id);

-- a folder dropped into the inbox moves as one unit; its destination is fixed once, so files that were locked on the
-- first pass join the same folder later
CREATE TABLE IF NOT EXISTS inbox_units(
  src TEXT PRIMARY KEY,
  dst TEXT NOT NULL,
  reason TEXT,
  ts TEXT NOT NULL
);

-- S4 organizer
CREATE TABLE IF NOT EXISTS meta(
  doc_id TEXT PRIMARY KEY,
  customer TEXT,
  project TEXT,
  doc_type TEXT,
  year TEXT,
  confidence REAL,
  source TEXT,                     -- rules | llm | user
  updated_at TEXT,
  customer_conf REAL,              -- how sure the customer is (a folder-name guess is not yet a known customer)
  topic TEXT,                      -- what the document is about, in a few words (the AI's reading)
  summary TEXT                     -- one sentence
);
CREATE TABLE IF NOT EXISTS projects(
  project_id TEXT PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  customer TEXT,
  note_path TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS rules(
  version INTEGER PRIMARY KEY,
  text TEXT,                       -- the sentence the user wrote
  json TEXT NOT NULL,
  approved INTEGER NOT NULL DEFAULT 0,
  created_at TEXT,
  approved_at TEXT
);
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY,
  rules_version INTEGER,
  created_at TEXT,
  state TEXT NOT NULL              -- draft | executed
);
CREATE TABLE IF NOT EXISTS plan_items(
  id INTEGER PRIMARY KEY,
  plan_id TEXT NOT NULL,
  doc_id TEXT NOT NULL,
  root TEXT NOT NULL,
  src_rel TEXT NOT NULL,
  dst_rel TEXT NOT NULL,
  reason TEXT,
  state TEXT NOT NULL,             -- proposed | done | skipped | failed
  detail TEXT,
  batch_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_plan_items ON plan_items(plan_id);
CREATE TABLE IF NOT EXISTS examples(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  doc_id TEXT,
  summary TEXT,
  folder TEXT NOT NULL             -- where the user put a document the AI was unsure about
);

CREATE TABLE IF NOT EXISTS kv(
  k TEXT PRIMARY KEY,
  v TEXT
);
CREATE TABLE IF NOT EXISTS refusals(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  doc_id TEXT,
  sha256 TEXT,
  folder TEXT NOT NULL             -- the user took the document out of this folder: the AI does not put it back
);
CREATE INDEX IF NOT EXISTS idx_refusals_doc ON refusals(doc_id);
"""


def under(prefix: str) -> str:
    """LIKE pattern for paths below `prefix` (use with ESCAPE '\\'): '_' and '%' in names are letters, not wildcards
    ('분류대기/A_1/%' must not take 'AB1')."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for attempt in range(20):  # switching a brand-new DB to WAL needs a moment of exclusivity
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError:
            if attempt == 19:
                raise
            time.sleep(0.25)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    meta_cols = {r[1] for r in conn.execute("PRAGMA table_info(meta)")}
    for col in ("customer_conf REAL", "topic TEXT", "summary TEXT"):  # DBs made before these columns
        if col.split()[0] not in meta_cols:
            conn.execute(f"ALTER TABLE meta ADD COLUMN {col}")
    doc_cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    for col in ("class_dir TEXT", "class_source TEXT"):
        if col.split()[0] not in doc_cols:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {col}")
    move_cols = {r[1] for r in conn.execute("PRAGMA table_info(class_moves)")}
    if "sha256" not in move_cols:  # the content filed: 되돌리기 leaves a file replaced since then alone
        conn.execute("ALTER TABLE class_moves ADD COLUMN sha256 TEXT")
    from .search.index import ensure_schema  # FTS tables live next to the documents table
    ensure_schema(conn)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Nestable atomic block (SAVEPOINT). Everything inside commits together or not at all."""
    name = "sp_" + uuid.uuid4().hex[:8]
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield conn
    except BaseException:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
        raise
    conn.execute(f"RELEASE {name}")


def log_event(conn: sqlite3.Connection, kind: str, *, doc_id: str | None = None, path: str | None = None, detail=None) -> None:
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False)
    conn.execute(
        "INSERT INTO events(ts, kind, doc_id, path, detail) VALUES (?,?,?,?,?)",
        (now_iso(), kind, doc_id, path, detail),
    )


def add_review(conn: sqlite3.Connection, kind: str, *, path: str | None = None, doc_id: str | None = None,
               reason: str | None = None, payload=None) -> int:
    if payload is not None and not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO review(ts, kind, path, doc_id, reason, payload) VALUES (?,?,?,?,?,?)",
        (now_iso(), kind, path, doc_id, reason, payload),
    )
    return cur.lastrowid
