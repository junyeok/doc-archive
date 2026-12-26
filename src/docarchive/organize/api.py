"""HTTP routes for 분류·정리 (registered by server.app.create_app)."""
from __future__ import annotations

import contextlib
import threading

from fastapi import Body, FastAPI, HTTPException

from ..db import connect
from ..llm.client import LLMError
from ..paths import FileChanged
from . import meta as meta_mod
from . import pending as pending_mod
from . import plan as plan_mod
from . import projects as projects_mod
from . import rules as rules_mod


def register(app: FastAPI, cfg, conn, lock, llm, ingestor) -> None:
    @contextlib.contextmanager
    def worker_paused(timeout: float = 3.0):
        """Keep the background worker (watcher/inbox/scan) out while files move. It releases its lock between
        files; if it still does not let go quickly, answer 'busy' instead of freezing the screen."""
        if ingestor is None:
            yield
            return
        if not ingestor.lock.acquire(timeout=timeout):
            raise HTTPException(409, "수집 작업 중입니다. 잠시 후 다시 눌러 주세요")
        try:
            yield
        finally:
            ingestor.lock.release()

    class _Both:
        """The worker's lock and this API's, taken together for one item and given back after (reusable)."""
        def __enter__(self):
            if ingestor is not None and not ingestor.lock.acquire(timeout=30):
                raise HTTPException(409, "수집 작업 중입니다. 잠시 후 다시 눌러 주세요")
            lock.acquire()
            return self

        def __exit__(self, *exc):
            lock.release()
            if ingestor is not None:
                ingestor.lock.release()
    both = _Both()

    @contextlib.contextmanager
    def writing():
        with worker_paused(), lock:
            yield

    job = {"state": "idle", "done": 0, "total": 0, "current": None, "error": None, "failed": 0}
    stop = threading.Event()
    job_lock = threading.Lock()

    @app.get("/api/organize/summary")
    def summary():
        with lock:
            docs = conn.execute("SELECT COUNT(*) FROM documents WHERE status IN ('ok','warning')").fetchone()[0]
            with_meta = conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
            pend = conn.execute("SELECT COUNT(*) FROM review WHERE kind='classify' AND resolved=0").fetchone()[0]
            projects = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
            act = rules_mod.active(conn)
        return {"enabled": cfg.organize.enabled, "threshold": cfg.organize.auto_threshold, "llm": bool(llm.enabled),
                "documents": docs, "with_meta": with_meta, "pending": pend, "projects": projects,
                "active_rules": act["version"] if act else None, "meta_job": job,
                "target_root": cfg.inbox_target_root}

    # ---------------------------------------------------------------- metadata (background)
    @app.post("/api/organize/meta/run")
    def meta_run(payload: dict = Body(default={})):
        with job_lock:  # check-and-start as one step: two clicks never start two jobs
            if job["state"] == "running":
                raise HTTPException(409, "이미 실행 중")
            job.update(state="running", done=0, total=0, current=None, error=None, failed=0)
        only_missing = payload.get("all") is not True
        stop.clear()

        def work():
            c = connect(cfg.db_path)
            try:
                def prog(i, n, name):
                    job.update(done=i, total=n, current=name)
                out = meta_mod.extract_all(c, llm, only_missing=only_missing, progress=prog, stop=stop,
                                           lock=ingestor.lock if ingestor is not None else None)
                job.update(state="done", failed=out["failed"])
            except Exception as e:
                job.update(state="error", error=f"{type(e).__name__}: {e}")
            finally:
                c.close()

        threading.Thread(target=work, name="meta-extract", daemon=True).start()
        return job

    @app.post("/api/organize/meta/stop")
    def meta_stop():
        stop.set()
        return job

    FIELDS = ("customer", "project", "doc_type", "year")

    @app.get("/api/organize/meta/{doc_id}")
    def meta_get(doc_id: str):
        with lock:
            d = conn.execute("SELECT doc_id, root, rel_path FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
            if d is None:
                raise HTTPException(404, "문서를 찾을 수 없음")
            m = conn.execute("SELECT * FROM meta WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(d) | {k: (m[k] if m else None) for k in FIELDS} | {"source": m["source"] if m else None,
                                                                      "doc_types": meta_mod.DOC_TYPES}

    @app.put("/api/organize/meta/{doc_id}")
    def meta_edit(doc_id: str, payload: dict = Body(...)):
        """Only the fields sent are changed; send null or "" to clear one."""
        change = {k: (str(payload[k]).strip()[:60] or None) if payload[k] not in (None, "") else None
                  for k in FIELDS if k in payload}
        if change.get("doc_type") and change["doc_type"] not in meta_mod.DOC_TYPES:
            raise HTTPException(400, "문서 종류가 목록에 없음")
        if change.get("year") and not (len(change["year"]) == 4 and change["year"].isdigit()):
            raise HTTPException(400, "연도는 네 자리 숫자")
        with writing():
            if conn.execute("SELECT 1 FROM documents WHERE doc_id=?", (doc_id,)).fetchone() is None:
                raise HTTPException(404, "문서를 찾을 수 없음")
            cur = conn.execute("SELECT * FROM meta WHERE doc_id=?", (doc_id,)).fetchone()
            m = {k: (cur[k] if cur else None) for k in FIELDS} | change
            meta_mod.save_meta(conn, doc_id, m | {"confidence": 1.0, "source": "user"}, keep_user=False)
            if "project" in change:
                try:
                    projects_mod.set_doc_project(cfg, conn, doc_id, m["project"])
                except OSError as e:
                    raise HTTPException(423, f"노트를 고칠 수 없음(열려 있나요?): {e}")
        return {"ok": True, **m}

    # ---------------------------------------------------------------- 분류대기
    @app.get("/api/organize/pending")
    def pending_list():
        with lock:
            items = pending_mod.list_pending(cfg, conn)
            names = pending_mod.folders(cfg, conn)
        return {"items": items, "folders": names}

    @app.post("/api/organize/pending/rejudge")  # before /pending/{rid}: 'rejudge' is not an id
    def pending_rejudge(payload: dict = Body(default={})):
        from .placer import make_placer
        placer = make_placer(cfg)
        if placer is None:
            raise HTTPException(409, "자동 분류가 꺼져 있습니다(설정 [organize] enabled = true)")
        rid = payload.get("id")
        try:
            rid = int(rid) if rid is not None else None
        except (TypeError, ValueError):
            raise HTTPException(400, "id는 숫자")
        from contextlib import closing
        try:  # both locks per item (the AI reads between them): the worker and other actions get their turns; an own
            # connection, as the AI step uses it without the locks while other requests use the shared one
            with closing(connect(cfg.db_path)) as own:
                return pending_mod.rejudge(cfg, own, placer, rid, lock=both)  # all of them (one item at a time)
        except KeyError:
            raise HTTPException(404, "항목을 찾을 수 없음")

    @app.post("/api/organize/pending/{rid}")
    def pending_resolve(rid: int, payload: dict = Body(...)):
        try:
            with writing():
                return pending_mod.resolve(cfg, conn, rid, str(payload.get("folder", "")))
        except KeyError:
            raise HTTPException(404, "항목을 찾을 수 없음")
        except PermissionError:
            raise HTTPException(423, "파일이 사용 중입니다. 닫고 다시 시도하세요")
        except FileChanged:
            raise HTTPException(409, "파일이 방금 바뀌었습니다. 잠시 후 다시 시도하세요")
        except (ValueError, OSError) as e:
            raise HTTPException(409, str(e))

    # ---------------------------------------------------------------- rules
    @app.get("/api/organize/rules")
    def rules_list():
        with lock:
            act = rules_mod.active(conn)
            return {"active": act["version"] if act else None, "history": rules_mod.history(conn),
                    "doc_types": meta_mod.DOC_TYPES}

    @app.post("/api/organize/rules/draft")
    def rules_draft(payload: dict = Body(...)):
        text = str(payload.get("text", "")).strip()
        if not text:
            raise HTTPException(400, "정리 기준을 문장으로 적어 주세요")
        if not llm.enabled:
            raise HTTPException(409, "AI가 꺼져 있습니다. 아래 JSON을 직접 고쳐 저장할 수 있습니다")
        with lock:
            known = meta_mod.known_names(conn)
        try:
            return {"rules": rules_mod.draft(llm, text, known, [r.name for r in cfg.roots])}
        except LLMError as e:
            raise HTTPException(502, f"AI 응답 실패: {e}")
        except rules_mod.RuleError as e:
            raise HTTPException(422, f"AI가 만든 규칙이 올바르지 않음: {e}")

    @app.post("/api/organize/rules")
    def rules_save(payload: dict = Body(...)):
        try:
            with lock:
                v = rules_mod.save(conn, str(payload.get("text", ""))[:2000], payload.get("rules"),
                                   [r.name for r in cfg.roots])
                return rules_mod.get(conn, v)
        except rules_mod.RuleError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/organize/rules/{version}/approve")
    def rules_approve(version: int):
        with lock:
            try:
                rules_mod.approve(conn, version)
            except KeyError:
                raise HTTPException(404, "규칙 버전을 찾을 수 없음")
            return rules_mod.get(conn, version)

    @app.post("/api/organize/rules/{version}/unapprove")
    def rules_unapprove(version: int):
        with lock:
            try:
                rules_mod.unapprove(conn, version)
            except KeyError:
                raise HTTPException(404, "규칙 버전을 찾을 수 없음")
            return rules_mod.get(conn, version)

    # ---------------------------------------------------------------- plans
    @app.post("/api/organize/plan")
    def plan_make(payload: dict = Body(...)):
        try:
            version = int(payload.get("version"))
        except (TypeError, ValueError):
            raise HTTPException(400, "규칙 버전을 고르세요")
        with lock:
            try:
                return plan_mod.make_plan(cfg, conn, version)
            except KeyError as e:
                raise HTTPException(404, str(e))

    @app.get("/api/organize/plan/{plan_id}")
    def plan_get(plan_id: str):
        with lock:
            try:
                return plan_mod.get_plan(conn, plan_id)
            except KeyError:
                raise HTTPException(404, "계획을 찾을 수 없음")

    @app.post("/api/organize/plan/{plan_id}/execute")
    def plan_execute(plan_id: str, payload: dict = Body(...)):
        ids = payload.get("item_ids")
        if not isinstance(ids, list) or not ids:
            raise HTTPException(400, "옮길 항목을 고르세요")
        try:
            with worker_paused():  # the API lock is taken per item inside: searches keep working meanwhile
                return plan_mod.execute(cfg, conn, plan_id, [int(i) for i in ids], lock=lock)
        except KeyError:
            raise HTTPException(404, "계획을 찾을 수 없음")
        except PermissionError as e:
            raise HTTPException(403, str(e))

    @app.get("/api/organize/batches")
    def batch_list():
        with lock:
            return plan_mod.batches(conn)

    @app.post("/api/organize/batches/{batch_id}/undo")
    def batch_undo(batch_id: str, upto: int | None = None):
        try:
            with worker_paused():
                return plan_mod.undo(cfg, conn, batch_id, lock=lock, upto=upto)
        except KeyError:
            raise HTTPException(404, "되돌릴 이동이 없음")
        except ValueError as e:
            raise HTTPException(400, str(e))

    # ---------------------------------------------------------------- projects
    @app.post("/api/organize/projects/refresh")
    def projects_refresh():
        with worker_paused():
            return projects_mod.refresh(cfg, conn, lock=lock)

    # ---------------------------------------------------------------- AI와 대화, 분류 기준
    from .. import chat as chat_mod

    @app.post("/api/chat")
    def chat_send(payload: dict = Body(...)):
        msg = str(payload.get("message", "")).strip()
        if not msg:
            raise HTTPException(400, "말을 적어 주세요")
        shown = payload.get("shown") if isinstance(payload.get("shown"), list) else []
        prev = str(payload.get("prev") or "")[:300]
        return chat_mod.handle(cfg, conn, app.state.engine, llm, msg, shown, lock=lock,
                               ingest=ingestor.status if ingestor else None, prev=prev)

    @app.post("/api/chat/apply")
    def chat_apply(payload: dict = Body(...)):
        prop = payload.get("proposal") if isinstance(payload.get("proposal"), dict) else {}
        try:
            with worker_paused(timeout=10):  # the API lock is taken per document inside
                return chat_mod.apply(cfg, conn, prop, lock=lock, ingestor=ingestor)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/guidance")
    def guidance_get():
        from .classes import class_folders
        with lock:
            folders = class_folders(cfg, conn)
            return {"items": chat_mod.guidance_list(conn), "help": chat_mod.help_text(folders),
                    "examples": chat_mod.help_examples(folders)}

    @app.post("/api/guidance")
    def guidance_add(payload: dict = Body(...)):
        try:
            return chat_mod.apply(cfg, conn, {"kind": "guide", "text": payload.get("text")}, lock=lock,
                                  ingestor=ingestor)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/guidance/{gid}/delete")
    def guidance_delete(gid: int):
        with lock:
            ok = chat_mod.guidance_off(conn, gid)
        if not ok:
            raise HTTPException(404, "기준을 찾을 수 없음")
        if ingestor is not None:
            ingestor.rejudge_soon()
        return {"ok": True}
