"""S3 clue search: rule interpretation, fake-LLM interpretation/rerank, chip edits, fallback, endpoint."""
import os
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from docarchive.ingest.scanner import scan_root
from docarchive.llm.client import LLMError, parse_json_object
from docarchive.search.clue import Interpretation, clue_search, parse_period, rule_interpret
from docarchive.search.engine import SearchEngine
from docarchive.server.app import create_app

from conftest import make_docx, make_pptx

TODAY = date(2026, 12, 25)

DOCS = {
    "영업/A식품/납품 일정 변경.txt": ("A식품 요청으로 납기를 2주 당김. 물류팀 협의 완료.", "2025-10-15"),
    "영업/B상사/납품 일정.txt": ("B상사 납기 일정은 변동 없음.", "2024-03-10"),
    "총무/출장비 정산규정.txt": ("출장비는 영수증을 첨부해 청구한다.", "2025-06-01"),
    "기획/회의록 2025-10.txt": ("일정 단축 검토 회의. 생산 일정 재조정.", "2025-10-20"),
}


def _ts(d: str) -> float:
    return time.mktime(time.strptime(d, "%Y-%m-%d"))


class FakeLLM:
    enabled = True

    def __init__(self, interpret=None, rerank=None, fail=False):
        self.interpret, self.rerank, self.fail = interpret, rerank, fail
        self.calls = []

    def chat_json(self, system, user, schema, **kw):
        if "fits" in schema["properties"] and not self.fail:  # the filing check (placer.confirm_fit): it fits
            return {"fits": True, "reason": "테스트"}
        kind = "rerank" if "items" in schema["properties"] else "interpret"
        self.calls.append(kind)
        if self.fail:
            raise LLMError("연결 거부")
        out = self.rerank if kind == "rerank" else self.interpret
        if callable(out):
            return out(user)
        return out or ({"items": []} if kind == "rerank" else
                       {"keywords": [], "type": [], "date_from": None, "date_to": None, "person": None, "org": None})


@pytest.fixture
def indexed(env):
    cfg, conn = env
    root = cfg.roots[0]
    for rel, (text, d) in DOCS.items():
        p = root.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.utime(p, (_ts(d), _ts(d)))
    make_pptx(root.path / "영업" / "A식품" / "3분기 제안.pptx")
    make_docx(root.path / "총무" / "구매 지침.docx")
    scan_root(cfg, conn, root)
    return cfg, conn, SearchEngine(cfg, conn)


def names(res):
    return [r["name"] for r in res["results"]]


# ---------------------------------------------------------------- periods / rules

@pytest.mark.parametrize("text,today,expect", [
    ("작년 가을", TODAY, ("2025-09-01", "2025-11-30")),
    ("지난달", date(2026, 1, 10), ("2025-12-01", "2025-12-31")),
    ("겨울", date(2026, 2, 3), ("2025-12-01", "2026-02-28")),
    ("25년 3월", TODAY, ("2025-03-01", "2025-03-31")),
    ("2024년 하반기", TODAY, ("2024-07-01", "2024-12-31")),
    ("올해 2분기", TODAY, ("2026-04-01", "2026-06-30")),
    ("아무 날짜 없음", TODAY, (None, None)),
])
def test_parse_period(text, today, expect):
    assert parse_period(text, today)[:2] == expect


def test_rule_interpretation():
    it = rule_interpret("작년 가을쯤 김 과장이 발표한 A식품 납기 관련 PPT", TODAY)
    assert it.exts == ["pptx"] and it.person == "김" and it.date_from == "2025-09-01"
    words = [k["word"] for k in it.keywords]
    assert "납기" in words and "a식품" in words
    assert not any(w in words for w in ("작년", "가을", "ppt", "과장"))
    assert rule_interpret("영업팀장 보고서", TODAY).person is None


# ---------------------------------------------------------------- search without LLM

def test_clue_without_llm_finds_by_fragments(indexed):
    _, _, eng = indexed
    res = clue_search(eng, None, "작년 가을에 A식품 납기 당긴 거", today=TODAY)
    assert names(res)[0] == "납품 일정 변경.txt"
    assert res["interpretation"]["source"] == "rules"
    assert "fallback" not in res
    top = res["results"][0]
    assert "날짜 2025-10-15" in top["why"]


def test_soft_conditions_reorder_but_do_not_drop(indexed):
    _, _, eng = indexed
    res = clue_search(eng, None, "작년 가을 납기 일정", today=TODAY)
    n = names(res)
    assert "납품 일정.txt" in n  # 2024 doc: out of the period, still listed (soft)
    assert n.index("납품 일정 변경.txt") < n.index("납품 일정.txt")


def test_pinned_condition_becomes_filter(indexed):
    _, _, eng = indexed
    res = clue_search(eng, None, "작년 가을 납기 일정", today=TODAY, pinned=["date"])
    assert "납품 일정.txt" not in names(res) and "납품 일정 변경.txt" in names(res)


def test_removed_chip_is_ignored(indexed):
    _, _, eng = indexed
    first = clue_search(eng, None, "출장비 납기", today=TODAY)
    assert "출장비 정산규정.txt" in names(first)
    again = clue_search(eng, None, "출장비 납기", today=TODAY, interpretation=first["interpretation"],
                        removed=["kw:출장비"])
    assert "출장비 정산규정.txt" not in names(again)
    # the chip list itself still has it (UI hides removed ones), interpretation is returned unchanged
    assert any(c["key"] == "kw:출장비" for c in again["interpretation"]["chips"])


# ---------------------------------------------------------------- with (fake) LLM

def test_llm_alternatives_find_other_wording(indexed):
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": "스케줄", "alts": ["일정"]}, {"word": "당김", "alts": ["단축"]}],
                             "type": [], "date_from": "2025-10-01", "date_to": "2025-10-31", "person": None,
                             "org": None})
    res = clue_search(eng, llm, "10월쯤 스케줄 당긴 문서", today=TODAY)
    assert res["interpretation"]["source"] == "llm"
    assert {"납품 일정 변경.txt", "회의록 2025-10.txt"} <= set(names(res)[:3])
    assert res["interpretation"]["date_label"] == "2025-10-01 ~ 2025-10-31"


def test_llm_rerank_reasons_and_order(indexed):
    _, _, eng = indexed

    def rerank(user):
        # mark the first candidate irrelevant, the second relevant with a reason
        return {"items": [{"n": 1, "relevant": False, "reason": ""},
                          {"n": 2, "relevant": True, "reason": "A식품 납기 2주 당김 언급"}]}

    llm = FakeLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [], "date_from": None,
                             "date_to": None, "person": None, "org": None}, rerank=rerank)
    base = clue_search(eng, None, "납기", today=TODAY)
    res = clue_search(eng, llm, "납기", today=TODAY)
    assert names(res)[0] == names(base)[1]  # #2 promoted above the rejected #1
    assert res["results"][0]["why"].startswith("AI: A식품 납기 2주 당김 언급")
    assert names(base)[0] in names(res)  # rejected stays in the list (moved down), never dropped
    assert llm.calls == ["interpret", "rerank"]


def test_llm_failure_falls_back_to_rules(indexed):
    _, _, eng = indexed
    llm = FakeLLM(fail=True)
    res = clue_search(eng, llm, "A식품 납기", today=TODAY)
    assert res["results"] and "fallback" in res and res["interpretation"]["source"] == "rules"
    assert llm.calls == ["interpret"]  # no rerank after a failure


def test_chip_edit_does_not_reinterpret(indexed):
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": ["pptx"], "date_from": None,
                             "date_to": None, "person": None, "org": None})
    first = clue_search(eng, llm, "납기 ppt", today=TODAY)
    llm.calls.clear()
    clue_search(eng, llm, "납기 ppt", today=TODAY, interpretation=first["interpretation"], removed=["type:pptx"])
    assert "interpret" not in llm.calls


def test_llm_garbage_is_sanitized(indexed):
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": '-"납기"', "alts": ["", 3, "일정"]}, "bad", {"x": 1}],
                             "type": ["exe", "pdf"], "date_from": "2025-13-40", "date_to": "어제",
                             "person": {"x": 1}, "org": "A" * 300})
    res = clue_search(eng, llm, "납기", today=TODAY)
    it = res["interpretation"]
    assert it["keywords"][0] == {"word": "납기", "alts": ["일정"]}
    assert it["exts"] == ["pdf"] and it["date_from"] is None and it["person"] is None
    assert len(it["org"]) <= 40


def test_interpretation_from_browser_is_validated():
    it = Interpretation.from_dict({"keywords": [{"word": "a", "alts": "x"}, None], "exts": "pdf",
                                   "date_from": "nope", "person": 5, "source": "evil"})
    assert it.keywords == [{"word": "a", "alts": []}] and it.exts == [] and it.date_from is None
    assert it.person is None and it.source == "rules"


def test_parse_json_object_tolerates_wrapping():
    assert parse_json_object('<think>x</think>```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(LLMError):
        parse_json_object("no json here")


# ---------------------------------------------------------------- endpoint

def test_clue_endpoint(indexed):
    cfg, _, _ = indexed
    app = create_app(cfg, token="T", llm=FakeLLM(fail=True))
    c = TestClient(app)
    c.headers.update({"X-Token": "T"})
    r = c.post("/api/clue", json={"q": "A식품 납기 당긴 거", "filters": {"exts": "txt"}})
    assert r.status_code == 200
    body = r.json()
    assert body["results"][0]["name"] == "납품 일정 변경.txt" and body["fallback"]
    assert all(x["ext"] == ".txt" for x in body["results"])
    assert c.post("/api/clue", json={"q": "  "}).status_code == 400
    assert TestClient(app).post("/api/clue", json={"q": "x"}).status_code == 403  # token required


def test_llm_client_request_and_errors(monkeypatch):
    import httpx
    from docarchive.config import LLMConfig
    from docarchive.llm.client import LLMClient
    sent = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": '{"ok": true}'}}]}

    def post(url, json, headers, timeout, trust_env=True):
        sent.update(url=url, body=json, timeout=timeout, trust_env=trust_env)
        return Resp()

    monkeypatch.setattr(httpx, "post", post)
    cli = LLMClient(LLMConfig(enabled=True, base_url="http://127.0.0.1:8081/v1/", timeout=7))
    assert cli.chat_json("s", "u", {"type": "object"}) == {"ok": True}
    assert sent["url"] == "http://127.0.0.1:8081/v1/chat/completions" and sent["timeout"] == 7
    assert sent["trust_env"] is False  # a company proxy must not sit between us and the local server
    assert sent["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["body"]["response_format"]["type"] == "json_schema" and sent["body"]["temperature"] == 0

    def refuse(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refuse)
    with pytest.raises(LLMError):
        cli.chat_json("s", "u", {})
    with pytest.raises(LLMError):
        LLMClient(LLMConfig(enabled=False)).chat_json("s", "u", {})


def test_results_first_then_the_ai_check(indexed):
    """The screen asks twice: the AI's reading of the clue with results (no re-ranking), then the check with that
    reading (no second reading): a person sees results after one AI answer, not two."""
    _, _, eng = indexed
    llm = FakeLLM(interpret={"keywords": [{"word": "납기", "alts": []}], "type": [], "date_from": None,
                             "date_to": None, "person": None, "org": None},
                  rerank=lambda user: {"items": [{"n": 1, "relevant": True, "reason": "납기 언급"}]})
    first = clue_search(eng, llm, "납기", today=TODAY, rerank=False)
    assert llm.calls == ["interpret"] and first["results"] and first["interpretation"]["source"] == "llm"
    llm.calls.clear()
    checked = clue_search(eng, llm, "납기", today=TODAY, interpretation=first["interpretation"])
    assert llm.calls == ["rerank"] and checked["results"][0]["why"].startswith("AI: 납기 언급")
