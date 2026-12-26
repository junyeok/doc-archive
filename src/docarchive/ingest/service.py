"""Background loop: watcher events, inbox polling, nightly full reconcile. One worker thread = no write races."""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

from ..config import Config
from ..db import connect, log_event
from ..paths import READABLE_SQL, long_path
from .inbox import process_inbox, recover_interrupted_moves
from .scanner import handle_path_event, scan_root

log = logging.getLogger("docarchive")


class _Handler:
    def __init__(self, q: "queue.Queue[Path]"):
        self.q = q

    def dispatch(self, event):  # watchdog API
        if event.is_directory:
            return
        self.q.put(Path(event.src_path))
        dest = getattr(event, "dest_path", None)
        if dest:
            self.q.put(Path(dest))


# What the AI reads in the background: documents with text (see paths.READABLE_SQL); the rest is never read one by one
READABLE = READABLE_SQL
INBOX_BATCH = 5  # inbox items per round (grouping and re-judging run between rounds)
PROJECT_NOTES_EVERY = 300.0  # seconds between writes of the project notes (only changed ones are written)


class Ingestor:
    def __init__(self, cfg: Config, placer=None, *, inbox_interval: float = 5.0, nightly_hour: int = 2,
                 scan_on_start: bool = True, use_watcher: bool = True):
        self.cfg = cfg
        self.placer = placer
        self.inbox_interval = inbox_interval
        self.nightly_hour = nightly_hour
        self.scan_on_start = scan_on_start
        self.use_watcher = use_watcher
        self.events: "queue.Queue[Path]" = queue.Queue()
        self.stop_flag = threading.Event()
        self.thread: threading.Thread | None = None
        self.observer = None
        self.status: dict = {"state": "idle", "progress": None, "last_scan": None, "last_error": None,
                             "inbox": {"total": 0, "done": 0, "current": None, "waiting": [], "recent": []},
                             "rejudge": None, "classify": {"done": 0, "total": 0, "current": None}, "grouped": None}
        self._ai_ok = (0.0, False)
        self._ai_backoff = 0.0
        self._subjects_dirty = True  # one gathering pass soon after start (subjects read in an earlier run)
        # 분류대기 is judged again when what the judgement rests on changes (folders, the user's guidance and
        # examples) or when items wait for an AI that did not answer; looked at once a minute
        self.rejudge_every = 60.0
        self._judged = None      # basis the whole of 분류대기 was judged on
        self._judging = (None, 0)  # basis being worked through, and the last review id done
        self._failed: dict[str, tuple[int, float]] = {}  # documents the AI failed on: (times, retry after)
        self._group_offset = 0
        self._retry: dict[int, float] = {}  # 분류대기 entries the AI failed on: tried again after this time
        self.lock = threading.Lock()  # held while the worker writes; API readers use their own connection
        self.paused = threading.Event()  # 자동 정리 off (from the screen): inbox and re-judging wait; search goes on

    def start(self):
        try:  # before the watcher, so a never-used target root that we create is watched too
            from contextlib import closing
            from .scanner import ensure_target_root
            with closing(connect(self.cfg.db_path)) as c:
                for r in self.cfg.roots:
                    ensure_target_root(self.cfg, c, r)
        except Exception as e:
            log.warning("문서함 폴더 준비 실패: %s", e)
        if self.use_watcher:
            try:
                from watchdog.observers import Observer
                self.observer = Observer()
                h = _Handler(self.events)
                for r in self.cfg.roots:
                    if r.path.exists():
                        self.observer.schedule(h, str(r.path), recursive=True)
                # notes moved in Obsidian are the user's 분류: watched from the first run (made now if missing)
                self.cfg.vault.mkdir(parents=True, exist_ok=True)
                self.observer.schedule(h, str(self.cfg.vault), recursive=True)
                self.observer.start()
            except Exception as e:  # watcher is an optimisation; nightly scan still reconciles
                log.warning("watcher unavailable: %s", e)
                self.observer = None
        self.thread = threading.Thread(target=self._run, name="ingestor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag.set()
        if self.observer:
            self.observer.stop()
            self.observer.join(timeout=5)
        if self.thread:
            self.thread.join(timeout=30)

    def request_full_scan(self):
        self.events.put(Path("::full-scan::"))

    def _progress(self, i, n, rel):
        self.status["progress"] = {"done": i, "total": n, "current": rel}

    def full_scan(self, conn):
        """Called WITHOUT self.lock: scan_root takes it per file."""
        self.status["state"] = "scanning"
        for r in self.cfg.roots:
            stats = scan_root(self.cfg, conn, r, progress=self._progress, lock=self.lock)
            log.info("scan %s: %s", r.name, stats)
        self.status.update(state="idle", progress=None, last_scan=datetime.now().isoformat(timespec="seconds"))

    def _run(self):
        conn = connect(self.cfg.db_path)
        with self.lock:
            from ..search.index import RestoreError, restore_if_db_lost
            try:
                restore_if_db_lost(self.cfg, conn)  # lost DB: notes keep their doc_ids
            except RestoreError as e:
                self.status.update(state="blocked", last_error=str(e))
                log.error("%s", e)
                log_event(conn, "ingest_blocked", detail=str(e))
                conn.close()
                return  # search keeps working; collecting waits until the user fixes the setup
            recover_interrupted_moves(conn)
        if self.scan_on_start:  # notes moved while the program was off first: the scan would remake them in place
            self._safe(lambda: self._reconcile(conn))
            self._safe(lambda: self.full_scan(conn))
        last_inbox = 0.0
        last_projects = time.time() - PROJECT_NOTES_EVERY + 60  # first a minute after start
        last_rejudge = time.time() - self.rejudge_every + 60
        last_nightly = datetime.now().date()
        while not self.stop_flag.is_set():
            try:
                path = self.events.get(timeout=1.0)
            except queue.Empty:
                path = None
            # the lock is held per file (events, inbox files, scanned files), never for a whole run,
            # so the screen's organize actions get a turn between files
            if path is not None:
                batch = {path}
                time.sleep(0.5)  # coalesce bursts (Office writes several temp files)
                while not self.events.empty():
                    batch.add(self.events.get_nowait())
                if Path("::full-scan::") in batch:
                    self._safe(lambda: self._reconcile(conn))
                    self._safe(lambda: self.full_scan(conn))
                else:
                    for p in batch:
                        if self.cfg.vault in p.parents:
                            if p.suffix == ".md" and p.exists():
                                from ..organize.classes import note_moved
                                with self.lock:
                                    self._safe(lambda p=p: note_moved(self.cfg, conn, p))
                            continue
                        if self.cfg.inbox and self.cfg.inbox in p.parents:
                            continue
                        with self.lock:
                            self._safe(lambda p=p: handle_path_event(self.cfg, conn, p))
            if self.paused.is_set():
                continue  # file events above keep the index current; organizing waits until switched on
            if self.cfg.inbox and time.time() - last_inbox >= self.inbox_interval:
                self._safe(lambda: self._inbox_round(conn))
                # counted from the end of the round: the moves it made are taken in and the reading/grouping step
                # below gets its turn before the next round
                last_inbox = time.time()
            if self.placer is not None and time.time() - last_rejudge >= self.rejudge_every:
                last_rejudge = time.time()
                self._safe(lambda: self._rejudge_round(conn))
            if self.placer is not None and self.events.empty():
                self._safe(lambda: self._classify_round(conn))  # one document per turn: the inbox stays quick
            if time.time() - last_projects >= PROJECT_NOTES_EVERY:
                last_projects = time.time()
                self._safe(lambda: self._project_notes(conn))
            today = datetime.now().date()
            if today != last_nightly and datetime.now().hour >= self.nightly_hour:
                last_nightly = today
                self._safe(lambda: self._reconcile(conn))
                self._safe(lambda: self.full_scan(conn))
        conn.close()

    def _inbox_round(self, conn):
        st = self.status["inbox"]

        def on_item(done, total, path, item):
            st.update(total=total, done=done, current=path.name if item is None else None)
            if item is None:
                return
            entry = {"name": path.name, "action": item.action, "detail": item.detail,
                     "dst": item.dst, "ts": datetime.now().isoformat(timespec="seconds")}
            others = [w for w in st["waiting"] if w["name"] != path.name]  # the list is kept current item by item
            if item.action == "pending":
                self._subjects_dirty = True  # a waiting subject more: the grouping step may make its folder
            if item.action in ("waiting", "locked", "partial"):
                st["waiting"] = others + [entry]
            else:
                st["waiting"] = others
                st["recent"] = ([entry] + st["recent"])[:50]

        # a few items per round: between rounds the grouping step can make folders for what is waiting (with the
        # whole inbox in one round, no folder appeared until it was empty and everything piled into the one there was)
        out = process_inbox(self.cfg, conn, self.placer, lock=self.lock, on_item=on_item, stop=self.paused.is_set,
                            limit=INBOX_BATCH)
        seen = {Path(i.path).name for i in out}
        st.update(waiting=[w for w in st["waiting"] if w["name"] in seen], current=None)  # gone from the inbox

    def _project_notes(self, conn):
        """The project notes the document notes link to ([[_프로젝트/…]]): written as projects change, so the links
        in Obsidian (and its graph) lead somewhere."""
        from ..organize.projects import write_project_notes
        with self.lock:
            written, removed = write_project_notes(self.cfg, conn)
        if written or removed:
            log.info("프로젝트 노트 %d개 씀, %d개 지움", written, removed)

    def _reconcile(self, conn):
        """Notes moved in Obsidian while the program was off."""
        from ..organize.classes import reconcile_vault
        n = reconcile_vault(self.cfg, conn, lock=self.lock)
        if n:
            log.info("Obsidian에서 옮긴 노트 %d개를 분류로 반영", n)

    def _ai_ready(self) -> bool:
        t, ok = self._ai_ok
        if time.time() - t > 30:
            ok = ai_alive(self.cfg)
            self._ai_ok = (time.time(), ok)
        return ok

    def _classify_round(self, conn) -> bool:
        """The existing archive is read by the AI one document at a time (its notes start next to the originals):
        the document gets its summary and subject, and is filed where an existing 분류 folder shares its subject.
        Documents that fit nowhere yet are gathered by subject (grouping). True when a document was read."""
        if not (self.cfg.llm.enabled and self.cfg.organize.enabled) or time.time() < self._ai_backoff:
            return False
        st = self.status["classify"]
        now = time.time()
        skip = [d for d, (n, until) in self._failed.items() if until > now][:200]
        marks = ",".join("?" * len(skip)) or "''"
        with self.lock:
            row = conn.execute(
                "SELECT d.* FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id WHERE d.status IN ('ok','warning') "
                f"AND {READABLE} AND d.class_dir IS NULL AND (m.doc_id IS NULL OR ((m.topic IS NULL OR m.topic='') "
                f"AND m.source<>'user')) AND d.doc_id NOT IN ({marks}) "
                "ORDER BY d.first_seen, d.doc_id LIMIT 1", skip).fetchone()
            if row is not None:
                total = conn.execute("SELECT COUNT(*) FROM documents d WHERE d.status IN ('ok','warning') "
                                     f"AND {READABLE}").fetchone()[0]
                done = conn.execute("SELECT COUNT(*) FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id "
                                    f"WHERE d.status IN ('ok','warning') AND {READABLE} AND (d.class_dir IS NOT NULL "
                                    "OR (m.topic IS NOT NULL AND m.topic<>''))").fetchone()[0]
        if row is None:  # everything read: gather the waiting subjects (outside the lock, which grouping takes)
            st.update(current=None)
            if self._subjects_dirty and self._ai_ready():
                self._subjects_dirty = False
                self._group(conn)
            return False
        if not self._ai_ready():
            return False
        from ..ingest.pipeline import result_from_db
        from ..organize.classes import set_class
        from ..organize.meta import save_meta
        from .pipeline import rerender_note
        st.update(done=done, total=total, current=Path(row["rel_path"]).name)
        root = self.cfg.root(row["root"])
        from ..organize.placer import guidance_sig
        with self.lock:
            result = result_from_db(conn, row)
            rules_before = guidance_sig(conn)
        # the AI reads without the lock (seconds to a minute on a small GPU): the screen's actions go on meanwhile
        placement = self.placer(self.cfg, conn, root.path / Path(row["rel_path"]), result)
        meta = placement.meta or {}
        if meta.get("source") == "fallback":
            st.update(current=None)  # not "reading" any more: the screen shows the AI state instead
            if ai_alive(self.cfg):  # the server answers others: this document is the trouble; the rest go on
                n = self._failed.get(row["doc_id"], (0, 0))[0] + 1
                self._failed[row["doc_id"]] = (n, time.time() + min(3600 * 24, 600 * 4 ** (n - 1)))
                return True
            self._ai_backoff = time.time() + 120  # the AI did not answer: try again in a while
            return False
        self._failed.pop(row["doc_id"], None)
        with self.lock:
            cur = conn.execute("SELECT rel_path, class_dir, note_path, sha256 FROM documents WHERE doc_id=? AND status "
                               "IN ('ok','warning')", (row["doc_id"],)).fetchone()
            if cur is None or cur["sha256"] != row["sha256"]:
                return True  # gone or re-saved while the AI read: the new content is read on a later turn
            save_meta(conn, row["doc_id"], meta)
            self._subjects_dirty = True
            parts = PurePosixPath(cur["rel_path"]).parts
            in_unit = row["root"] == self.cfg.inbox_target_root and len(parts) >= 3 and parts[0] == "분류대기"
            note_gone = bool(cur["note_path"]) and not os.path.exists(long_path(self.cfg.vault / Path(cur["note_path"])))
            if note_gone:
                pass  # moved in Obsidian while the AI read: that event is handled next, the user's place stands
            elif cur["class_dir"] or cur["rel_path"] != row["rel_path"]:
                rerender_note(self.cfg, conn, row["doc_id"])  # filed or moved by the user meanwhile: theirs stands
            elif guidance_sig(conn) != rules_before:
                rerender_note(self.cfg, conn, row["doc_id"])  # the rules changed while it read: filed later
            elif placement.rel_dir and not in_unit:  # a dropped folder moves as one (re-judging, grouping)
                import uuid
                try:
                    set_class(self.cfg, conn, row["doc_id"], placement.rel_dir,
                              source="rule" if placement.reason.startswith("정리 기준") else "ai",
                              batch="ai-" + datetime.now().strftime("%Y%m%d"), reason=placement.reason)
                except OSError:
                    pass  # in use: it stays next to its original and is filed with its subject later
            else:
                rerender_note(self.cfg, conn, row["doc_id"])  # summary and subject into the note
        st.update(done=done + 1)
        if (done + 1) % 25 == 0:
            self._group(conn)
        return True

    def _group(self, conn):
        from ..llm.client import LLMClient
        from ..organize.grouping import group_subjects
        out = group_subjects(self.cfg, conn, LLMClient(self.cfg.llm), lock=self.lock, offset=self._group_offset,
                             min_group=self.cfg.organize.min_group)
        self._group_offset += 60  # many subjects: the next round looks at the next ones
        if out["filed"]:
            self.status["grouped"] = out | {"ts": datetime.now().isoformat(timespec="seconds")}
            log.info("주제로 묶음: %s", out)

    def rejudge_soon(self):
        """The user changed what filing rests on (guidance, from the screen): judge 분류대기 again and regroup."""
        self._judged = None
        self._subjects_dirty = True

    def _basis(self, conn):
        from ..organize.classes import class_folders
        g = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM guidance WHERE active=1").fetchone()
        e = conn.execute("SELECT COUNT(*) FROM examples").fetchone()
        return (tuple(class_folders(self.cfg, conn)), tuple(g), tuple(e))

    def _rejudge_round(self, conn):
        """Judge 분류대기 again without anyone clicking: when the basis changed, and while items wait for the AI.
        (Also: originals that could not follow their note earlier try again.)"""
        from ..organize.classes import follow_originals
        follow_originals(self.cfg, conn, lock=self.lock)
        if not (self.cfg.llm.enabled and self.cfg.organize.enabled):
            return
        with self.lock:
            if not conn.execute("SELECT 1 FROM review WHERE kind='classify' AND resolved=0 LIMIT 1").fetchone():
                return
            basis = self._basis(conn)
            unanswered = conn.execute("SELECT 1 FROM review WHERE kind='classify' AND resolved=0 AND "
                                      "reason LIKE '%AI 응답이 없%' LIMIT 1").fetchone()
        if basis == self._judged and not unanswered:
            due = [rid for rid, t in self._retry.items() if t <= time.time()]
            if due and ai_alive(self.cfg):  # an item the AI failed on once: tried again on its own, later
                from ..organize.pending import rejudge
                rid = due[0]
                try:
                    out = rejudge(self.cfg, conn, self.placer, review_id=rid, lock=self.lock)
                except KeyError:
                    out = {"ai_failed": False}
                if out.get("ai_failed"):
                    self._retry[rid] = time.time() + 3600
                else:
                    self._retry.pop(rid, None)
            return  # judged on exactly this; the AI would answer the same
        if basis != self._judging[0]:
            self._judging = (basis, 0)
        if not ai_alive(self.cfg):
            return
        from ..organize.pending import rejudge
        out = rejudge(self.cfg, conn, self.placer, limit=30, lock=self.lock, after=self._judging[1],
                      stop=self.paused.is_set)
        if out["ai_failed"]:
            self._judging = (basis, out["last_id"])
            if out.get("failed_id"):
                self._retry[out["failed_id"]] = time.time() + 600
            return
        self._judging = (basis, 0) if not out["more"] else (basis, out["last_id"])
        if not out["more"]:
            self._judged = basis
        self.status["rejudge"] = out | {"ts": datetime.now().isoformat(timespec="seconds")}
        log.info("분류대기 다시 판단: %s", out)
        self._subjects_dirty = True  # subjects may have changed: gathered when the reading is idle (_classify_round)

    def _safe(self, fn):
        try:
            return fn()
        except Exception as e:
            self.status["last_error"] = f"{type(e).__name__}: {e}"
            log.exception("ingest error")
            try:
                log_event(connect(self.cfg.db_path), "ingest_error", detail=str(e))
            except Exception:
                pass
            return None


def ai_alive(cfg: Config) -> bool:
    """The local AI server answers (not while it is still loading the model)."""
    try:
        import httpx
        return httpx.get(cfg.llm.base_url.rstrip("/") + "/models", timeout=2, trust_env=False).status_code == 200
    except Exception:
        return False
