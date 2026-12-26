"""Phase 3 fixes: originals and notes stay safe in odd but real situations."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from docarchive.config import Config, LLMConfig, OrganizeConfig, Policy, Root, validate
from docarchive.db import connect
from docarchive.ingest.inbox import process_inbox
from docarchive.ingest.scanner import scan_root
from docarchive.organize import classes as classes_mod
from docarchive.organize.grouping import group_subjects
from docarchive.organize.meta import save_meta
from docarchive.organize.placer import place, score

from test_classes import Brain


@pytest.fixture
def env2(tmp_path):
    old, new = tmp_path / "기존", tmp_path / "문서함"
    for d in (old, new, tmp_path / "입력"):
        d.mkdir()
    cfg = Config(app_dir=tmp_path / "data", vault=tmp_path / "vault",
                 roots=[Root("문서함", new, "target"), Root("기존", old, "link")], inbox=tmp_path / "입력",
                 inbox_target_root="문서함", stable_seconds=0, convert_isolated=False,
                 llm=LLMConfig(enabled=True), policy=Policy(), organize=OrganizeConfig(enabled=True))
    cfg.app_dir.mkdir()
    return cfg, connect(cfg.db_path)


def _w(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _doc(conn, root, rel):
    return conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?", (root, rel)).fetchone()


def test_underscore_in_a_folder_name_takes_no_other_folder(env2):
    """C9: '분류대기/A_1/%' as LIKE also matched 'AB1': another dropped folder's originals moved along."""
    cfg, conn = env2
    new = cfg.root("문서함").path
    for rel in ("A_1/a.txt", "A_1/b.txt", "A_1/c.txt", "A_1/d.txt", "AB1/other.txt"):
        _w(new / "분류대기" / rel, rel)
    scan_root(cfg, conn, cfg.root("문서함"))
    for rel in ("A_1/a.txt", "A_1/b.txt", "A_1/c.txt", "A_1/d.txt"):
        save_meta(conn, _doc(conn, "문서함", f"분류대기/{rel}")["doc_id"], {"topic": "실험", "source": "llm"})
    assert group_subjects(cfg, conn, Brain(groups=[{"folder": "실험", "ids": [1]}]))["filed"] == 4
    assert (new / "분류대기" / "AB1" / "other.txt").exists() and (new / "실험" / "A_1" / "a.txt").exists()


def test_a_note_deleted_in_obsidian_is_not_a_filing(env2):
    """C13: Obsidian puts a deleted note in .trash; that is not the user filing it (the original must not move)."""
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "연구" / "보고서.txt", "보고")
    scan_root(cfg, conn, cfg.root("문서함"))
    row = _doc(conn, "문서함", "연구/보고서.txt")
    trash = cfg.vault / ".trash" / Path(row["note_path"]).name
    trash.parent.mkdir(parents=True)
    os.replace(cfg.vault / row["note_path"], trash)
    assert classes_mod.note_moved(cfg, conn, trash) is None
    assert _doc(conn, "문서함", "연구/보고서.txt")["class_dir"] == "연구" and (new / "연구" / "보고서.txt").exists()


def test_a_deep_folder_made_in_obsidian_is_kept(env2):
    """C14: the AI's folders stop at 3 levels; a folder the user made keeps all of its levels."""
    cfg, conn = env2
    _w(cfg.root("기존").path / "a.txt", "a")
    scan_root(cfg, conn, cfg.root("기존"))
    row = _doc(conn, "기존", "a.txt")
    deep = cfg.vault / "연구" / "실험" / "2026" / "논문"
    deep.mkdir(parents=True)
    os.replace(cfg.vault / row["note_path"], deep / Path(row["note_path"]).name)
    classes_mod.note_moved(cfg, conn, deep / Path(row["note_path"]).name)
    assert _doc(conn, "기존", "a.txt")["class_dir"] == "연구/실험/2026/논문"


def test_a_file_of_a_dropped_folder_is_not_taken_out_alone(env2, monkeypatch):
    """C7: reading one file of a waiting dropped folder must not move that file out on its own."""
    from docarchive.ingest.service import Ingestor
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "연구" / "논문.txt", "논문")
    _w(new / "분류대기" / "묶음" / "a.txt", "a")
    _w(new / "분류대기" / "묶음" / "b.txt", "b")
    scan_root(cfg, conn, cfg.root("문서함"))
    save_meta(conn, _doc(conn, "문서함", "연구/논문.txt")["doc_id"], {"topic": "연구", "source": "llm"})
    brain = Brain({"a.txt": ("연구", "연구", 0.95), "b.txt": ("연구", "연구", 0.95)})
    ing = Ingestor(cfg, lambda c, k, s, r: place(c, k, brain, s, r), use_watcher=False, scan_on_start=False)
    monkeypatch.setattr("docarchive.ingest.service.ai_alive", lambda cfg: True)
    assert ing._classify_round(conn)
    assert (new / "분류대기" / "묶음" / "a.txt").exists()  # its folder moves as one, later


def test_listing_분류대기_closes_nothing(env2):
    """C18: a dropped folder is listed before its files arrive; opening the screen must not close its entry."""
    from docarchive.db import add_review
    from docarchive.organize.pending import list_pending
    cfg, conn = env2
    add_review(conn, "classify", path=str(cfg.root("문서함").path / "분류대기" / "아직"), reason="x",
               payload={"folder": True})
    assert list_pending(cfg, conn) == []
    assert conn.execute("SELECT COUNT(*) FROM review WHERE resolved=0").fetchone()[0] == 1


def test_links_in_the_inbox_are_left_alone(env2):
    """C3: a link (junction on Windows) in the inbox pointing into an archive must not pull its originals out."""
    cfg, conn = env2
    old = cfg.root("기존").path
    _w(old / "원본" / "중요.txt", "원본")
    os.symlink(old / "원본", cfg.inbox / "바로가기")
    os.symlink(old / "원본" / "중요.txt", cfg.inbox / "파일 바로가기.txt")
    assert process_inbox(cfg, conn, lambda *a: None) == []
    assert (old / "원본" / "중요.txt").exists() and (cfg.inbox / "바로가기").is_symlink()


def test_reason_notes_of_old_versions_go_a_users_file_stays(env2):
    """C2: only the '<name.ext>.사유.txt' notes an earlier version wrote are dropped; '퇴사.사유.txt' is a document."""
    cfg, conn = env2
    _w(cfg.inbox / "확인필요" / "보고서.docx.사유.txt", "변환 실패")
    _w(cfg.inbox / "퇴사.사유.txt", "개인 사정")
    brain = Brain({"퇴사.사유.txt": ("인사", "", 0.0)})
    items = process_inbox(cfg, conn, lambda c, k, s, r: place(c, k, brain, s, r))
    assert [Path(i.path).name for i in items] == ["퇴사.사유.txt"]
    assert not (cfg.inbox / "확인필요" / "보고서.docx.사유.txt").exists()
    assert _doc(conn, "문서함", "분류대기/퇴사.사유.txt") is not None


def test_inbox_inside_a_waiting_folder_is_refused(env2):
    """C4: an inbox at 문서함/분류대기 would take what waits there in again, round after round."""
    cfg, _ = env2
    cfg.inbox = cfg.root("문서함").path / "분류대기"
    with pytest.raises(ValueError):
        validate(cfg)


def test_a_missing_documents_name_is_not_taken_over(env2):
    """C5: a document whose file is gone still owns its path; a new file gets another name, its own identity."""
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "분류대기" / "메모.txt", "옛 메모")
    scan_root(cfg, conn, cfg.root("문서함"))
    old_id = _doc(conn, "문서함", "분류대기/메모.txt")["doc_id"]
    (new / "분류대기" / "메모.txt").unlink()
    scan_root(cfg, conn, cfg.root("문서함"))  # now missing
    _w(cfg.inbox / "메모.txt", "새 메모, 다른 내용")
    process_inbox(cfg, conn, lambda c, k, s, r: place(c, k, Brain(), s, r))
    fresh = _doc(conn, "문서함", "분류대기/메모 (2).txt")
    assert fresh is not None and fresh["doc_id"] != old_id


def test_a_note_written_by_hand_is_not_overwritten(env2):
    """C10: a note the user made at the path a filed document would take keeps its text."""
    cfg, conn = env2
    _w(cfg.root("기존").path / "회의.txt", "회의")
    scan_root(cfg, conn, cfg.root("기존"))
    mine = _w(cfg.vault / "회의록" / "회의 (txt).md", "내가 쓴 메모")
    row = _doc(conn, "기존", "회의.txt")
    out = classes_mod.set_class(cfg, conn, row["doc_id"], "회의록", source="user", batch="user-t")
    assert mine.read_text(encoding="utf-8") == "내가 쓴 메모" and out["note"] != "회의록/회의 (txt).md"


def test_odd_scores_from_the_ai_count_as_zero():
    """C26: true, "NaN", 7 are not 100%."""
    assert score(True) == 0 and score("NaN") == 0 and score(7) == 0 and score(None) == 0
    assert score("0.9") == 0.9 and score(0.8) == 0.8


def test_an_undone_document_is_not_gathered_straight_back(env2):
    """U5: after 되돌리기 the document waits until the user files it; grouping does not put it back."""
    cfg, conn = env2
    old = cfg.root("기존").path
    for i in range(4):
        _w(old / f"신청서 {i}.txt", f"신청서 {i}")
    scan_root(cfg, conn, cfg.root("기존"))
    for i in range(4):
        save_meta(conn, _doc(conn, "기존", f"신청서 {i}.txt")["doc_id"], {"topic": "행사", "source": "llm"})
    brain = Brain(groups=[{"folder": "행사", "ids": [1]}])
    assert group_subjects(cfg, conn, brain)["filed"] == 4
    batch = conn.execute("SELECT batch_id FROM class_moves WHERE source='group'").fetchone()[0]
    classes_mod.undo_batch(cfg, conn, batch)
    assert group_subjects(cfg, conn, brain)["filed"] == 0
    assert {r[0] for r in conn.execute("SELECT DISTINCT class_source FROM documents")} == {"undo"}


def test_switching_off_stops_the_inbox_between_files(env2):
    """C20: 자동 정리 off: files not started yet stay in the inbox."""
    cfg, conn = env2
    _w(cfg.inbox / "a.txt", "a")
    _w(cfg.inbox / "b.txt", "b")
    assert process_inbox(cfg, conn, lambda c, k, s, r: place(c, k, Brain(), s, r), stop=lambda: True) == []
    assert (cfg.inbox / "a.txt").exists() and (cfg.inbox / "b.txt").exists()


def test_files_without_text_are_not_read_one_by_one(env2, monkeypatch):
    """The background AI reads documents with text only: photos, archives and unreadable documents keep their
    name-only note where the original is (the user's choice: a big archive has thousands of them)."""
    from docarchive.ingest.service import Ingestor
    cfg, conn = env2
    old = cfg.root("기존").path
    _w(old / "사진.jpg", "jpg")
    _w(old / "묶음.zip", "zip")
    _w(old / "보고서.txt", "보고서 내용")
    scan_root(cfg, conn, cfg.root("기존"))
    seen = []

    def placer(c, k, s, r):
        seen.append(Path(s).name)
        return place(c, k, Brain({"보고서.txt": ("보고", "", 0.0)}), s, r)
    ing = Ingestor(cfg, placer, use_watcher=False, scan_on_start=False)
    monkeypatch.setattr("docarchive.ingest.service.ai_alive", lambda cfg: True)
    while ing._classify_round(conn):
        pass
    assert seen == ["보고서.txt"] and ing.status["classify"]["total"] == 1
    assert _doc(conn, "기존", "사진.jpg")["note_path"] == "기존/사진 (jpg).md"  # still found by name


def test_undo_takes_only_what_was_shown_and_lists_분류대기_again(env2):
    """N2: a day's AI batch grows after the list was shown: 되돌리기 takes back only what was seen (upto).
    N7: a document that goes back into 분류대기 is listed there again."""
    from docarchive.organize.pending import list_pending
    cfg, conn = env2
    new = cfg.root("문서함").path
    for n in ("a.txt", "b.txt"):
        _w(new / "분류대기" / n, n)
    scan_root(cfg, conn, cfg.root("문서함"))
    a, b = (_doc(conn, "문서함", f"분류대기/{n}")["doc_id"] for n in ("a.txt", "b.txt"))
    classes_mod.set_class(cfg, conn, a, "업무", source="ai", batch="ai-20261225")
    shown = classes_mod.batches(conn)[0]
    assert shown["names"] == ["a.txt"] and shown["folders"] == ["업무"]
    classes_mod.set_class(cfg, conn, b, "업무", source="ai", batch="ai-20261225")  # filed after the list was shown
    out = classes_mod.undo_batch(cfg, conn, "ai-20261225", upto=shown["last_id"])
    assert out["back"] == 1 and (new / "분류대기" / "a.txt").exists() and (new / "업무" / "b.txt").exists()
    assert [i["name"] for i in list_pending(cfg, conn)] == ["a.txt"]


def test_an_answer_about_an_older_version_is_dropped(env2):
    """N3: the file was re-saved while the AI read it: that answer is not applied to the new content."""
    from docarchive.ingest.pipeline import index_file
    from docarchive.organize.pending import rejudge
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "연구" / "x.txt", "연구")
    scan_root(cfg, conn, cfg.root("문서함"))
    save_meta(conn, _doc(conn, "문서함", "연구/x.txt")["doc_id"], {"topic": "연구", "source": "llm"})
    _w(cfg.inbox / "메모.txt", "메모")
    process_inbox(cfg, conn, lambda c, k, s, r: place(c, k, Brain(), s, r))  # waits in 분류대기
    target = new / "분류대기" / "메모.txt"
    brain = Brain({"메모.txt": ("연구", "연구", 0.95)})

    def placer(c, k, s, r):  # the user saves a new version while the AI is reading
        target.write_text("완전히 다른 새 내용", encoding="utf-8")
        index_file(c, k, c.root("문서함"), target)
        return place(c, k, brain, s, r)
    out = rejudge(cfg, conn, placer)
    assert out["moved"] == 0 and target.exists()


def test_rules_are_capped_and_heap_names_refused_at_any_level(env2):
    """N13: more rules than the AI reads are refused; C26: '개인/회의' is a heap name too."""
    from docarchive import chat
    from docarchive.organize.grouping import _generic
    cfg, conn = env2
    for i in range(chat.MAX_GUIDANCE):
        chat.apply(cfg, conn, {"kind": "guide", "text": f"기준 {i}"})
    with pytest.raises(ValueError):
        chat.apply(cfg, conn, {"kind": "guide", "text": "하나 더"})
    assert _generic("개인/회의") and _generic("기타") and not _generic("연구/회의")


def test_one_document_may_join_an_existing_folder(env2):
    """N8: joining a folder that exists does not wait for four documents."""
    cfg, conn = env2
    old = cfg.root("기존").path
    _w(old / "보고서.txt", "보고")
    _w(cfg.root("문서함").path / "보고" / "있던.txt", "있던 보고서")
    scan_root(cfg, conn, cfg.root("기존"))
    scan_root(cfg, conn, cfg.root("문서함"))
    save_meta(conn, _doc(conn, "기존", "보고서.txt")["doc_id"], {"topic": "보고", "source": "llm"})
    brain = Brain({"보고서.txt": ("보고", "보고", 0.9)}, groups=[{"folder": "보고", "ids": [1]}])
    assert group_subjects(cfg, conn, brain)["filed"] == 1
    assert _doc(conn, "기존", "보고서.txt")["class_dir"] == "보고"


def test_memo_under_its_heading_survives_a_rewrite(env2):
    """N11: what the user writes under '## 내 메모' in a note is kept when the program writes the note again,
    and it is not taken for the document's text when the DB is rebuilt from the notes."""
    from docarchive.ingest.pipeline import rerender_note
    from docarchive.search.index import parse_note_sections
    cfg, conn = env2
    _w(cfg.root("기존").path / "보고서.txt", "본문 내용")
    scan_root(cfg, conn, cfg.root("기존"))
    row = _doc(conn, "기존", "보고서.txt")
    note = cfg.vault / row["note_path"]
    note.write_text(note.read_text(encoding="utf-8") + "\n## 내 메모\n다음 주에 다시 볼 것\n", encoding="utf-8")
    rerender_note(cfg, conn, row["doc_id"])
    text = note.read_text(encoding="utf-8")
    assert "## 내 메모\n다음 주에 다시 볼 것" in text and text.count("## 내 메모") == 1
    body = text.split("---\n", 2)[2]
    assert all("다음 주에" not in s[4] for s in parse_note_sections(body))


def test_a_case_only_rename_keeps_the_document(env2):
    """C16: 'ABC.txt' renamed to 'abc.txt' (one file on NTFS) is the same document, not a second one."""
    cfg, conn = env2
    old = cfg.root("기존").path
    _w(old / "ABC.txt", "내용")
    scan_root(cfg, conn, cfg.root("기존"))
    first = _doc(conn, "기존", "ABC.txt")["doc_id"]
    os.replace(old / "ABC.txt", old / "abc.txt")
    from docarchive.ingest.pipeline import index_file
    index_file(cfg, conn, cfg.root("기존"), old / "abc.txt")
    assert _doc(conn, "기존", "abc.txt")["doc_id"] == first
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_undo_leaves_a_replaced_file_alone(env2):
    """C17: a different file saved under the filed name since is not moved back by 되돌리기."""
    from docarchive.ingest.pipeline import index_file
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "분류대기" / "계약.txt", "옛 계약")
    scan_root(cfg, conn, cfg.root("문서함"))
    doc = _doc(conn, "문서함", "분류대기/계약.txt")["doc_id"]
    classes_mod.set_class(cfg, conn, doc, "계약", source="ai", batch="ai-x")
    (new / "계약" / "계약.txt").write_text("완전히 새 계약서", encoding="utf-8")
    index_file(cfg, conn, cfg.root("문서함"), new / "계약" / "계약.txt")
    out = classes_mod.undo_batch(cfg, conn, "ai-x")
    assert out["back"] == 0 and out["skipped"] == 1 and (new / "계약" / "계약.txt").exists()


def test_an_original_in_use_follows_its_note_later(env2, monkeypatch):
    """C15: the note was moved while the original was open in Word: the original follows once it is closed."""
    cfg, conn = env2
    new = cfg.root("문서함").path
    _w(new / "분류대기" / "견적.txt", "견적")
    scan_root(cfg, conn, cfg.root("문서함"))
    row = _doc(conn, "문서함", "분류대기/견적.txt")
    (cfg.vault / "거래").mkdir(parents=True)
    moved = cfg.vault / "거래" / Path(row["note_path"]).name
    os.replace(cfg.vault / row["note_path"], moved)
    import docarchive.organize.moving as moving
    real = moving.move_doc
    monkeypatch.setattr(moving, "move_doc", lambda *a, **k: (_ for _ in ()).throw(PermissionError("열려 있음")))
    classes_mod.note_moved(cfg, conn, moved)
    assert (new / "분류대기" / "견적.txt").exists()  # still in use
    monkeypatch.setattr(moving, "move_doc", real)
    assert classes_mod.follow_originals(cfg, conn) == 1
    assert (new / "거래" / "견적.txt").exists()


def test_a_read_blocked_file_is_found_by_name(env2, monkeypatch):
    """DRM agents may refuse reading altogether: the file is still archived with a name-only note."""
    import docarchive.ingest.pipeline as pipeline
    cfg, conn = env2
    _w(cfg.root("기존").path / "기밀.docx", "x")
    monkeypatch.setattr(pipeline, "sha256_file", lambda p: (_ for _ in ()).throw(PermissionError("DRM")))
    scan_root(cfg, conn, cfg.root("기존"))
    row = _doc(conn, "기존", "기밀.docx")
    assert row is not None and "읽기가 막힌 파일" in row["status_detail"] and row["sha256"].startswith("unreadable:")
