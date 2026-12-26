"""Regression tests for stage S2 (keyword search, server, UI)."""
import os
import shutil

import pytest
from fastapi.testclient import TestClient

from docarchive.db import connect
from docarchive.ingest.scanner import scan_root
from docarchive.search import textproc as tp
from docarchive.search.engine import SearchEngine
from docarchive.search.index import GLOSSARY_FILE, rebuild_from_vault, restore_if_db_lost
from docarchive.server.app import create_app

from conftest import make_docx


def names(res):
    return [r["name"] for r in res["results"]]


def _write(root, rel, text):
    p = root.path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _big_docx(path, n, word):
    from docx import Document
    d = Document()
    for i in range(n):
        d.add_heading(f"{word} 항목 {i}", level=2)
        d.add_paragraph(f"{word} 세부 내용 {i}")
    path.parent.mkdir(parents=True, exist_ok=True)
    d.save(path)


def test_r1_huge_document_does_not_crowd_out_others(env):
    cfg, conn = env
    root = cfg.roots[0]
    _big_docx(root.path / "재무" / "예산 총람.docx", 350, "예산")
    for i in range(5):
        _write(root, f"총무/예산 메모 {i}.txt", f"부서 예산 집행 메모 {i}")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    n = names(eng.search("예산", limit=20))
    assert sum(x.startswith("예산 메모") for x in n) == 5 and "예산 총람.docx" in n
    assert len(names(eng.search("예산", filters={"folder": "총무"}))) == 5


def test_r2_bare_numbers_get_no_exact_bonus(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(12):
        _write(root, f"회의/2025년 회의 {i}.txt", f"2025년 정기 회의 {i}")
    _write(root, "재무/계획.txt", "2025년 예산 계획")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("2025년 예산")
    assert res["results"][0]["name"] == "계획.txt"
    assert all(r["match"] != "exact" for r in res["results"])


def test_r3_codes_stop_at_particles_and_punctuation():
    assert tp.codes("A-017은 A-017. A-017/A-018 ABC123이 v2.1") == ["a-017", "a-017", "a-017", "a-018", "abc123", "v2.1"]


def test_r4_exclusions(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "납기 단축 초안 메모")
    _write(root, "b.txt", "납기 단축 확정")
    make_docx(root.path / "c.docx")  # 구매 지침: has 본부장 in one section, 결재 elsewhere
    _write(root, "d.txt", "납기 안 검토")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    assert names(eng.search('납기 -"초안 메모"')) == ["b.txt"] or "a.txt" not in names(eng.search('납기 -"초안 메모"'))
    assert "a.txt" in names(eng.search("납기"))
    assert "c.docx" not in names(eng.search("결재 -본부장"))  # excluded word in another section of the same doc
    assert "d.txt" not in names(eng.search("납기 -안"))


def test_r5_and_across_sections_with_filter(env):
    cfg, conn = env
    root = cfg.roots[0]
    from docx import Document
    d = Document()
    d.add_heading("1장", level=1)
    d.add_paragraph("납기 일정")
    d.add_heading("2장", level=1)
    d.add_paragraph("단축 방안")
    (root.path / "b").mkdir()
    d.save(root.path / "b" / "흩어진.docx")
    for i in range(6):
        _write(root, f"a/같이{i}.txt", "납기 단축 확정")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("납기 단축", filters={"folder": "b"})
    assert names(res) == ["흩어진.docx"]


def test_r6_multiword_glossary_term(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "발주.txt", "발주서 양식")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    eng.set_glossary([["PO", "발주서", "Purchase Order"]])
    assert "발주.txt" in names(eng.search("Purchase Order"))
    assert "발주.txt" in names(eng.search("purchase order"))


@pytest.mark.parametrize("folder", ["영업\\A식품", "문서함/영업", "/영업/", "영업/a식품"])
def test_r7_folder_filter_forms(env, folder):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "영업/A식품/견적.txt", "견적 금액")
    _write(root, "총무/견적.txt", "견적 금액")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("견적", filters={"folder": folder})
    assert [r["rel_path"] for r in res["results"]] == ["영업/A식품/견적.txt"]


def test_r8_lost_db_is_restored_from_notes_before_scan(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "규정.txt", "출장비 정산 규정")
    scan_root(cfg, conn, root)
    ids = {r["rel_path"]: r["doc_id"] for r in conn.execute("SELECT rel_path, doc_id FROM documents")}
    conn.close()
    for f in cfg.app_dir.glob("archive.db*"):
        f.unlink()
    conn2 = connect(cfg.db_path)
    assert restore_if_db_lost(cfg, conn2) == 1
    st = scan_root(cfg, conn2, root)
    assert st.created == 0
    assert {r["rel_path"]: r["doc_id"] for r in conn2.execute("SELECT rel_path, doc_id FROM documents")} == ids
    assert len(list(cfg.vault.rglob("*.md"))) == 1
    assert "규정.txt" in names(SearchEngine(cfg, conn2).search("출장비"))
    conn2.close()


def test_r9_r10_r12_rebuild_skips_bad_notes_and_restores_identity(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문 하나")
    scan_root(cfg, conn, root)
    (cfg.vault / "메모.md").write_text("---\n그냥 메모\n---\n내용", encoding="utf-8")
    (cfg.vault / "evil.md").write_text("---\ndoc_id: x1\nroot: 문서함\nsource_rel: ../evil.txt\ntype: txt\n---\n본문",
                                       encoding="utf-8")
    trash = cfg.vault / ".trash"
    trash.mkdir()
    (trash / "old.md").write_text("---\ndoc_id: x2\nroot: 문서함\nsource_rel: old.txt\ntype: txt\n---\n본문",
                                  encoding="utf-8")
    conn.execute("DELETE FROM documents")
    assert rebuild_from_vault(cfg, conn) == 1
    rows = conn.execute("SELECT * FROM documents").fetchall()
    assert [r["rel_path"] for r in rows] == ["a.txt"] and rows[0]["file_id"] and rows[0]["size"]
    ev = conn.execute("SELECT detail FROM events WHERE kind='rebuilt_from_vault'").fetchone()["detail"]
    assert "evil.md" in ev
    os.rename(root.path / "a.txt", root.path / "b.txt")  # rename right after restore is still a move
    st = scan_root(cfg, conn, root)
    assert st.moved == 1 and st.created == 0


def test_r10_open_refuses_paths_outside_root(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    conn.execute("UPDATE documents SET rel_path='../outside.txt'")
    calls = []

    class Op:
        def open_file(self, p):
            calls.append(p)

        def reveal_in_folder(self, p):
            calls.append(p)

        def open_uri(self, u):
            calls.append(u)

    c = TestClient(create_app(cfg, opener_mod=Op(), token="T"))
    c.headers.update({"X-Token": "T"})
    doc_id = conn.execute("SELECT doc_id FROM documents").fetchone()[0]
    for target in ("source", "folder"):
        assert c.post("/api/open", json={"doc_id": doc_id, "target": target}).status_code == 409
    assert calls == []


def test_r11_glossary_backup_and_restore(env):
    cfg, conn = env
    eng = SearchEngine(cfg, conn)
    eng.set_glossary([["KPI", "핵심성과지표"]])
    assert "핵심성과지표" in (cfg.app_dir / GLOSSARY_FILE).read_text(encoding="utf-8")
    conn.execute("DELETE FROM glossary")
    eng2 = SearchEngine(cfg, conn)
    assert eng2.glossary_groups() == [["KPI", "핵심성과지표"]]


def test_r13_single_instance(tmp_path):
    from docarchive.server.single import acquire_instance_lock, release_instance_lock
    a = acquire_instance_lock(tmp_path)
    assert a is not None and acquire_instance_lock(tmp_path) is None
    release_instance_lock(a)
    b = acquire_instance_lock(tmp_path)
    assert b is not None
    release_instance_lock(b)


def test_r15_note_anchor_uses_heading_as_written(env):
    cfg, conn = env
    root = cfg.roots[0]
    from docx import Document
    d = Document()
    d.add_heading("제1장 [별첨] A|B", level=1)
    d.add_paragraph("첨부 목록")
    d.save(root.path / "a.docx")
    scan_root(cfg, conn, root)
    uris = []

    class Op:
        def open_uri(self, u):
            uris.append(u)

    c = TestClient(create_app(cfg, opener_mod=Op(), token="T"))
    c.headers.update({"X-Token": "T"})
    doc_id = conn.execute("SELECT doc_id FROM documents").fetchone()[0]
    c.post("/api/open", json={"doc_id": doc_id, "target": "note", "anchor": "제1장 [별첨] A|B"})
    from urllib.parse import unquote
    assert unquote(uris[0]).endswith("#제1장 별첨 A B")


def test_r16_suggestion_replaces_only_the_wrong_word(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본부장 결재 절차")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("본부장 결제 기한")
    assert "본부장 결재 기한" in res["suggestions"]


def test_r17_open_errors_are_reported(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    from docarchive.server.opener import OpenError

    class Op:
        def open_file(self, p):
            raise OpenError("열 수 없음: 연결된 앱 없음")

    c = TestClient(create_app(cfg, opener_mod=Op(), token="T"))
    c.headers.update({"X-Token": "T"})
    doc_id = conn.execute("SELECT doc_id FROM documents").fetchone()[0]
    r = c.post("/api/open", json={"doc_id": doc_id, "target": "source"})
    assert r.status_code == 500 and "연결된 앱 없음" in r.json()["detail"]


def test_r18_short_or_symbol_phrases(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "납기 표 · 검토")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    assert "a.txt" in names(eng.search('납기 "표"'))
    assert "a.txt" in names(eng.search('납기 "·"'))


# ================================================================ round 2

def test_n1_one_letter_word_and_stopwords(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(6):
        _write(root, f"잡/출장 {i}.txt", f"출장 보고 {i}. 비 오는 날")
    for i in range(4):
        _write(root, f"규정/출장비 {i}.txt", f"출장비 정산 {i}")
    for i in range(3):
        _write(root, f"설계/검토 {i}.txt", f"설계 검토 회의 {i}")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    n = names(eng.search("출장 비", limit=30))
    assert sum(x.startswith("출장비") for x in n) == 4
    assert len(eng.search("설계 및 검토")["results"]) == 3


def test_n2_codes_keep_trailing_letters(env):
    assert tp.codes("A-017B SM-G991N A-017은") == ["a-017b", "sm-g991n", "g991n", "a-017"]
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "품번 A-017 재고")
    _write(root, "b.txt", "품번 A-017B 재고")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("A-017")
    assert [r["name"] for r in res["results"] if r["match"] == "exact"] == ["a.txt"]


def test_n3_exclusion_by_word_not_characters(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "납기 기초 안전 교육")
    _write(root, "b.txt", "납기 초안 메모")
    scan_root(cfg, conn, root)
    assert names(SearchEngine(cfg, conn).search("납기 -초안")) == ["a.txt"]


def test_n4_giant_documents_do_not_hide_others(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(12):
        _big_docx(root.path / "재무" / f"총람 {i}.docx", 520, "예산")
    for i in range(40):
        _write(root, f"총무/예산 메모 {i}.txt", f"예산 메모 {i}")
    scan_root(cfg, conn, root)
    n = names(SearchEngine(cfg, conn).search("예산", limit=100))
    assert sum(x.startswith("예산 메모") for x in n) == 40


def test_n5_failed_restore_blocks_scanning(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    conn.execute("DELETE FROM documents")
    root.name = "새이름"  # config renamed: notes still say 문서함
    from docarchive.search.index import RestoreError, restore_if_db_lost
    with pytest.raises(RestoreError):
        restore_if_db_lost(cfg, conn)
    from docarchive.ingest.service import Ingestor
    ing = Ingestor(cfg, use_watcher=False, scan_on_start=True)
    ing._run()  # returns at once when blocked
    assert ing.status["state"] == "blocked"
    assert len(list(cfg.vault.rglob("*.md"))) == 1


def test_n8_full_explorer_path_in_folder_filter(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "영업/A식품/견적.txt", "견적 금액")
    _write(root, "총무/견적.txt", "견적 금액")
    scan_root(cfg, conn, root)
    full = '"' + str(root.path / "영업" / "A식품") + '"'
    res = SearchEngine(cfg, conn).search("견적", filters={"folder": full})
    assert [r["rel_path"] for r in res["results"]] == ["영업/A식품/견적.txt"]


def test_n10_two_codes_need_both_for_exact(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "both.txt", "A-017 과 B-220 비교")
    _write(root, "one.txt", "A-017 단독")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("A-017 B-220")
    assert {r["name"]: r["match"] for r in res["results"]}.get("one.txt") != "exact"
    assert res["results"][0]["name"] == "both.txt"


def test_n13_ansi_glossary_backup_restores(env):
    cfg, conn = env
    (cfg.app_dir / GLOSSARY_FILE).write_bytes("KPI, 핵심성과지표\n".encode("cp949"))
    assert SearchEngine(cfg, conn).glossary_groups() == [["KPI", "핵심성과지표"]]


def test_n14_stopword_phrase_is_ignored(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "납기 조정 수 있음")
    scan_root(cfg, conn, root)
    assert "a.txt" in names(SearchEngine(cfg, conn).search('납기 "수"'))


# ================================================================ round 3

def test_p1_exclusion_needs_consecutive_morphemes_or_exact_phrase(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "4분기 실적 보고, 참석 3명")
    _write(root, "b.txt", "3분기 실적 보고")
    _write(root, "c.txt", "납기 구매 절차와 보안 지침")
    _write(root, "d.txt", "납기 구매 지침 개정")
    _write(root, "e.txt", "재고 A-017 B동")
    _write(root, "f.txt", "재고 A-017B 목록")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    assert names(eng.search("실적 -3분기")) == ["a.txt"]
    assert names(eng.search('납기 -"구매 지침"')) == ["c.txt"]
    assert names(eng.search("재고 -A-017B")) == ["e.txt"]


def test_p2_glued_word_keeps_synonyms(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(3):
        _write(root, f"po{i}.txt", f"PO 견적 {i}")
        _write(root, f"bal{i}.txt", f"발주서 견적 {i}")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    eng.set_glossary([["PO", "발주서"]])
    assert len(eng.search("PO 견적")["results"]) == 6
    assert len(eng.search("PO 및 견적")["results"]) == 6


def test_p3_renamed_root_stops_restore(env, tmp_path):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    from docarchive.config import Root
    other = tmp_path / "다른함"
    other.mkdir()
    (other / "b.txt").write_text("다른 본문", encoding="utf-8")
    cfg.roots.append(Root("다른함", other, "link"))
    scan_root(cfg, conn, cfg.roots[1])
    conn.execute("DELETE FROM documents")
    cfg.roots[1].name = "바뀐이름"
    from docarchive.search.index import RestoreError, restore_if_db_lost
    with pytest.raises(RestoreError):
        restore_if_db_lost(cfg, conn)


def test_p6_prefixed_code_is_found_exactly(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "BOM_A-017.txt", "부품 목록")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).search("A-017")
    assert res["results"][0]["name"] == "BOM_A-017.txt" and res["results"][0]["match"] == "exact"


def test_p8_utf16_glossary_backup(env):
    cfg, conn = env
    (cfg.app_dir / GLOSSARY_FILE).write_bytes("KPI, 핵심성과지표\n".encode("utf-16"))
    assert SearchEngine(cfg, conn).glossary_groups() == [["KPI", "핵심성과지표"]]


# ================================================================ round 4

def test_q1_blocked_restore_writes_nothing_and_stays_blocked(env, tmp_path):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    from docarchive.config import Root
    other = tmp_path / "다른함"
    other.mkdir()
    (other / "b.txt").write_text("다른 본문", encoding="utf-8")
    cfg.roots.append(Root("다른함", other, "link"))
    scan_root(cfg, conn, root)
    scan_root(cfg, conn, cfg.roots[1])
    conn.execute("DELETE FROM documents")
    cfg.roots[1].name = "바뀐이름"
    from docarchive.search.index import RestoreError, restore_if_db_lost
    for _ in range(2):  # second start must still be blocked (nothing was half-restored)
        with pytest.raises(RestoreError):
            restore_if_db_lost(cfg, conn)
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    cfg.roots[1].name = "다른함"
    assert restore_if_db_lost(cfg, conn) == 2
    scan_root(cfg, conn, cfg.roots[1])
    assert len(list(cfg.vault.rglob("*.md"))) == 2


def test_q2_q3_exclusion_granularity(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "승인 완료 문서")
    _write(root, "b.txt", "미승인 문서 승인 대기")
    _write(root, "c.txt", "제안서 최종본")
    _write(root, "d.txt", "제안서 초안")
    _write(root, "e.txt", "견적 export report")
    _write(root, "f.txt", "견적 PO 발행")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    eng.set_glossary([["PO", "발주서"]])
    assert names(eng.search("승인 -미승인")) == ["a.txt"]
    assert names(eng.search("제안서 -최종본")) == ["d.txt"]
    assert names(eng.search("견적 -PO")) == ["e.txt"]


# ================================================================ round 5

def test_t1_long_note_with_korean_root_restores(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "가나다라마바사 " * 400)
    scan_root(cfg, conn, root)
    note = cfg.vault / conn.execute("SELECT note_path FROM documents").fetchone()[0]
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("---\n", "---\ntitle: " + "가" * 700 + "\n", 1), encoding="utf-8")  # long front matter
    conn.execute("DELETE FROM documents")
    from docarchive.search.index import restore_if_db_lost
    assert restore_if_db_lost(cfg, conn) == 1


def test_t2_exclusion_keeps_spacing_and_latin_words(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "승인 완료. 이미 승인된 목록")
    _write(root, "b.txt", "미승인 건 승인 대기")
    _write(root, "c.txt", "Enterprise 시스템 도입")
    _write(root, "d.txt", "ERP 도입 계획")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    assert names(eng.search("승인 -미승인")) == ["a.txt"]
    assert names(eng.search("도입 -ERP")) == ["c.txt"]
    assert names(eng.search('도입 -"ERP"')) == ["c.txt"]
