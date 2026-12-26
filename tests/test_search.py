import os
import shutil

import pytest

from docarchive.db import connect
from docarchive.ingest.scanner import scan_root
from docarchive.search.engine import SearchEngine, make_snippet, parse_query
from docarchive.search.index import rebuild_from_vault, rebuild_index
from docarchive.search import textproc as tp

from conftest import make_docx, make_pptx

DOCS = {
    "재무/예산지침.txt": "부서 예산을 초과하면 사전에 본부장 결재를 받는다.",
    "총무/출장비 정산규정.txt": "출장비 정산규정\n출장비는 영수증을 첨부해 청구한다.",
    "총무/출장 안내.txt": "국내 출장 비 정산 절차 안내문",
    "영업/품번표.txt": "품번 A-017 은 1,200개 재고가 있다.",
    "영업/다른품번.txt": "모델 A 017 시리즈와 B-220 비교",
    "기획/성과.txt": "올해 핵심성과지표 달성률은 92%다.",
    "기획/초안.txt": "납기 단축 초안 메모. 납기 단축은 검토 중.",
    "기획/확정.txt": "납기 단축 확정안: 2주 당김.",
}


@pytest.fixture
def indexed(env):
    cfg, conn = env
    root = cfg.roots[0]
    for rel, text in DOCS.items():
        p = root.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    make_docx(root.path / "기획" / "구매 지침.docx")
    make_pptx(root.path / "영업" / "제안서.pptx")
    scan_root(cfg, conn, root)
    return cfg, conn, SearchEngine(cfg, conn)


def names(res):
    return [r["name"] for r in res["results"]]


def test_particles_handled_by_morphemes(indexed):
    _, _, eng = indexed
    assert "예산지침.txt" in names(eng.search("예산"))
    assert "예산지침.txt" in names(eng.search("결재"))


def test_spacing_variants(indexed):
    _, _, eng = indexed
    for q in ("출장비", "출장 비"):
        n = names(eng.search(q))
        assert "출장비 정산규정.txt" in n and "출장 안내.txt" in n, (q, n)
    assert "출장비 정산규정.txt" in names(eng.search("정산 규정"))


def test_codes_exact(indexed):
    _, _, eng = indexed
    res = eng.search("A-017")
    assert res["results"][0]["name"] in ("품번표.txt", "구매 지침.docx", "제안서.pptx")
    assert res["results"][0]["match"] == "exact"
    assert "다른품번.txt" not in [r["name"] for r in res["results"] if r["match"] == "exact"]


def test_glossary_expansion(indexed):
    _, _, eng = indexed
    assert "성과.txt" not in names(eng.search("KPI"))
    eng.set_glossary([["KPI", "핵심성과지표", "성과지표"]])
    res = eng.search("KPI")
    assert "성과.txt" in names(res) and res["expanded"]["KPI"]


def test_typo_suggestion_not_autocorrect(indexed):
    _, _, eng = indexed
    res = eng.search("결제")
    assert "결재" in res["suggestions"]
    assert "예산지침.txt" not in names(res)  # never silently corrected


def test_phrase_and_exclusion(indexed):
    _, _, eng = indexed
    n = names(eng.search('"납기 단축"'))
    assert set(n) >= {"초안.txt", "확정.txt"}
    n = names(eng.search('"납기 단축" -초안'))
    assert "확정.txt" in n and "초안.txt" not in n


def test_filters_and_metadata(indexed):
    _, _, eng = indexed
    n = names(eng.search("A-017", filters={"exts": ["pptx"]}))
    assert n == ["제안서.pptx"]
    n = names(eng.search("출장비", filters={"folder": "총무"}))
    assert set(n) == {"출장비 정산규정.txt", "출장 안내.txt"}
    res = eng.search("납기")
    r = next(x for x in res["results"] if x["name"] == "제안서.pptx")
    assert r["loc"] == {"slide": 1} and r["heading"].startswith("슬라이드 01")
    assert r["author"] == "김OO"


def test_snippet_marks(indexed):
    q = parse_query("납기 단축")
    s = make_snippet("이번 회의에서 납기 단축 건을 논의했다", q)
    assert "<<납기 단축>>" in s or ("<<납기>>" in s and "<<단축>>" in s)
    assert "<<<<" not in s


def test_missing_documents_still_found_and_flagged(indexed):
    cfg, conn, eng = indexed
    os.remove(cfg.roots[0].path / "재무" / "예산지침.txt")
    scan_root(cfg, conn, cfg.roots[0])
    r = next(x for x in eng.search("예산")["results"] if x["name"] == "예산지침.txt")
    assert r["status"] == "missing"
    assert "예산지침.txt" not in names(eng.search("예산", filters={"include_missing": False}))


def test_index_follows_updates_and_rebuilds(indexed):
    cfg, conn, eng = indexed
    p = cfg.roots[0].path / "기획" / "확정.txt"
    p.write_text("완전히 바뀐 내용: 원가 절감 표", encoding="utf-8")
    os.utime(p, (1, 2_000_000_000))
    scan_root(cfg, conn, cfg.roots[0])
    assert "확정.txt" in names(eng.search("원가 절감"))
    assert "확정.txt" not in names(eng.search('"납기 단축"'))
    before = {q: names(eng.search(q)) for q in ("출장비", "예산", "A-017", "원가 절감")}
    rebuild_index(conn)
    assert {q: names(eng.search(q)) for q in before} == before


def test_rebuild_from_vault_only(indexed):
    cfg, conn, eng = indexed
    queries = ("출장비", "예산", "A-017", "납기", "구매 승인")
    before = {q: sorted(names(eng.search(q))) for q in queries}
    conn.close()
    os.remove(cfg.db_path)
    for ext in ("-wal", "-shm"):
        if os.path.exists(str(cfg.db_path) + ext):
            os.remove(str(cfg.db_path) + ext)
    conn2 = connect(cfg.db_path)
    n = rebuild_from_vault(cfg, conn2)
    assert n == len(DOCS) + 2
    eng2 = SearchEngine(cfg, conn2)
    assert {q: sorted(names(eng2.search(q))) for q in queries} == before
    # a later scan must not re-convert everything (same sha + signature)
    st = scan_root(cfg, conn2, cfg.roots[0])
    assert st.created == 0 and st.updated == 0
    conn2.close()


def test_textproc_basics():
    assert tp.bigrams("출장 비") == tp.bigrams("출장비") == ["출장", "장비"]
    assert "a-017" in tp.codes("품번 A-017 재고") and "제12조의2" in tp.codes("제12조의 2 참조")
    assert tp.jamo("결제") != tp.jamo("결재")
    assert "예산" in tp.morph_tokens("예산을 초과하면")
