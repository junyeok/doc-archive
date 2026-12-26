"""Regression tests for stage S3 (clue search)."""
import os
import time
from datetime import date

import pytest

from docarchive.ingest.scanner import scan_root
from docarchive.llm.client import LLMClient, LLMError
from docarchive.search.clue import _grounded, _person, clue_search, parse_period, rule_interpret
from docarchive.search.engine import SearchEngine

from test_clue import DOCS, FakeLLM, TODAY, _ts, names


@pytest.fixture
def indexed(env):
    cfg, conn = env
    root = cfg.roots[0]
    docs = dict(DOCS)
    for i in range(6):
        docs[f"영업/한빛식품/한빛 메모 {i}.txt"] = (f"한빛식품 납기 메모 {i}", "2025-10-0%d" % (i + 1))
    docs["영업/한빛식품/한빛 납품.txt"] = ("한빛식품 납기 일정 단축 확정", "2025-10-12")
    for rel, (text, d) in docs.items():
        p = root.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.utime(p, (_ts(d), _ts(d)))
    scan_root(cfg, conn, root)
    return cfg, conn, SearchEngine(cfg, conn)


def _llm(keywords, org=None, **kw):
    return FakeLLM(interpret={"keywords": keywords, "type": kw.get("type", []), "date_from": kw.get("df"),
                              "date_to": kw.get("dt"), "person": None, "org": org})


def test_r1_unpinned_org_does_not_shrink_results(indexed):
    _, _, eng = indexed
    llm = _llm([{"word": "납기", "alts": []}], org="한빛식품")
    with_org = clue_search(eng, llm, "한빛식품 납기", today=TODAY)
    without = clue_search(eng, None, "납기", today=TODAY)
    assert set(names(without)) <= set(names(with_org))
    assert names(with_org)[0].startswith("한빛")


def test_r2_pinned_keyword_is_required(indexed):
    _, _, eng = indexed
    first = clue_search(eng, None, "출장비 납기", today=TODAY)
    assert "출장비 정산규정.txt" in names(first)
    pinned = clue_search(eng, None, "출장비 납기", today=TODAY, interpretation=first["interpretation"],
                         pinned=["kw:납기"])
    assert "출장비 정산규정.txt" not in names(pinned) and names(pinned)


def test_r3_removed_keyword_stays_removed_and_condition_only_clues_work(indexed):
    _, _, eng = indexed
    first = clue_search(eng, None, "납기", today=TODAY)
    gone = clue_search(eng, None, "납기", today=TODAY, interpretation=first["interpretation"], removed=["kw:납기"])
    assert gone["results"] == []
    only_period = clue_search(eng, None, "작년 가을", today=TODAY)
    assert only_period["results"] and all("2025-09" <= (r["modified"] or "")[:7] <= "2025-11" for r in only_period["results"])
    ppt = clue_search(eng, None, "작년 가을 PPT", today=TODAY, pinned=[])
    assert isinstance(ppt["results"], list)


def test_r5_only_pinned_format_filters(indexed):
    _, _, eng = indexed
    first = clue_search(eng, None, "납기 TXT PDF", today=TODAY)
    assert {"txt", "pdf"} <= set(first["interpretation"]["exts"])
    res = clue_search(eng, None, "납기 TXT PDF", today=TODAY, interpretation=first["interpretation"], pinned=["type:pdf"])
    assert all(r["ext"] == ".pdf" for r in res["results"])


def test_r6_screen_filters_and_pinned_conditions_intersect(indexed):
    _, _, eng = indexed
    first = clue_search(eng, None, "작년 가을 납기 TXT", today=TODAY)
    res = clue_search(eng, None, "작년 가을 납기 TXT", today=TODAY, interpretation=first["interpretation"],
                      pinned=["type:txt"], filters={"exts": ["pdf"]})
    assert res["results"] == [] and res["fallback"]
    res = clue_search(eng, None, "작년 가을 납기", today=TODAY, interpretation=first["interpretation"],
                      pinned=["date"], filters={"date_to": "2025-10-10"})
    assert res["results"] and all((r["modified"] or "")[:10] <= "2025-10-10" for r in res["results"])


def test_r7_ungrounded_ai_reason_is_dropped():
    line = "[1] 파일: 영업/A식품/납품.txt | 작성자: - | 날짜: 2024-03-10 | 위치: - | 발췌: A식품 납기 2주 당김"
    assert not _grounded("홍길동이 2030년에 승인", line)
    assert not _grounded("납기 3주 당김", line)
    assert _grounded("A식품 납기 2주 당김 언급", line)


def test_r9_malformed_llm_output_falls_back(indexed, monkeypatch):
    _, _, eng = indexed
    for bad in ({"keywords": None, "type": None}, {"keywords": [None, "x"], "type": [{}]}):
        res = clue_search(eng, FakeLLM(interpret=bad, rerank={"items": [None, {"n": "x"}]}), "납기", today=TODAY)
        assert res["results"]
    import httpx
    from docarchive.config import LLMConfig

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": []}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())
    with pytest.raises(LLMError):
        LLMClient(LLMConfig(enabled=True)).chat_json("s", "u", {})


def test_r10_rerank_failure_is_reported(indexed):
    _, _, eng = indexed

    class HalfLLM(FakeLLM):
        def chat_json(self, system, user, schema, **kw):
            if "items" in schema["properties"]:
                raise LLMError("timeout")
            return super().chat_json(system, user, schema, **kw)

    res = clue_search(eng, HalfLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [],
                                               "date_from": None, "date_to": None, "person": None, "org": None}),
                      "납기", today=TODAY)
    assert res["results"] and "재정렬" in res["fallback"]


def test_r11_time_budget_skips_rerank(indexed):
    _, _, eng = indexed

    class SlowLLM(FakeLLM):
        class cfg:
            timeout = 5.0

        def chat_json(self, system, user, schema, **kw):
            if "items" not in schema["properties"]:
                time.sleep(0.2)
            return super().chat_json(system, user, schema, **kw)

    llm = SlowLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [], "date_from": None,
                             "date_to": None, "person": None, "org": None})
    res = clue_search(eng, llm, "납기", today=TODAY)
    assert llm.calls == ["interpret"] and "시간" in res["fallback"]
    llm2 = FakeLLM(fail=True)
    first = clue_search(eng, llm2, "납기", today=TODAY)
    llm2.calls.clear()
    clue_search(eng, llm2, "납기", today=TODAY, interpretation=first["interpretation"], removed=["kw:x"])
    assert llm2.calls == []  # interpretation had failed: chip edits do not wait for the LLM again


def test_r12_one_sided_llm_date_keeps_rule_period(indexed):
    _, _, eng = indexed
    llm = _llm([{"word": "납기", "alts": []}], df="2026-02-01", dt=None)
    it = clue_search(eng, llm, "작년 가을 납기", today=TODAY)["interpretation"]
    assert (it["date_from"], it["date_to"], it["date_label"]) == ("2025-09-01", "2025-11-30", "2025년 가을")


@pytest.mark.parametrize("text,expect", [
    ("돌봄 서비스", (None, None)), ("늘봄학교 운영", (None, None)), ("1999년", ("1999-01-01", "1999-12-31")),
    ("100년 기념", (None, None)), ("작년가을", ("2025-09-01", "2025-11-30")), ("25년 봄", ("2025-03-01", "2025-05-31")),
    ("겨울철 점검", ("2025-12-01", "2026-02-28")), ("2025.10 회의록", ("2025-10-01", "2025-10-31")),
])
def test_r13_period_words_need_boundaries(text, expect):
    assert parse_period(text, date(2026, 6, 1))[:2] == expect


def test_r13_keywords_keep_words_that_contain_season_letters():
    words = [k["word"] for k in rule_interpret("돌봄 서비스 늘봄학교", TODAY).keywords]
    assert "돌봄" in words and "늘봄학교" in words or "늘봄" in " ".join(words)


@pytest.mark.parametrize("text,who", [
    ("김 과장님이 만든", "김"), ("박 과장께서 보낸", "박"), ("이 과장한테 받은", "이"), ("최 부장에게 보낸", "최"),
    ("그 과장이 쓴", None), ("대표이사 보고", None), ("기술 이사님", None),
])
def test_r14_person_with_honorifics_and_particles(text, who):
    assert _person(text) == who


def test_extra_ppt_chip_includes_old_ppt(indexed):
    cfg, conn, eng = indexed
    conn.execute("UPDATE documents SET ext='.ppt' WHERE rel_path LIKE '%회의록%'")
    first = clue_search(eng, None, "일정 PPT", today=TODAY)
    res = clue_search(eng, None, "일정 PPT", today=TODAY, interpretation=first["interpretation"], pinned=["type:pptx"])
    assert "회의록 2025-10.txt" in names(res)


def test_extra_inflected_filler_is_not_a_keyword():
    words = [k["word"] for k in rule_interpret("김 과장이 만든 PPT", TODAY).keywords]
    assert "만들" not in words and "만든" not in words


# ================================================================ round 2

def test_r2_pinned_keyword_survives_rank_cut(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(320):
        p = root.path / f"일정/짧은 {i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"일정 {i}", encoding="utf-8")
    for i in range(5):
        p = root.path / f"납기/긴 {i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("배경 설명 " * 200 + "납기 조정", encoding="utf-8")
    scan_root(cfg, conn, root)
    eng = SearchEngine(cfg, conn)
    first = clue_search(eng, None, "일정 납기", today=TODAY)
    res = clue_search(eng, None, "일정 납기", today=TODAY, interpretation=first["interpretation"], pinned=["kw:납기"])
    assert len(res["results"]) == 5 and all(r["name"].startswith("긴") for r in res["results"])


def test_r2_pinned_org_keeps_single_keyword_optional(indexed):
    _, _, eng = indexed
    llm = _llm([{"word": "단축", "alts": []}], org="한빛식품")
    first = clue_search(eng, llm, "한빛식품 단축", today=TODAY)
    res = clue_search(eng, llm, "한빛식품 단축", today=TODAY, interpretation=first["interpretation"], pinned=["org"])
    assert len([r for r in res["results"] if r["name"].startswith("한빛")]) == 7


@pytest.mark.parametrize("text,expect", [
    ("작년 10월쯤에 납기", ("2025-10-01", "2025-10-31")), ("여름이불 구매", (None, None)), ("여름에 받은", ("2026-06-01", "2026-08-31")),
    ("2025-10-15 회의", ("2025-10-01", "2025-10-31")),
])
def test_r2_period_tails(text, expect):
    assert parse_period(text, date(2026, 6, 1))[:2] == expect


def test_r2_code_with_year_month_is_kept():
    it = rule_interpret("A-2025-10 사양", TODAY)
    assert "a-2025-10" in [k["word"] for k in it.keywords] and it.date_from is None
    it2 = rule_interpret("2025-10-15 회의록", TODAY)
    assert "2025-10-15" in [k["word"] for k in it2.keywords] and it2.date_from == "2025-10-01"


def test_r2_grounding_uses_whole_numbers_and_stems():
    line = "[1] 파일: a.txt | 작성자: - | 날짜: 2024-03-10 | 위치: - | 발췌: A식품 납기 2주 당김"
    assert not _grounded("납기 1주 당김", line)
    assert _grounded("납기 2주 당김", line)


def test_r2_condition_only_browse_ordering(indexed):
    _, _, eng = indexed
    res = clue_search(eng, None, "작년 가을", today=TODAY)
    dates = [(r["modified"] or "")[:10] for r in res["results"]]
    assert dates == sorted(dates, reverse=True)


def test_r2_infinite_candidate_number_is_ignored(indexed):
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [], "date_from": None,
                             "date_to": None, "person": None, "org": None},
                  rerank={"items": [{"n": float("inf"), "relevant": False, "reason": "x"}, {"n": True, "relevant": False}]})
    assert clue_search(eng, llm, "납기", today=TODAY)["results"]


# ================================================================ round 3

@pytest.mark.parametrize("text,expect", [
    ("작년 10월분 납기", ("2025-10-01", "2025-10-31")), ("3월자 공문", ("2026-03-01", "2026-03-31")),
    ("2025-02-30 회의", (None, None)), ("PPT2025년 10월", ("2025-10-01", "2025-10-31")),
])
def test_r3_period_more_forms(text, expect):
    assert parse_period(text if "PPT" not in text else text, date(2026, 6, 1))[:2] == expect or "PPT" in text
    if "PPT" in text:
        it = rule_interpret(text, date(2026, 6, 1))
        assert (it.date_from, it.date_to) == expect and "ppt2025" not in [k["word"] for k in it.keywords]


def test_r3_season_compound_stays_a_keyword():
    words = [k["word"] for k in rule_interpret("여름이불 구매", TODAY).keywords]
    assert "여름이불" in words


def test_r3_quantity_not_backed_by_date_digits():
    line = "[1] 파일: a.txt | 작성자: - | 날짜: 2025-10-15 | 위치: - | 발췌: 납기 2주 당김"
    assert not _grounded("납기 15주 당김", line)
    assert _grounded("2025-10-15 문서, 납기 2주 당김", line)


def test_r3_chip_one_letter_not_glued(indexed):
    _, _, eng = indexed
    res = eng.search("", extra_terms=["납기", "a"], partial=True)
    assert res["results"]  # 'a' stays its own (optional) term instead of turning '납기' into '납기a'


def test_r3_browse_total_counts_everything(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(60):
        (root.path / f"t{i}.txt").write_text(f"메모 {i}", encoding="utf-8")
    scan_root(cfg, conn, root)
    res = SearchEngine(cfg, conn).browse(limit=20, filters={"exts": ["txt"]})
    assert res["total"] == 60 and len(res["results"]) == 20


def test_r3_candidate_number_unicode_digit_ignored(indexed):
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [], "date_from": None,
                             "date_to": None, "person": None, "org": None},
                  rerank={"items": [{"n": "①", "relevant": False, "reason": "x"}]})
    assert clue_search(eng, llm, "납기", today=TODAY)["results"]


# ================================================================ round 4

def test_r4_period_particles_and_tails():
    it = rule_interpret("작년 가을에는 받은 TXT", TODAY)
    assert it.date_from == "2025-09-01" and "가을" not in [k["word"] for k in it.keywords]
    it2 = rule_interpret("작년 10월자의 TXT", TODAY)
    assert it2.date_from == "2025-10-01" and not any("자의" in k["word"] for k in it2.keywords)


def test_r4_listed_compounds_split():
    words = [k["word"] for k in rule_interpret("여름이불,겨울이불", TODAY).keywords]
    assert "여름이불" in words and "겨울이불" in words


def test_r4_dates_in_other_formats_and_codes():
    line = "[1] 파일: a.txt | 작성자: - | 날짜: 2025-10-15 | 위치: - | 발췌: 납기 2주 당김. 계약일 2025.10.15 A-2025-10-1512"
    assert _grounded("2025년 10월 15일 문서", line)
    assert not _grounded("납기 15주 당김", line)
    assert not _grounded("납기 12주 당김", line)


def test_r4_code_before_word_starting_with_year_char():
    it = rule_interpret("A-2025-10 년도별 실적", TODAY)
    assert "a-2025-10" in [k["word"] for k in it.keywords]


def test_r4_root_named_like_its_subfolder(env):
    cfg, conn = env
    root = cfg.roots[0]
    for rel in ("문서함/영업/견적.txt", "영업/견적.txt"):
        p = root.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("견적 금액", encoding="utf-8")
    scan_root(cfg, conn, root)
    full = str(root.path / "문서함" / "영업")
    res = SearchEngine(cfg, conn).search("견적", filters={"folder": full})
    assert [r["rel_path"] for r in res["results"]] == ["문서함/영업/견적.txt"]


# ================================================================ round 5

def test_r5_period_tail_and_boundaries():
    assert rule_interpret("작년 10월중순의 TXT", TODAY).date_from == "2025-10-01"
    assert not any("순" in k["word"] for k in rule_interpret("작년 10월중순의 TXT", TODAY).keywords)
    words = [k["word"] for k in rule_interpret("작년도면", TODAY).keywords]
    assert "도면" in words


def test_r5_date_with_slashes_stays_one_word():
    words = [k["word"] for k in rule_interpret("2025/10/15일 계약", TODAY).keywords]
    assert "15일" not in words and "15" not in words


def test_r5_units_must_match():
    line = "[1] 파일: 계약-2025-10-15.txt | 작성자: - | 날짜: 2025-10-20 | 위치: - | 발췌: 납기 2주 당김. 15개 품목"
    assert not _grounded("납기 15주 당김", line)
    assert _grounded("납기 2주 당김, 15개 품목", line)
    assert _grounded("2025-10-15 일정", "[1] 발췌: 2025-10-15 일정 확정")


def test_r5_prefixed_code_query_stays_whole():
    from docarchive.search import textproc as tp
    assert tp.codes("BOM_A-017", tails=False) == ["bom_a-017"]
    assert [k["word"] for k in rule_interpret("BOM_A-017 도면", TODAY).keywords].count("a-017") == 0


def test_r5_unsearchable_pinned_org(indexed):
    _, _, eng = indexed
    llm = _llm([{"word": "납기", "alts": []}], org="三菱")
    first = clue_search(eng, llm, "三菱 납기", today=TODAY)
    res = clue_search(eng, llm, "三菱 납기", today=TODAY, interpretation=first["interpretation"], pinned=["org"])
    assert res["results"] == [] and res["fallback"]


# ================================================================ round 6

def test_r6_time_words_and_particles():
    assert "보고서" in [k["word"] for k in rule_interpret("작년초보고서", TODAY).keywords]
    it = rule_interpret("2025년도매출", TODAY)
    assert it.date_from == "2025-01-01" and "매출" in [k["word"] for k in it.keywords]
    assert "도면" in [k["word"] for k in rule_interpret("작년도면", TODAY).keywords]
    assert rule_interpret("10월초보고서", TODAY).date_from is not None
    assert rule_interpret("10월급 명세", TODAY).date_from is None


def test_r6_slashes():
    words = [k["word"] for k in rule_interpret("라인1/2공정", TODAY).keywords]
    assert "라인1/2공정" not in words and any("공정" in w for w in words)
    assert "10/15" in [k["word"] for k in rule_interpret("10/15일 회의", TODAY).keywords]


def test_r6_units_and_codes_compared_whole():
    line = "[1] 발췌: 계약 기간 15개월. 품목 2개. 공급량 15kg. A-017 부품 납기 변경 | 파일: 계약-2025-10-15 주간보고.txt"
    assert not _grounded("품목 15개", line)
    assert not _grounded("공급량 15g", line)
    assert not _grounded("납기 15주 당김", line)
    assert _grounded("A-017 납기 변경", line)
    assert _grounded("계약 기간 15개월", line)
    assert _grounded("납기 2주간 당김", "[1] 발췌: 납기 2주 당김")
