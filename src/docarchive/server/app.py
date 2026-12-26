"""Local web app (127.0.0.1 only). Every /api call needs the per-start token embedded in the page."""
from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import threading
from pathlib import Path, PurePosixPath

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..config import Config
from ..db import connect
from ..paths import RUNNABLE_EXTS, safe_heading
from ..search.engine import SearchEngine
from . import opener

log = logging.getLogger("docarchive")
WEB = Path(__file__).resolve().parent.parent / "web"


def _filters(d) -> dict:
    """Filters from the browser: exts may come as "pptx,docx" or a list."""
    d = d if isinstance(d, dict) else {}
    exts = d.get("exts") or []
    if isinstance(exts, str):
        exts = [e for e in exts.split(",") if e]
    return {"exts": [str(e) for e in exts], "folder": d.get("folder") or None, "root": d.get("root") or None,
            "author": d.get("author") or None, "date_from": d.get("date_from") or None,
            "date_to": d.get("date_to") or None, "include_missing": d.get("include_missing", True) is not False}


def create_app(cfg: Config, ingestor=None, *, opener_mod=opener, token: str | None = None, llm=None,
               control=None) -> FastAPI:
    app = FastAPI(title="doc-archive", docs_url=None, redoc_url=None, openapi_url=None)
    token = token or secrets.token_urlsafe(24)
    conn = connect(cfg.db_path)
    engine = SearchEngine(cfg, conn)
    lock = threading.Lock()
    allowed_hosts = {f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}", "testserver"}
    app.state.token = token
    app.state.engine = engine
    app.state.conn = conn
    app.state.lock = lock
    app.state.cfg = cfg
    app.state.ingestor = ingestor
    from .control import Control
    control = control or Control(cfg, ingestor)
    app.state.control = control
    if llm is None:
        from ..llm.client import LLMClient
        llm = LLMClient(cfg.llm, screen=True)  # every call from the screen has a person waiting
    app.state.llm = llm

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host", "") not in allowed_hosts:  # DNS-rebinding guard
            return JSONResponse({"detail": "forbidden host"}, status_code=403)
        if request.url.path.startswith("/api/") and request.headers.get("x-token") != token:
            return JSONResponse({"detail": "bad token"}, status_code=403)
        return await call_next(request)

    def page(name: str) -> HTMLResponse:
        html = (WEB / name).read_text(encoding="utf-8").replace("__TOKEN__", token)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def index():
        return page("index.html")

    def script(name: str):
        from fastapi.responses import Response
        p = WEB / name
        body = p.read_text(encoding="utf-8") if p.exists() else ""
        return Response(body, media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/organize.js")
    def organize_js():
        return script("organize.js")

    @app.get("/chat.js")
    def chat_js():
        return script("chat.js")

    FONTS = {"PretendardVariable.woff2": "font/woff2"}  # shipped with the app: the screen looks the same offline

    @app.get("/fonts/{name}")
    def font(name: str):
        from fastapi.responses import Response
        if name not in FONTS or not (WEB / "fonts" / name).is_file():
            raise HTTPException(404, "없음")
        return Response((WEB / "fonts" / name).read_bytes(), media_type=FONTS[name],
                        headers={"Cache-Control": "public, max-age=31536000"})

    @app.get("/api/folders")
    def folders():
        """The 분류 folders at the top level with their document counts (the home screen's list)."""
        from collections import Counter
        from pathlib import PurePosixPath
        with lock:
            rows = conn.execute("SELECT class_dir, COUNT(*) FROM documents WHERE class_dir IS NOT NULL "
                                "AND status IN ('ok','warning') GROUP BY class_dir").fetchall()
        tops: Counter = Counter()
        for d, n in rows:
            tops[PurePosixPath(d).parts[0]] += n
        return {"folders": [{"name": k, "n": v} for k, v in tops.most_common()]}

    @app.get("/api/search")
    def search(q: str, exts: str = "", folder: str = "", root: str = "", author: str = "", date_from: str = "",
               date_to: str = "", include_missing: bool = True, limit: int = 30):
        filters = _filters({"exts": exts, "folder": folder, "root": root, "author": author, "date_from": date_from,
                            "date_to": date_to, "include_missing": include_missing})
        with lock:
            return engine.search(q, limit=max(1, min(limit, 100)), filters=filters)

    @app.post("/api/clue")
    def clue(payload: dict = Body(...)):
        from ..search.clue import clue_search
        text = str(payload.get("q", "")).strip()[:500]
        if not text:
            raise HTTPException(400, "단서를 입력하세요")
        lst = lambda v: [str(x) for x in v][:50] if isinstance(v, list) else []  # noqa: E731
        return clue_search(engine, llm, text, filters=_filters(payload.get("filters")),
                           interpretation=payload.get("interpretation") or None, removed=lst(payload.get("removed")),
                           pinned=lst(payload.get("pinned")), limit=max(1, min(int(payload.get("limit", 20)), 50)),
                           lock=lock, rerank=payload.get("rerank") is not False)

    def _doc(doc_id: str):
        with lock:
            row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "문서를 찾을 수 없음")
        return row

    @app.post("/api/open")
    def open_target(payload: dict = Body(...)):
        row = _doc(str(payload.get("doc_id", "")))
        what = payload.get("target", "source")
        try:
            if what == "source":
                opener_mod.open_file(_source_path(row))
            elif what == "folder":
                opener_mod.reveal_in_folder(_source_path(row, reveal=True))
            elif what == "note":
                if not row["note_path"]:
                    raise HTTPException(409, "노트가 없음")
                anchor = payload.get("anchor")
                if anchor is not None:
                    with lock:  # only a heading/block of this very document; written as the note writes it
                        sec = conn.execute("SELECT anchor, heading FROM sections WHERE doc_id=? AND (anchor=? OR heading=?)",
                                           (row["doc_id"], str(anchor), str(anchor))).fetchone()
                    anchor = (sec["anchor"] or safe_heading(sec["heading"] or "") or None) if sec else None
                opener_mod.open_uri(opener.obsidian_uri(cfg.obsidian_vault_name, row["note_path"], anchor))
            else:
                raise HTTPException(400, "알 수 없는 대상")
        except FileNotFoundError:
            raise HTTPException(410, "원본 파일이 없음(옮겨졌거나 삭제됨)")
        except opener.OpenError as e:
            raise HTTPException(500, str(e))
        return {"ok": True}

    def _source_path(row, reveal: bool = False) -> Path:
        """Only a file inside its registered root, and never one that would run (a tampered note must not open
        anything else; '폴더 열기' still shows a runnable file in Explorer)."""
        try:
            root = cfg.root(row["root"]).path
        except KeyError:
            raise HTTPException(409, "설정에 없는 문서함")
        rel = row["rel_path"] or ""
        p = PurePosixPath(rel.replace("\\", "/"))
        if not rel or rel.startswith(("/", "\\")) or (len(rel) > 1 and rel[1] == ":") or ".." in p.parts \
                or (p.suffix.lower() in RUNNABLE_EXTS and not reveal):
            raise HTTPException(409, "문서함 밖 경로나 실행 파일은 열지 않음(폴더 열기로 보세요)")
        src = root / Path(*p.parts)
        try:
            Path(os.path.realpath(src)).relative_to(os.path.realpath(root))
        except ValueError:
            raise HTTPException(409, "문서함 밖 경로는 열지 않음")
        return src

    @app.get("/api/doc/{doc_id}")
    def doc_detail(doc_id: str):
        row = _doc(doc_id)
        with lock:
            secs = conn.execute("SELECT heading, anchor, loc FROM sections WHERE doc_id=? ORDER BY ord", (doc_id,)).fetchall()
        d = dict(row)
        d["source"] = str(cfg.root(row["root"]).path / Path(row["rel_path"])) if row["root"] in {r.name for r in cfg.roots} else None
        d["sections"] = [dict(s) | {"loc": json.loads(s["loc"] or "{}")} for s in secs]
        return d

    @app.get("/api/status")
    def status():
        with lock:
            counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM documents GROUP BY status")}
            # 분류 대기 has its own count and tab: '확인 필요' is the rest (conversion failures and the like)
            review = conn.execute("SELECT COUNT(*) FROM review WHERE resolved=0 AND kind<>'classify'").fetchone()[0]
            recent = [dict(r) for r in conn.execute("SELECT ts, kind, path, detail FROM events ORDER BY id DESC LIMIT 30")]
        pending = conn.execute("SELECT COUNT(*) FROM review WHERE kind='classify' AND resolved=0").fetchone()[0]
        drm = conn.execute("SELECT COUNT(*) FROM documents WHERE status IN ('ok','warning') AND "
                           "status_detail LIKE '%DRM%'").fetchone()[0]
        return {"documents": counts, "open_review": review, "ingest": ingestor.status if ingestor else None,
                "recent": recent, "roots": [{"name": r.name, "path": str(r.path), "mode": r.mode} for r in cfg.roots],
                "inbox": str(cfg.inbox) if cfg.inbox else None, "llm": cfg.llm.enabled, "pending": pending, "drm": drm,
                "control": control.state()}

    @app.get("/api/control")
    def control_get():
        return control.state() | {"autostart": control.autostart()}

    @app.post("/api/control")
    def control_set(payload: dict = Body(...)):
        if payload.get("quit"):
            if not control.quit():
                raise HTTPException(409, "이 실행 방식에서는 끌 수 없습니다")
            return {"ok": True, "quitting": True}
        if "auto" in payload:
            control.set_auto(bool(payload["auto"]))
        if "ai" in payload:
            why = control.set_ai(bool(payload["ai"]))
            if why:
                raise HTTPException(409, why)
        if "autostart" in payload:
            why = control.set_autostart(bool(payload["autostart"]))
            if why:
                raise HTTPException(409, why)
        return control.state() | {"autostart": control.autostart()}

    @app.get("/api/review")
    def review_list(include_resolved: bool = False, classify: bool = True):
        with lock:  # classify=false: 확인이 필요한 문서 only (분류 대기 has its own list), cut after filtering
            rows = conn.execute("SELECT * FROM review WHERE (resolved=0 OR ?) AND (? OR kind<>'classify') "
                                "ORDER BY id DESC LIMIT 500", (int(include_resolved), int(classify))).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/review/{rid}/resolve")
    def review_resolve(rid: int):
        with lock:
            conn.execute("UPDATE review SET resolved=1 WHERE id=?", (rid,))
        return {"ok": True}

    @app.get("/api/glossary")
    def glossary_get():
        with lock:
            return {"groups": engine.glossary_groups()}

    @app.put("/api/glossary")
    def glossary_put(payload: dict = Body(...)):
        groups = payload.get("groups")
        if not isinstance(groups, list) or not all(isinstance(g, list) for g in groups):
            raise HTTPException(400, "groups는 [[단어, ...], ...] 형식")
        with lock:
            engine.set_glossary([[str(t) for t in g] for g in groups])
            return {"groups": engine.glossary_groups()}

    from ..organize.api import register as register_organize
    register_organize(app, cfg, conn, lock, llm, ingestor)

    @app.post("/api/scan")
    def scan_now():
        if ingestor is None:
            raise HTTPException(409, "수집기가 꺼져 있음")
        if ingestor.status.get("state") == "blocked" or (ingestor.thread is not None and not ingestor.thread.is_alive()):
            raise HTTPException(409, "수집이 멈춰 있습니다: " + str(ingestor.status.get("last_error") or "다시 시작하세요"))
        ingestor.request_full_scan()
        return {"ok": True}

    return app


def app_ready(port: int) -> bool:
    """Is OUR app answering on this port (not some other program)?"""
    import httpx
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/", timeout=2, trust_env=False)  # never via a company proxy
        return r.status_code == 200 and 'name="docarchive-token"' in r.text
    except httpx.HTTPError:
        return False


def open_when_ready(cfg: Config, timeout: float = 120) -> bool:
    import time
    import webbrowser
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if app_ready(cfg.port):
            webbrowser.open(f"http://127.0.0.1:{cfg.port}/")
            return True
        time.sleep(1)
    _tell(f"문서 검색 화면이 열리지 않았습니다(포트 {cfg.port}). 다른 프로그램이 포트를 쓰거나 시작에 실패했을 수 "
          f"있습니다. 기록: {_log_path(cfg)}")
    return False


def _log_path(cfg: Config) -> str:
    return os.environ.get("DOCARCHIVE_LOG") or str(cfg.app_dir / "logs")


def _tell(msg: str) -> None:
    log.error(msg)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "문서 검색", 0x30)  # type: ignore[attr-defined]
        except Exception:
            pass


def run(cfg: Config, open_browser: bool = True) -> int:
    import uvicorn
    import webbrowser

    from ..ingest.service import Ingestor

    from .single import acquire_instance_lock
    lock = acquire_instance_lock(cfg.app_dir)
    if lock is None:  # already running: just show it (a second ingestor would race on the inbox)
        log.info("이미 실행 중 — 화면만 엽니다")
        if open_browser:
            open_when_ready(cfg, timeout=180)
        return 0
    placer = None
    try:
        from ..organize.placer import make_placer
        placer = make_placer(cfg)
    except ImportError:
        pass
    from .control import Control
    from .llmproc import start_llm_server, stop_llm_server
    llm_proc = start_llm_server(cfg)
    ingestor = Ingestor(cfg, placer)
    control = Control(cfg, ingestor, llm_proc)
    try:
        log.info("DB와 검색 색인을 준비하는 중(색인 형식이 바뀐 첫 실행은 몇 분 걸릴 수 있음)")
        app = create_app(cfg, ingestor, control=control)  # DB schema / WAL / index version settled first
    except Exception as e:
        stop_llm_server(llm_proc)
        _tell(f"문서 검색을 시작하지 못했습니다({type(e).__name__}: {e}). 기록: {_log_path(cfg)}")
        raise
    import socket
    with socket.socket() as probe:  # another program on our port: tell the user instead of dying silently
        if sys.platform != "win32":  # as uvicorn binds: the last run's closed connections (TIME_WAIT) do not count
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", cfg.port))
        except OSError:
            ingestor.stop()
            stop_llm_server(llm_proc)
            _tell(f"포트 {cfg.port}을(를) 다른 프로그램이 쓰고 있어 문서 검색을 시작하지 못했습니다. "
                  f"설정의 port 값을 바꿔 주세요. 기록: {_log_path(cfg)}")
            return 3
    ingestor.start()
    if open_browser:
        threading.Thread(target=open_when_ready, args=(cfg,), daemon=True).start()
    failed: BaseException | None = None
    try:
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.port, log_level="warning"))
        control.server = server  # '프로그램 끄기' on the screen ends this loop like Ctrl+C does
        server.run()
    except BaseException as e:  # uvicorn exits via SystemExit when it cannot serve
        failed = e
        raise
    finally:
        ingestor.stop()
        stop_llm_server(control.llm_proc)  # the one running now (the screen may have restarted it)
        if failed is not None and not isinstance(failed, KeyboardInterrupt):  # after cleanup: the box waits for a click
            _tell(f"문서 검색 서버가 멈췄습니다({type(failed).__name__}). 기록: {_log_path(cfg)}")
    return 0
