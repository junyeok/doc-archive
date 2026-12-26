"""Fixes from the first run on the test PC (GTX 1050, 4B model): a guidance line naming a folder pulled every
document into that one folder; files without text were filed by their names; no folder appeared until the whole inbox
was done; one document could not get a folder of its own (organize.min_group)."""
from pathlib import Path

import pytest

from docarchive.config import load
from docarchive.ingest.inbox import process_inbox
from docarchive.ingest.scanner import scan_root
from docarchive.llm.client import LLMError
from docarchive.organize.grouping import group_subjects, group_system, waiting_subjects
from docarchive.organize.meta import save_meta
from docarchive.organize.placer import NAME_ONLY_WAIT, place

from test_classes import Brain, _doc, _w, two_roots  # noqa: F401  (two_roots is a fixture)

GUIDE = "지도, 가팀 관련 문서는 A회사 폴더로 분류한다."


def _placer(brain):
    return lambda c, k, s, r: place(c, k, brain, s, r)  # noqa: E731


def test_a_folder_named_by_guidance_does_not_take_every_document(two_roots):
    cfg, conn = two_roots
    conn.execute("INSERT INTO guidance(ts, text, active) VALUES ('t', ?, 1)", (GUIDE,))
    brain = Brain({"가팀_분기실적.txt": ("분기실적", "A회사", 0.9), "작품집.txt": ("공모", "A회사", 0.9)},
                  refuse={"작품집.txt"})
    _w(cfg.inbox / "가팀_분기실적.txt", "가팀 1분기 실적")
    _w(cfg.inbox / "작품집.txt", "신입 공모 작품집")
    items = {Path(i.path).name: i for i in process_inbox(cfg, conn, _placer(brain))}
    assert items["가팀_분기실적.txt"].action == "moved"
    assert (cfg.root("문서함").path / "A회사" / "가팀_분기실적.txt").exists()
    assert items["작품집.txt"].action == "pending"  # the check said it does not fit: it waits
    w = _doc(conn, "문서함", "분류대기/작품집.txt")
    assert w["class_dir"] is None
    reason = conn.execute("SELECT reason FROM review WHERE path LIKE '%작품집.txt'").fetchone()[0]
    assert "A회사' 폴더와 맞지 않아" in reason
    assert set(brain.confirms) == {"가팀_분기실적.txt", "작품집.txt"}  # every filing was checked


def test_an_existing_folder_is_checked_too_and_no_answer_means_wait(two_roots):
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    _w(new / "행사 준비" / "이력서.txt", "이력서")
    scan_root(cfg, conn, cfg.root("문서함"))

    class Silent(Brain):
        def chat_json(self, system, user, schema, **kw):
            if "fits" in schema["properties"]:
                raise LLMError("시간 초과")
            return super().chat_json(system, user, schema, **kw)

    brain = Silent({"요금 고지서.txt": ("요금", "행사 준비", 0.95)})
    _w(cfg.inbox / "요금 고지서.txt", "이번 달 요금")
    item = process_inbox(cfg, conn, _placer(brain))[0]
    assert item.action == "pending" and not (new / "행사 준비" / "요금 고지서.txt").exists()
    row = _doc(conn, "문서함", "분류대기/요금 고지서.txt")
    assert conn.execute("SELECT source FROM meta WHERE doc_id=?", (row["doc_id"],)).fetchone()[0] == "fallback"


def test_files_without_text_are_not_filed_by_name(two_roots):
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    _w(new / "A회사" / "가팀_계획.txt", "가팀 계획")
    scan_root(cfg, conn, cfg.root("문서함"))
    brain = Brain({"요금할인내역.xlsx": ("요금", "A회사", 0.95), "빈 메모.txt": ("메모", "A회사", 0.95)})
    (cfg.inbox / "요금할인내역.xlsx").write_bytes(b"PK\x03\x04 not really a workbook")
    _w(cfg.inbox / "빈 메모.txt", "")
    items = {Path(i.path).name: i for i in process_inbox(cfg, conn, _placer(brain))}
    assert items["요금할인내역.xlsx"].action == "pending" and items["빈 메모.txt"].action == "pending"
    assert brain.calls == [] and brain.confirms == []  # the AI was not asked about them at all
    details = [r[0] for r in conn.execute("SELECT reason FROM review WHERE kind='classify'")]
    assert details and all(NAME_ONLY_WAIT in d for d in details)


def test_a_dropped_folder_of_files_without_text_is_still_judged(two_roots):
    cfg, conn = two_roots
    brain = Brain({"사진 모음": ("여행", "", 0.0)})
    (cfg.inbox / "사진 모음").mkdir()
    (cfg.inbox / "사진 모음" / "a.jpg").write_bytes(b"\xff\xd8\xff")
    process_inbox(cfg, conn, _placer(brain))
    assert "place" in brain.calls  # a folder's name and its files' names say what it is


def test_subjects_guessed_from_file_names_are_not_gathered(two_roots):
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    (new / "분류대기").mkdir()
    (new / "분류대기" / "견적.xlsx").write_bytes(b"x")
    _w(new / "분류대기" / "견적 메일.txt", "견적 보내 드립니다")
    scan_root(cfg, conn, cfg.root("문서함"))
    for rel in ("분류대기/견적.xlsx", "분류대기/견적 메일.txt"):
        save_meta(conn, _doc(conn, "문서함", rel)["doc_id"], {"topic": "견적", "source": "llm"})
    by = waiting_subjects(conn, "문서함")
    assert by["견적"] == [_doc(conn, "문서함", "분류대기/견적 메일.txt")["doc_id"]]


def test_min_group_one_makes_a_folder_for_a_single_document(two_roots):
    cfg, conn = two_roots
    old = cfg.root("기존").path
    _w(old / "강릉 일정.txt", "강릉 여행 일정")
    scan_root(cfg, conn, cfg.root("기존"))
    save_meta(conn, _doc(conn, "기존", "강릉 일정.txt")["doc_id"], {"topic": "여행", "source": "llm"})
    brain = Brain(groups=[{"folder": "여행", "ids": [1]}])
    assert group_subjects(cfg, conn, brain)["filed"] == 0  # the default: four documents first
    assert group_subjects(cfg, conn, brain, min_group=1)["filed"] == 1
    assert _doc(conn, "기존", "강릉 일정.txt")["class_dir"] == "여행"
    assert "하나뿐인 주제도" in group_system(1) and "4개 이상" in group_system(4)


def test_the_inbox_takes_a_few_items_per_round(two_roots):
    cfg, conn = two_roots
    brain = Brain()
    for n in ("a.txt", "b.txt", "c.txt"):
        _w(cfg.inbox / n, n + " 내용")
    assert len(process_inbox(cfg, conn, _placer(brain), limit=2)) == 2
    assert len(list(cfg.inbox.iterdir())) == 1  # the third one waits for the next round
    assert len(process_inbox(cfg, conn, _placer(brain), limit=2)) == 1


@pytest.mark.parametrize("value, ok", [(1, True), (4, True), (0, False), (True, False), ("2", False)])
def test_min_group_setting(tmp_path, value, ok):
    v = f'"{value}"' if isinstance(value, str) else str(value).lower()
    p = tmp_path / "config.toml"
    p.write_text(f'vault = "v"\n[[roots]]\nname = "a"\npath = "a"\n[organize]\nmin_group = {v}\n', encoding="utf-8")
    if ok:
        assert load(p).organize.min_group == value
    else:
        with pytest.raises(ValueError):
            load(p)


def test_the_default_needs_two_documents_of_a_subject():
    from docarchive.config import OrganizeConfig
    from docarchive.firstrun import render
    assert OrganizeConfig().min_group == 2
    assert "min_group = 2" in render("C:/a", [], "C:/v", "C:/i", None, None)


def test_project_notes_the_document_notes_link_to_are_written_in_the_background(two_roots):
    """Notes link to [[_프로젝트/…]]; those notes were written only by a button the simplified screen no longer has,
    so every link in Obsidian (and its graph) led nowhere."""
    from docarchive.ingest.service import Ingestor
    from docarchive.organize.projects import set_doc_project
    cfg, conn = two_roots
    old = cfg.root("기존").path
    _w(old / "보행 보조 계획.txt", "보행 보조 로봇 계획")
    scan_root(cfg, conn, cfg.root("기존"))
    set_doc_project(cfg, conn, _doc(conn, "기존", "보행 보조 계획.txt")["doc_id"], "보행 보조 과제")
    note = cfg.vault / "_프로젝트" / "보행 보조 과제.md"
    assert not note.exists()
    ing = Ingestor(cfg)
    ing._project_notes(conn)
    assert note.exists() and "보행 보조 계획" in note.read_text(encoding="utf-8")
    before = note.stat().st_mtime_ns
    from docarchive.organize.projects import write_project_notes
    assert write_project_notes(cfg, conn) == (0, 0) and note.stat().st_mtime_ns == before  # unchanged: not rewritten


def test_old_ai_server_arguments_get_todays_context(tmp_path):
    """-c 4096 -np 2 gave each request 2048 tokens: filing prompts with many folders failed on the test PC (400)."""
    from docarchive.firstrun import FIT_ARGS, SERVER_ARGS
    p = tmp_path / "config.toml"
    base = 'vault = "v"\n[[roots]]\nname = "a"\npath = "a"\n[llm]\nserver_args = '
    p.write_text(base + '["-c", "4096", "-np", "2", "-fitt", "512"]\n', encoding="utf-8")
    assert load(p).llm.server_args == ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"] == SERVER_ARGS
    p.write_text(base + '["-c", "4096", "-fitt", "512"]\n', encoding="utf-8")  # one slot of 4096: left as it is
    assert load(p).llm.server_args == ["-c", "4096", "-fitt", "512"]
    assert "-kvu" not in FIT_ARGS  # llama-fit-params refuses it (the same total memory is checked without it)
