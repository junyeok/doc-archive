"""Command line: init-config | setup | setup-ai | set-model | scan | inbox | serve | check | search | rebuild | eval."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import config as config_mod


_locks: list = []


def _cfg(args):
    return config_mod.load(args.config)


def _exclusive(cfg):
    """Batch commands must not run next to the app (two collectors on one DB/inbox). None if the app is running.
    The lock is released when the process ends or by main() after the command."""
    from .server.single import acquire_instance_lock
    lock = acquire_instance_lock(cfg.app_dir)
    if lock is not None:
        _locks.append(lock)
    if lock is None:
        print("문서 검색 앱이 실행 중입니다. 작업 관리자에서 pythonw(문서 검색)를 끝낸 뒤 다시 실행하세요.",
              file=sys.stderr)
    return lock


def cmd_init_config(args):
    p = Path(args.config)
    if p.exists():
        print(f"이미 있음: {p}", file=sys.stderr)
        return 1
    p.write_text(config_mod.EXAMPLE, encoding="utf-8")
    print(f"설정 파일을 만들었습니다: {p}")
    return 0


def cmd_setup(args):
    """First run: questions instead of editing config.toml (install.ps1 calls this when there is no config)."""
    from .firstrun import run_setup
    p = Path(args.config)
    if p.exists():
        if not args.force:
            print(f"설정 파일이 이미 있습니다: {p} (다시 만들려면 --force, 지금 파일은 .bak으로 남김)", file=sys.stderr)
            return 1
        p.replace(p.with_name(p.name + ".bak"))
    return run_setup(p, home=Path.home(), desktop=Path(args.desktop) if args.desktop else None,
                     llm_dir=Path(args.llm_dir) if args.llm_dir else None)


def cmd_set_model(args):
    """Use another GGUF model (change-model.ps1 calls this, then restarts the app)."""
    from .firstrun import set_model
    return set_model(Path(args.config), Path(args.model), Path(args.llm_dir) if args.llm_dir else None)


def cmd_setup_ai(args):
    """install.ps1 on an existing config: turn the AI on when the config has none yet and the bundle brings one."""
    from .firstrun import setup_ai
    return setup_ai(Path(args.config), Path(args.llm_dir))


def cmd_scan(args):
    from .db import connect
    from .ingest.scanner import scan_root
    from .search.index import restore_if_db_lost
    cfg = _cfg(args)
    if _exclusive(cfg) is None:
        return 1
    conn = connect(cfg.db_path)
    from .search.index import RestoreError
    try:
        if restore_if_db_lost(cfg, conn):
            print("DB가 비어 있어 보관함 노트에서 먼저 복구했습니다")
    except RestoreError as e:
        print(e, file=sys.stderr)
        return 1
    from .organize.classes import reconcile_vault
    if reconcile_vault(cfg, conn, only_root=args.root or None):  # moved notes first: the scan would remake them
        print("Obsidian에서 옮긴 노트를 먼저 반영했습니다")
    for r in cfg.roots:
        if args.root and r.name != args.root:
            continue
        stats = scan_root(cfg, conn, r, force=args.force, progress=(lambda i, n, rel: print(f"\r{i}/{n} {rel[:60]:60}", end="", flush=True)))
        print()
        print(json.dumps({"root": r.name, **stats.__dict__}, ensure_ascii=False, indent=2))
    return 0


def cmd_inbox(args):
    from .db import connect
    from .ingest.inbox import process_inbox, recover_interrupted_moves
    from .search.index import restore_if_db_lost
    cfg = _cfg(args)
    if _exclusive(cfg) is None:
        return 1
    conn = connect(cfg.db_path)
    from .search.index import RestoreError
    try:
        restore_if_db_lost(cfg, conn)
    except RestoreError as e:
        print(e, file=sys.stderr)
        return 1
    recover_interrupted_moves(conn)
    placer = None
    try:
        from .organize.placer import make_placer  # S4
        placer = make_placer(cfg)
    except ImportError:
        pass
    for item in process_inbox(cfg, conn, placer):
        print(json.dumps(item.__dict__, ensure_ascii=False))
    return 0


def cmd_serve(args):
    from .server.app import run
    return run(_cfg(args), open_browser=not args.no_browser)


def cmd_check(args):
    """Is the setup usable? One line per item, no changes made."""
    import os
    import shutil
    try:
        cfg = _cfg(args)
    except Exception as e:
        print(f"[X] 설정 파일: {e}")
        return 1
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good is not False
        mark = "OK" if good else ("--" if good is None else "X ")
        print(f"[{mark}] {text}")

    def folder(path, what, *, write: bool):
        """Directory that exists (and takes a test file when we will write there), or can be created."""
        p = Path(path)
        if p.exists():
            if not p.is_dir():
                return line(False, f"{what}: {p} — 폴더가 아니라 파일입니다")
            if not write:
                try:
                    next(os.scandir(p), None)
                    return line(True, f"{what}: {p}")
                except OSError as e:
                    return line(False, f"{what}: {p} — 읽을 수 없음({e.strerror})")
            import tempfile
            try:
                fd, name = tempfile.mkstemp(prefix=".docarchive-check-", dir=p)  # unique, never someone's file
                os.close(fd)
                os.remove(name)
                return line(True, f"{what}: {p}")
            except OSError as e:
                return line(False, f"{what}: {p} — 쓸 수 없음({e.strerror})")
        parent = next((a for a in p.parents if a.exists()), None)
        if parent is None or not parent.is_dir() or not write:
            return line(False, f"{what}: {p} — 없음(드라이브나 경로를 확인)")
        created = []
        try:  # can we really create it? make the missing folders, then take them away again
            for a in reversed([q for q in [p, *p.parents] if not q.exists()]):
                a.mkdir()
                created.append(a)
            import tempfile
            fd, name = tempfile.mkstemp(prefix=".docarchive-check-", dir=p)  # files too, not only folders
            os.close(fd)
            os.remove(name)
            return line(None, f"{what}: {p} — 아직 없음(처음 실행 때 만듦)")
        except OSError as e:
            return line(False, f"{what}: {p} — 만들 수 없음({e.strerror})")
        finally:
            for a in reversed(created):
                try:
                    a.rmdir()
                except OSError:
                    pass

    for r in cfg.roots:
        folder(r.path, f"문서함 '{r.name}' ({r.mode})", write=r.mode == "target")
    if cfg.inbox:
        folder(cfg.inbox, "입력 폴더", write=True)
    else:
        line(None, "입력 폴더: 사용 안 함")
    folder(cfg.vault, f"Obsidian 보관함(이름 '{cfg.obsidian_vault_name}')", write=True)
    folder(cfg.app_dir, "앱 데이터", write=True)
    sof = cfg.soffice or shutil.which("soffice")
    line(bool(sof) or None, f"LibreOffice(.doc/.ppt 변환): {sof or '없음 — 구형 문서(.doc/.ppt)는 이름으로만 검색됨'}")
    if cfg.ocr != "none":
        try:
            import rapidocr_onnxruntime  # noqa: F401
            line(True, "OCR: rapidocr")
        except ImportError:
            line(False, "OCR: rapidocr 설치 안 됨")
    try:
        from .search import textproc
        textproc.morph_tokens("한국어 형태소 확인")
        line(True, "한국어 형태소 분석기(Kiwi)")
    except Exception as e:
        line(False, f"한국어 형태소 분석기(Kiwi): {e}")
    if cfg.llm.enabled:
        import httpx
        try:
            httpx.get(cfg.llm.base_url.rstrip("/") + "/models", timeout=3, trust_env=False).raise_for_status()
            line(True, f"LLM 서버: {cfg.llm.base_url}")
        except Exception as e:
            auto = bool(cfg.llm.server_exe and cfg.llm.model_path and os.path.isfile(cfg.llm.server_exe)
                        and os.path.isfile(cfg.llm.model_path))
            line(None, f"LLM 서버 응답 없음({type(e).__name__})" + (" — 앱 시작 때 함께 켭니다" if auto else
                 " — server_exe와 model_path가 둘 다 있는 파일이어야 앱이 함께 켭니다" if cfg.llm.server_exe else
                 " — 직접 켜야 합니다(AI 없이도 검색은 됨)"))
    else:
        line(None, "AI 꺼짐 — 단서 검색은 규칙으로 하고, 새 문서는 AI를 켤 때까지 분류 대기에서 기다림")
    if sys.platform == "win32":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem")
            line(winreg.QueryValueEx(k, "LongPathsEnabled")[0] == 1 or None, "Windows 긴 경로(LongPathsEnabled)")
        except OSError:
            line(None, "Windows 긴 경로 설정을 읽지 못함")
    return 0 if ok else 1


def cmd_search(args):
    from .db import connect
    from .search.engine import SearchEngine
    cfg = _cfg(args)
    eng = SearchEngine(cfg, connect(cfg.db_path))
    res = eng.search(args.query, limit=args.limit)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_rebuild(args):
    from .db import connect
    from .search.index import rebuild_from_vault, rebuild_index
    cfg = _cfg(args)
    if _exclusive(cfg) is None:
        return 1
    conn = connect(cfg.db_path)
    if args.from_vault:
        n = rebuild_from_vault(cfg, conn)
        print(f"보관함 노트에서 DB를 복구했습니다: 문서 {n}개 (건너뛴 노트는 관리 화면 기록에)")
        return 0
    n = rebuild_index(conn)
    print(f"색인을 다시 만들었습니다: 섹션 {n}개")
    return 0


def cmd_eval(args):
    from .db import connect
    from .evalset import format_text, load_cases, run, write_report
    from .llm.client import LLMClient
    from .search.engine import SearchEngine
    cfg = _cfg(args)
    eng = SearchEngine(cfg, connect(cfg.db_path))
    rep = run(eng, LLMClient(cfg.llm), load_cases(Path(args.file)), depth=args.depth)
    print(format_text(rep))
    if args.out:
        write_report(rep, Path(args.out))
        print(f"\n자세한 결과: {args.out}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="docarchive")
    ap.add_argument("-c", "--config", default="config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-config").set_defaults(fn=cmd_init_config)
    s = sub.add_parser("scan")
    s.add_argument("--root")
    s.add_argument("--force", action="store_true", help="바뀌지 않은 문서도 다시 변환하고 노트를 새로 씀")
    s.set_defaults(fn=cmd_scan)
    sub.add_parser("inbox").set_defaults(fn=cmd_inbox)
    s = sub.add_parser("serve")
    s.add_argument("--no-browser", action="store_true", help="화면을 열지 않고 시작(로그인 시 자동 실행용)")
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("check", help="설정·폴더·도구 점검").set_defaults(fn=cmd_check)
    s = sub.add_parser("setup", help="질문에 답해 설정 파일을 만듦(설치 때)")
    s.add_argument("--llm-dir", help="llama-server.exe와 모델이 있는 폴더: GPU를 보고 AI 설정을 채움")
    s.add_argument("--desktop", help="바탕화면 폴더(입력 폴더 기본 위치)")
    s.add_argument("--force", action="store_true", help="있는 설정을 .bak으로 남기고 새로 만듦")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("setup-ai", help="있는 설정에 AI가 없으면 GPU를 보고 AI를 켬(다시 설치할 때)")
    s.add_argument("--llm-dir", required=True, help="llama-server.exe와 모델이 있는 폴더")
    s.set_defaults(fn=cmd_setup_ai)
    s = sub.add_parser("set-model", help="AI 모델 바꾸기(GGUF 파일): GPU를 다시 보고 AI 설정을 고치고 자동 분류를 켬")
    s.add_argument("model", help="새 모델 .gguf 경로")
    s.add_argument("--llm-dir", help="llama-server.exe가 있는 폴더(기본: 모델과 같은 폴더)")
    s.set_defaults(fn=cmd_set_model)
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("rebuild", help="검색 색인 재생성 (--from-vault: DB를 노트에서 복구)")
    s.add_argument("--from-vault", action="store_true")
    s.set_defaults(fn=cmd_rebuild)
    s = sub.add_parser("eval", help="평가 질의(TSV)로 검색 품질 채점")
    s.add_argument("file")
    s.add_argument("--depth", type=int, default=10)
    s.add_argument("--out", help="결과 JSON 경로")
    s.set_defaults(fn=cmd_eval)
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # 'check > 결과.txt' on a cp949 console must not crash
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    start = len(_locks)
    try:
        return args.fn(args)
    finally:
        from .server.single import release_instance_lock
        while len(_locks) > start:
            release_instance_lock(_locks.pop())


if __name__ == "__main__":
    raise SystemExit(main())
