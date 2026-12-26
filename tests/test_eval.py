import json
import os

import pytest

from docarchive.cli import main
from docarchive.evalset import format_text, load_cases, run
from docarchive.ingest.scanner import scan_root
from docarchive.search.engine import SearchEngine

from test_clue import DOCS, TODAY, _ts


def test_eval_runner(env, tmp_path):
    cfg, conn = env
    root = cfg.roots[0]
    for rel, (text, d) in DOCS.items():
        p = root.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.utime(p, (_ts(d), _ts(d)))
    scan_root(cfg, conn, root)
    f = tmp_path / "q.tsv"
    f.write_text("# 주석\n출장비\tkeyword\t출장비 정산규정.txt\n작년 가을 A식품 납기\tclue\t영업/A식품/납품 일정 변경.txt\n"
                 "없는 말\tkeyword\t없는파일.txt|또없음\n", encoding="utf-8")
    cases = load_cases(f)
    assert [c.mode for c in cases] == ["keyword", "clue", "keyword"] and cases[2].expected == ["없는파일.txt", "또없음"]
    rep = run(SearchEngine(cfg, conn), None, cases, today=TODAY)
    s = rep.summary()
    assert s["keyword"]["n"] == 2 and s["keyword"]["hit@1"] == 0.5 and s["clue"]["hit@1"] == 1.0
    assert "없는 말" in format_text(rep)


def test_eval_file_errors(tmp_path):
    f = tmp_path / "bad.tsv"
    f.write_text("질의\tfuzzy\t정답\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(f)


def test_eval_quotes_depth_and_p95(tmp_path):
    from docarchive.evalset import CaseResult, Report
    f = tmp_path / "q.tsv"
    f.write_text('"구매 승인 기준"\tkeyword\t구매 지침.docx\n', encoding="utf-8")
    assert load_cases(f)[0].query == '"구매 승인 기준"'
    rep = Report([CaseResult(f"q{i}", "keyword", ["x"], 1, [], float(i)) for i in range(1, 21)])
    assert rep.summary()["keyword"]["p95_seconds"] == 19.0


def test_config_bom_and_backslash(tmp_path):
    from docarchive.config import load
    (tmp_path / "r").mkdir()
    good = 'vault = "v"\n[[roots]]\nname = "r"\npath = "r"\n'
    (tmp_path / "a.toml").write_bytes(b"\xef\xbb\xbf" + good.encode("utf-8"))
    assert load(tmp_path / "a.toml").roots[0].name == "r"
    (tmp_path / "b.toml").write_text('vault = "D:\\temp\\new"\n[[roots]]\nname = "r"\npath = "r"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load(tmp_path / "b.toml")


def test_check_reports_files_and_missing_drives(tmp_path, capsys):
    from docarchive.cli import main
    (tmp_path / "r").mkdir()
    (tmp_path / "file.txt").write_text("x")
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'vault = "{tmp_path.as_posix()}/file.txt"\napp_dir = "/nonexistent-drive/data"\n[[roots]]\nname = "r"\npath = "r"\n',
                   encoding="utf-8")
    assert main(["-c", str(cfg), "check"]) == 1
    out = capsys.readouterr().out
    assert "파일입니다" in out and "없음" in out


def test_batch_commands_refuse_while_app_runs(tmp_path, capsys):
    from docarchive.cli import main
    from docarchive.server.single import acquire_instance_lock, release_instance_lock
    (tmp_path / "r").mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text('vault = "v"\napp_dir = "data"\n[[roots]]\nname = "r"\npath = "r"\n', encoding="utf-8")
    held = acquire_instance_lock(tmp_path / "data")
    try:
        assert main(["-c", str(cfg), "scan"]) == 1 and main(["-c", str(cfg), "rebuild"]) == 1
    finally:
        release_instance_lock(held)


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="POSIX permissions")
def test_check_unique_probe_and_uncreatable_path(tmp_path, capsys):
    import os
    from docarchive.cli import main
    (tmp_path / "r").mkdir()
    mine = tmp_path / "r" / ".docarchive-check.tmp"
    mine.write_text("사용자 파일")
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0o500)
    cfg = tmp_path / "c.toml"
    cfg.write_text('vault = "v"\napp_dir = "locked/new/data"\n[[roots]]\nname = "r"\npath = "r"\nmode = "target"\n',
                   encoding="utf-8")
    try:
        assert main(["-c", str(cfg), "check"]) == 1
    finally:
        os.chmod(locked, 0o700)
    assert mine.read_text() == "사용자 파일" and "만들 수 없음" in capsys.readouterr().out
    assert not (locked / "new").exists()
