"""First-run setup (docarchive setup): questions -> config.toml, AI settings from the GPU llama.cpp sees."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from docarchive import config as config_mod
from docarchive.cli import main
from docarchive.firstrun import _norm, choose_ai, parse_devices, run_setup

CUDA_2G = "ggml_cuda_init: found 1 CUDA devices\nAvailable devices:\n  CUDA0: NVIDIA GeForce GTX 1050 (2048 MiB, 1724 MiB free)\n"
CUDA_6G = "Available devices:\n  CUDA0: NVIDIA GeForce GTX 1060 6GB (6144 MiB, 5900 MiB free)\n"
NONE = "Available devices:\n  (none)\n"
VK_NV = "Available devices:\n  Vulkan0: NVIDIA GeForce GTX 1050 (2048 MiB, 1800 MiB free)\n"
VK_INTEL = "Available devices:\n  Vulkan0: Intel(R) UHD Graphics 630 (8100 MiB, 8000 MiB free)\n"


def _llm(tmp_path, vulkan=True) -> Path:
    d = tmp_path / "llm"
    (d / "vulkan").mkdir(parents=True)
    (d / "llama-server.exe").write_bytes(b"MZ")
    (d / "Qwen3.5-4B-Q4_K_M.gguf").write_bytes(b"GGUF")
    if vulkan:
        (d / "vulkan" / "llama-server.exe").write_bytes(b"MZ")
    return d


def _runner(outputs: dict):
    """outputs: 'cuda' / 'vulkan' -> stdout text, or an exception to raise."""
    calls = []

    def run(cmd, **kw):
        assert cmd[1] == "--list-devices"
        key = "vulkan" if Path(cmd[0]).parent.name == "vulkan" else "cuda"
        calls.append(key)
        v = outputs.get(key, NONE)
        if isinstance(v, BaseException):
            raise v
        return subprocess.CompletedProcess(cmd, 0, stdout=v, stderr="")
    run.calls = calls
    return run


def test_parse_devices_reads_llama_cpp_lines():
    d = parse_devices(CUDA_2G + "  Vulkan0: Intel(R) UHD Graphics (8100 MiB, 8000 MiB free)\n")
    assert [(x.backend, x.desc, x.total_mib) for x in d] == [
        ("CUDA", "NVIDIA GeForce GTX 1050", 2048), ("Vulkan", "Intel(R) UHD Graphics", 8100)]
    assert parse_devices(NONE) == []


def test_small_gpu_gets_fit_args_and_long_timeout(tmp_path):
    llm = _llm(tmp_path)
    run = _runner({"cuda": CUDA_2G})
    ai, msg = choose_ai(llm, run)
    assert ai.backend == "CUDA" and ai.server_exe == llm / "llama-server.exe"
    assert ai.vram_mib == 2048 and ai.timeout == 90
    assert ai.server_args == ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"] and "-ngl" not in ai.server_args
    assert "일부를 CPU" in msg
    assert run.calls == ["cuda"]  # CUDA worked: the Vulkan build is not tried


def test_6gb_gpu_runs_whole_model(tmp_path):
    ai, msg = choose_ai(_llm(tmp_path), _runner({"cuda": CUDA_6G}))
    assert ai.timeout == 60 and "전체를 GPU" in msg


def test_no_cuda_falls_back_to_vulkan_then_cpu(tmp_path):
    llm = _llm(tmp_path)
    ai, _ = choose_ai(llm, _runner({"cuda": NONE, "vulkan": VK_NV}))
    assert ai.backend == "Vulkan" and ai.server_exe == llm / "vulkan" / "llama-server.exe"
    ai, msg = choose_ai(llm, _runner({"cuda": NONE, "vulkan": VK_INTEL}))  # Intel graphics: CPU is better
    assert ai.backend == "CPU" and ai.server_exe == llm / "llama-server.exe" and ai.timeout == 90
    assert "CPU" in msg


def test_server_that_does_not_run_turns_ai_off(tmp_path):
    llm = _llm(tmp_path)
    ai, msg = choose_ai(llm, _runner({"cuda": OSError("missing dll"), "vulkan": OSError("missing dll")}))
    assert ai is None and "Visual C++" in msg
    # runs but prints nothing we know (crashed): same
    ai, _ = choose_ai(llm, _runner({"cuda": "", "vulkan": ""}))
    assert ai is None


def test_no_model_no_ai(tmp_path):
    llm = _llm(tmp_path)
    (llm / "Qwen3.5-4B-Q4_K_M.gguf").unlink()
    ai, msg = choose_ai(llm, _runner({"cuda": CUDA_6G}))
    assert ai is None and "AI 파일이 없어" in msg


def _answers(*vals):
    it = iter(vals)

    def read(prompt):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    return read


def test_setup_with_defaults_writes_a_config_that_loads(tmp_path):
    home, desk = tmp_path / "home", tmp_path / "desk"
    home.mkdir()
    cfg = tmp_path / "inst" / "config.toml"
    cfg.parent.mkdir()
    out = []
    rc = run_setup(cfg, home=home, desktop=desk, llm_dir=_llm(tmp_path), read=_answers(), out=out.append,
                   run=_runner({"cuda": CUDA_2G}), soffice=None)
    assert rc == 0
    c = config_mod.load(cfg)
    assert c.vault == (home / "문서노트").resolve() and c.inbox == (desk / "입력").resolve()
    assert [(r.name, r.mode) for r in c.roots] == [("문서함", "target")] and c.inbox_target_root == "문서함"
    assert c.app_dir == (cfg.parent / "data").resolve()
    assert c.llm.enabled and c.llm.timeout == 90 and c.llm.server_args == ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"]
    assert Path(c.llm.server_exe).name == "llama-server.exe" and c.organize.enabled
    assert not (cfg.parent / "config.toml.new").exists()


def test_setup_answers_windows_paths_links_and_reasks_bad_layout(tmp_path):
    home = tmp_path / "home"
    old = tmp_path / "기존 문서"
    old.mkdir(parents=True)
    home.mkdir()
    target = tmp_path / "새문서함"
    cfg = tmp_path / "config.toml"
    out = []
    read = _answers(
        str(target),                       # 1) target
        str(tmp_path / "없는폴더"),          # 2) link that does not exist -> asked again
        f'"{old}"',                        #    quoted, as Explorer's "copy as path" gives
        "",                                #    done
        "",                                # 3) vault default
        str(target / "입력"),               # 4) inbox INSIDE... fine (inbox inside a root is allowed)
    )
    rc = run_setup(cfg, home=home, desktop=tmp_path / "desk", read=read, out=out.append, soffice=None)
    assert rc == 0
    c = config_mod.load(cfg)
    assert [(r.name, r.mode) for r in c.roots] == [("새문서함", "target"), ("기존 문서", "link")]
    assert any("폴더가 없습니다" in o for o in out)
    assert not c.llm.enabled and c.organize.enabled  # no llm dir given: new documents wait in 분류대기

    # inbox = the target root itself: refused, everything asked again with the last answers as defaults
    cfg2 = tmp_path / "config2.toml"
    out = []
    read = _answers(str(target), "", "", str(target),   # bad: inbox == target
                    "", "", "", str(tmp_path / "입력"))   # second round: keep target, fix inbox
    assert run_setup(cfg2, home=home, desktop=tmp_path / "desk", read=read, out=out.append, soffice=None) == 0
    assert any("[X]" in o and "입력 폴더" in o for o in out)
    c = config_mod.load(cfg2)
    assert c.inbox == (tmp_path / "입력").resolve() and c.roots[0].path == target.resolve()


def test_setup_refuses_overlapping_roots_and_vault(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "docs" / "sub").mkdir(parents=True)
    out = []
    read = _answers(str(tmp_path / "docs" / "sub"), str(tmp_path / "docs"), "", "", "",   # target inside link
                    str(tmp_path / "t"), "", str(tmp_path / "t"), "")                    # vault == target
    rc = run_setup(tmp_path / "c.toml", home=home, read=read, out=out.append, soffice=None)
    # third round: input has run out and the defaults (last answers) still clash -> stop instead of looping
    assert rc == 1 and not (tmp_path / "c.toml").exists()
    errors = [o for o in out if o.lstrip().startswith("[X]")]
    assert any("겹칩니다" in e for e in errors) and any("같은 폴더" in e for e in errors)


def test_norm_paths():
    assert _norm(' "D:\\문서함\\" ') == "D:/문서함"
    assert _norm("D:\\") == "D:/"  # the whole drive, not D:'s current folder


def test_cli_setup_keeps_existing_config(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text("vault='x'\n", encoding="utf-8")
    assert main(["-c", str(cfg), "setup"]) == 1
    assert cfg.read_text(encoding="utf-8") == "vault='x'\n"
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(EOFError()))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert main(["-c", str(cfg), "setup", "--force", "--desktop", str(tmp_path / "desk")]) == 0
    assert (tmp_path / "config.toml.bak").read_text(encoding="utf-8") == "vault='x'\n"
    config_mod.load(cfg)


def test_never_used_target_root_is_created_but_not_a_lost_one(tmp_path):
    from docarchive.config import Config, Root
    from docarchive.db import connect
    from docarchive.ingest.scanner import ensure_target_root, scan_root
    vault = tmp_path / "vault"
    target = Root("문서함", tmp_path / "새문서함", "target")
    link = Root("기존", tmp_path / "없는기존", "link")
    cfg = Config(app_dir=tmp_path / "app", vault=vault, roots=[target, link])
    cfg.app_dir.mkdir()
    conn = connect(cfg.db_path)
    st = scan_root(cfg, conn, target)
    assert target.path.is_dir() and not st.errors          # check said "처음 실행 때 만듦": now it does
    assert scan_root(cfg, conn, link).errors                # someone else's folder is never created
    assert not link.path.exists()
    # a target root that had notes (DB lost) and is now missing: an unplugged drive or a rename, not created
    target.path.rmdir()
    (vault / "문서함").mkdir(parents=True)
    assert ensure_target_root(cfg, conn, target) is False and not target.path.exists()


# ---------------------------------------------------------------- 분류대기 -> 다시 판단

def test_old_inbox_parking_is_taken_in_and_rejudge_moves_items(env):
    from fastapi.testclient import TestClient
    from docarchive.db import add_review
    from docarchive.ingest.inbox import process_inbox
    from docarchive.organize import pending as pending_mod
    from docarchive.organize.placer import make_placer
    from docarchive.server.app import create_app
    from test_clue import FakeLLM
    cfg, conn = env
    cfg.organize.enabled = True
    root = cfg.roots[0].path
    # what an earlier version left: files parked in 입력/분류대기 and 입력/확인필요 with reason notes and open entries
    old = cfg.inbox / "분류대기"
    old.mkdir()
    (old / "견학 준비.txt").write_text("견학 준비 내용", encoding="utf-8")
    (old / "견학 준비.txt.사유.txt").write_text("분류 대기", encoding="utf-8")
    add_review(conn, "classify", path=str(old / "견학 준비.txt"), reason="옛 버전")
    (cfg.inbox / "확인필요").mkdir()
    (cfg.inbox / "확인필요" / "깨진.docx").write_bytes(b"junk")
    # a dropped folder with a document and a picture
    (cfg.inbox / "강릉 여행").mkdir()
    (cfg.inbox / "강릉 여행" / "일정.txt").write_text("강릉 여행 일정", encoding="utf-8")
    (cfg.inbox / "강릉 여행" / "사진.jpg").write_bytes(b"jpg")

    process_inbox(cfg, conn, make_placer(cfg))  # AI off, no rules, nothing similar: everything waits, archived
    assert list(cfg.inbox.iterdir()) == []                          # inbox empty, old sub-folders too
    assert (root / "분류대기" / "견학 준비.txt").exists() and (root / "분류대기" / "깨진.docx").exists()
    assert (root / "분류대기" / "강릉 여행" / "사진.jpg").exists()
    items = {i["name"]: i for i in pending_mod.list_pending(cfg, conn)}
    assert set(items) == {"견학 준비.txt", "깨진.docx", "강릉 여행/"}  # the old entry was closed, not listed twice
    assert items["강릉 여행/"]["folder"] and items["강릉 여행/"]["files"] == 2
    # all of it is searchable already
    names = {r[0] for r in conn.execute("SELECT rel_path FROM documents")}
    assert {"분류대기/견학 준비.txt", "분류대기/강릉 여행/사진.jpg", "분류대기/깨진.docx"} <= names

    # '다시 판단' without an AI: nothing is guessed into a folder, everything keeps waiting (and stays searchable)
    c = TestClient(create_app(cfg, token="T", llm=FakeLLM(fail=True)))
    c.headers.update({"X-Token": "T"})
    r = c.post("/api/organize/pending/rejudge", json={})
    assert r.status_code == 200 and r.json()["moved"] == 0 and r.json()["still"] == 3, r.json()
    assert c.post("/api/organize/pending/rejudge", json={"id": 99999}).status_code == 404
    # the user picks folders: a dropped folder moves whole, the notes follow
    items = {i["name"]: i for i in pending_mod.list_pending(cfg, conn)}
    assert c.post(f"/api/organize/pending/{items['견학 준비.txt']['id']}", json={"folder": "행사/견학"}).status_code == 200
    assert c.post(f"/api/organize/pending/{items['강릉 여행/']['id']}", json={"folder": "여행"}).status_code == 200
    assert (root / "행사" / "견학" / "견학 준비.txt").exists()
    assert (root / "여행" / "강릉 여행" / "일정.txt").exists() and not (root / "분류대기" / "강릉 여행").exists()
    row = conn.execute("SELECT note_path FROM documents WHERE rel_path='행사/견학/견학 준비.txt'").fetchone()
    assert row and (cfg.vault / row[0]).exists()                    # the note followed
    assert [i["name"] for i in pending_mod.list_pending(cfg, conn)] == ["깨진.docx"]

    # the user picks a folder for the last one
    rid = pending_mod.list_pending(cfg, conn)[0]["id"]
    assert c.post(f"/api/organize/pending/{rid}", json={"folder": "기타/확인할 것"}).status_code == 200
    assert (root / "기타" / "확인할 것" / "깨진.docx").exists() and pending_mod.list_pending(cfg, conn) == []


def test_placer_says_when_the_ai_did_not_answer(env):
    from docarchive.ingest.inbox import process_inbox
    from docarchive.organize import pending as pending_mod
    from docarchive.organize.placer import make_placer
    cfg, conn = env
    cfg.organize.enabled = True
    cfg.llm.enabled = True
    cfg.llm.base_url = "http://127.0.0.1:9/v1"  # nothing listens: the AI does not answer
    cfg.llm.timeout = 1
    (cfg.inbox / "메모.txt").write_text("아무 내용", encoding="utf-8")
    process_inbox(cfg, conn, make_placer(cfg))
    assert pending_mod.list_pending(cfg, conn)[0]["reason"] == "AI 응답이 없고 비슷한 문서도 아직 없음"


def test_setup_without_ai_still_organizes_and_writes_no_internal_options(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfgp = tmp_path / "config.toml"
    run_setup(cfgp, home=home, desktop=home / "Desktop", read=lambda _: (_ for _ in ()).throw(EOFError()),
              out=lambda *_: None)
    text = cfgp.read_text(encoding="utf-8")
    assert "ocr" not in text and "auto_threshold" not in text and "inbox_default_folder" not in text
    c = config_mod.load(cfgp)
    assert c.organize.enabled and not c.llm.enabled and c.vault.name == "문서노트"
