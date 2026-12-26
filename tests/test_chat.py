"""AI와 대화: the AI reads the message, the program acts; saving a rule and moving wait for 적용."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docarchive.chat import numbers_in
from docarchive.config import Config, LLMConfig, OrganizeConfig, Policy, Root
from docarchive.db import connect
from docarchive.ingest.scanner import scan_root
from docarchive.llm.client import LLMError
from docarchive.organize.meta import save_meta
from docarchive.server.app import create_app


class Router:
    """A fake AI: the route for each message (by its last line), a summary; anything else 'does not answer'."""
    enabled = True

    def __init__(self, routes: dict):
        self.routes, self.seen = routes, []

    def chat_json(self, system, user, schema, **kw):
        props = schema["properties"]
        if "intent" in props:
            msg = user.rsplit("사용자: ", 1)[-1]
            self.seen.append(user)
            r = {"intent": "other", "query": "", "refs": [], "folder": "", "rule": "", "reply": ""}
            return r | self.routes.get(msg, {})
        if "lines" in props:
            self.seen.append(user)
            return {"lines": ["풍력발전기 시제품을 만들었다", "학회에서 발표했다"]}
        if "answer" in props:
            self.seen.append(user)
            if "2차 제작" in user:
                n = next(i for i in range(1, 9) if f"[{i}] 풍력발전기 실적.txt" in user)
                return {"found": True, "answer": "시제품은 2 차까지 만들었습니다.", "sources": [n]}
            return {"found": False, "answer": "제공된 문서에는 그런 내용이 없습니다.", "sources": []}
        raise LLMError("no")  # clue interpretation / re-ranking: rules only


class Ing:
    def __init__(self):
        self.status, self.poked = {"classify": {"current": None}, "inbox": {}}, 0
        import threading
        self.lock = threading.Lock()
        self.paused = threading.Event()

    def rejudge_soon(self):
        self.poked += 1


@pytest.fixture
def app(tmp_path):
    old, new = tmp_path / "기존", tmp_path / "문서함"
    for d in (old / "연구", new / "분류대기", tmp_path / "입력"):
        d.mkdir(parents=True)
    (old / "연구" / "풍력발전기 실적.txt").write_text("풍력발전기 시제품 2차 제작 완료, 학회 발표 1건", encoding="utf-8")
    (old / "연구" / "풍력발전기 계획.txt").write_text("풍력발전기 보행 보조 제어 연구 계획", encoding="utf-8")
    (new / "분류대기" / "도서관 공고.txt").write_text("청년 매입도서관 입주자 모집 공고", encoding="utf-8")
    cfg = Config(app_dir=tmp_path / "data", vault=tmp_path / "vault",
                 roots=[Root("문서함", new, "target"), Root("기존", old, "link")], inbox=tmp_path / "입력",
                 inbox_target_root="문서함", stable_seconds=0, convert_isolated=False,
                 llm=LLMConfig(enabled=True), policy=Policy(), organize=OrganizeConfig(enabled=True))
    cfg.app_dir.mkdir()
    conn = connect(cfg.db_path)
    for r in cfg.roots:
        scan_root(cfg, conn, r)
    from docarchive.organize.classes import set_class
    for rel in ("연구/풍력발전기 실적.txt", "연구/풍력발전기 계획.txt"):
        doc = conn.execute("SELECT doc_id FROM documents WHERE rel_path=?", (rel,)).fetchone()[0]
        save_meta(conn, doc, {"topic": "풍력발전기", "summary": rel + " 요약", "source": "llm"})
        set_class(cfg, conn, doc, "연구", source="group", batch="group-t")
    routes = {
        "풍력발전기 자료 찾아줘": {"intent": "search", "query": "풍력발전기"},
        "1번 요약해줘": {"intent": "summary", "refs": [1]},
        "5번 요약해줘": {"intent": "summary", "refs": [5]},
        "연구 폴더에 뭐가 있어?": {"intent": "summary"},  # a small model that leaves folder empty
        "공고문은 주거 폴더로 옮겨줘": {"intent": "move", "query": "도서관 공고", "folder": "주거"},
        "견학 문서는 지원서 폴더로 모아줘": {"intent": "guide", "rule": "견학 관련 문서는 지원서 폴더로 분류한다."},
        "분류 얼마나 됐어?": {"intent": "status", "reply": "100개 다 됐어요"},  # the AI's numbers are not used
        "안녕": {"intent": "other", "reply": "안녕하세요."},
        # a small model read a complaint as 'move it into 연구' (the test PC): the program makes it a take-out
        "풍력발전기 실적은 연구 내용이 아닌데 왜 거기 넣었어? 재분류해라": {"intent": "move", "query": "풍력발전기 실적", "folder": "연구"},
        "연구 폴더 문서가 잘못 들어갔어, 빼줘": {"intent": "unfile", "folder": "연구"},
        "1번 빼줘": {"intent": "unfile", "refs": [1]},
        "연구 아니야, 주거 폴더로 옮겨줘": {"intent": "move", "query": "도서관 공고", "folder": "주거"},
        "풍력발전기 시제품은 몇 차까지 만들었어?": {"intent": "ask", "query": "풍력발전기 시제품"},
        "1번 문서에 발표가 몇 건이야?": {"intent": "ask", "query": "발표"},
        "도서관 보증금은 얼마야?": {"intent": "ask", "query": "도서관 보증금"},
        "우주선 연료는 뭐야?": {"intent": "ask", "query": "우주선 연료"},
    }
    ing = Ing()
    a = create_app(cfg, ing, token="T", llm=Router(routes))
    c = TestClient(a)
    c.headers.update({"X-Token": "T"})
    return cfg, conn, c, ing


def test_numbers_are_read_by_the_program():
    assert numbers_in("2번 문서를 옮겨줘") == [2]
    assert numbers_in("첫 번째랑 3 번 요약") == [3, 1]
    assert numbers_in("이번 달 자료") == []


def test_search_then_summary_by_number_and_folder(app):
    cfg, conn, c, _ = app
    r = c.post("/api/chat", json={"message": "풍력발전기 자료 찾아줘"}).json()
    assert r["intent"] == "search" and len(r["docs"]) == 2 and r["docs"][0]["where"] == "연구"
    shown = [d["doc_id"] for d in r["docs"]]
    r = c.post("/api/chat", json={"message": "1번 요약해줘", "shown": shown}).json()
    assert r["intent"] == "summary" and "- 풍력발전기 시제품을 만들었다" in r["reply"] and r["docs"][0]["doc_id"] == shown[0]
    r = c.post("/api/chat", json={"message": "5번 요약해줘", "shown": shown}).json()
    assert "5번 문서가 목록에 없습니다" in r["reply"]  # never another document instead
    r = c.post("/api/chat", json={"message": "연구 폴더에 뭐가 있어?", "shown": shown}).json()
    assert "'연구' 폴더에 문서 2개" in r["reply"] and len(r["docs"]) == 2


def test_move_waits_for_apply_and_is_learned(app):
    cfg, conn, c, ing = app
    r = c.post("/api/chat", json={"message": "공고문은 주거 폴더로 옮겨줘"}).json()
    prop = r["proposal"]
    assert prop["kind"] == "move" and prop["folder"] == "주거" and prop["new"] and "새 폴더" in r["reply"]
    doc = prop["doc_ids"][0]
    assert conn.execute("SELECT class_dir FROM documents WHERE doc_id=?", (doc,)).fetchone()[0] is None  # not yet
    out = c.post("/api/chat/apply", json={"proposal": prop}).json()
    assert "옮겼습니다" in out["reply"] and out["batch"].startswith("user-")
    row = conn.execute("SELECT class_dir, class_source, rel_path FROM documents WHERE doc_id=?", (doc,)).fetchone()
    assert row["class_dir"] == "주거" and row["class_source"] == "user"
    assert (cfg.root("문서함").path / "주거" / "도서관 공고.txt").exists()  # an inbox-side original follows
    assert conn.execute("SELECT COUNT(*) FROM examples WHERE folder='주거'").fetchone()[0] == 1
    assert ing.poked == 1
    # undone from 분류 기록 like any other filing
    assert c.post(f"/api/organize/batches/{out['batch']}/undo").status_code == 200
    assert (cfg.root("문서함").path / "분류대기" / "도서관 공고.txt").exists()


def test_guide_saved_on_apply_listed_and_removed(app):
    cfg, conn, c, ing = app
    r = c.post("/api/chat", json={"message": "견학 문서는 지원서 폴더로 모아줘"}).json()
    assert r["proposal"] == {"kind": "guide", "text": "견학 관련 문서는 지원서 폴더로 분류한다."}
    assert c.get("/api/guidance").json()["items"] == []
    c.post("/api/chat/apply", json={"proposal": r["proposal"]})
    items = c.get("/api/guidance").json()["items"]
    assert [g["text"] for g in items] == ["견학 관련 문서는 지원서 폴더로 분류한다."] and ing.poked == 1
    from docarchive.organize.placer import guidance
    assert guidance(conn) == ["견학 관련 문서는 지원서 폴더로 분류한다."]  # what the AI reads when filing
    assert c.post(f"/api/guidance/{items[0]['id']}/delete").json()["ok"] and ing.poked == 2
    assert c.get("/api/guidance").json()["items"] == [] and guidance(conn) == []
    assert c.post("/api/guidance/999/delete").status_code == 404


def test_status_is_counted_by_the_program_and_other_is_answered_plainly(app):
    cfg, conn, c, _ = app
    r = c.post("/api/chat", json={"message": "분류 얼마나 됐어?"}).json()
    assert "보관한 문서 3개 가운데 2개" in r["reply"] and "연구(2)" in r["reply"] and "100개" not in r["reply"]
    r = c.post("/api/chat", json={"message": "안녕"}).json()
    assert r["reply"] == "안녕하세요."  # no list of example sentences under it


def test_without_ai_the_words_are_searched(app):
    cfg, conn, c, _ = app
    c.app.state.llm.enabled = False
    import docarchive.organize.api  # noqa: F401  (routes read the same llm object)
    r = c.post("/api/chat", json={"message": "풍력발전기"}).json()
    assert "AI가 꺼져 있어" in r["reply"] and len(r["docs"]) == 2
    assert c.post("/api/chat", json={"message": "  "}).status_code == 400


def test_rejudge_runs_when_the_basis_changes_not_on_a_timer(tmp_path, monkeypatch):
    """분류대기 is judged again when folders/guidance/examples change or items wait for an AI that did not answer."""
    from docarchive.ingest.service import Ingestor
    cfg = Config(app_dir=tmp_path / "data", vault=tmp_path / "vault", roots=[Root("문서함", tmp_path / "문서함", "target")],
                 inbox=tmp_path / "입력", inbox_target_root="문서함", llm=LLMConfig(enabled=True), policy=Policy(),
                 organize=OrganizeConfig(enabled=True))
    for d in (cfg.app_dir, tmp_path / "문서함", tmp_path / "입력"):
        d.mkdir()
    conn = connect(cfg.db_path)
    conn.execute("INSERT INTO review(ts, kind, path, reason, payload, resolved) VALUES ('t','classify','x','비슷한 문서가 아직 없음','{}',0)")
    calls = []
    monkeypatch.setattr("docarchive.ingest.service.ai_alive", lambda cfg: True)
    monkeypatch.setattr("docarchive.organize.pending.rejudge",
                        lambda *a, **k: calls.append(k.get("after")) or {"moved": 0, "still": 1, "gone": 0,
                                                                          "ai_failed": False, "last_id": 1, "more": False})
    ing = Ingestor(cfg, lambda *a: None, use_watcher=False, scan_on_start=False)
    ing._rejudge_round(conn)
    ing._rejudge_round(conn)
    assert calls == [0]  # judged once on this basis
    conn.execute("INSERT INTO guidance(ts, text, active) VALUES ('t', '기준', 1)")
    ing._rejudge_round(conn)
    assert calls == [0, 0]  # a new rule: again
    ing._rejudge_round(conn)
    ing.rejudge_soon()
    ing._rejudge_round(conn)
    assert calls == [0, 0, 0]  # asked from the screen
    conn.execute("UPDATE review SET reason='AI 응답이 없고 비슷한 문서도 아직 없음'")
    ing._rejudge_round(conn)
    assert len(calls) == 4  # waits for the AI: tried while the AI answers


def test_odd_ai_answers_do_not_break_the_chat(app):
    cfg, conn, c, _ = app
    c.app.state.llm.routes["이상한 답"] = {"intent": "move", "refs": 3, "query": 7, "folder": None}
    r = c.post("/api/chat", json={"message": "이상한 답"})
    assert r.status_code == 200 and r.json()["proposal"] is None


def test_a_move_applies_only_to_documents_still_where_they_were(app):
    cfg, conn, c, _ = app
    prop = c.post("/api/chat", json={"message": "공고문은 주거 폴더로 옮겨줘"}).json()["proposal"]
    doc = prop["doc_ids"][0]
    from docarchive.organize.classes import set_class
    set_class(cfg, conn, doc, "생활", source="user", batch="user-x")  # filed elsewhere meanwhile (Obsidian move)
    out = c.post("/api/chat/apply", json={"proposal": prop}).json()
    assert "건너뛰었습니다" in out["reply"] and out["batch"] is None
    assert conn.execute("SELECT class_dir FROM documents WHERE doc_id=?", (doc,)).fetchone()[0] == "생활"
    prop = c.post("/api/chat", json={"message": "공고문은 주거 폴더로 옮겨줘"}).json()["proposal"]
    assert c.post("/api/chat/apply", json={"proposal": prop}).json()["batch"]
    again = c.post("/api/chat/apply", json={"proposal": prop}).json()  # the same button twice
    assert again["batch"] is None and "건너뛰었습니다" in again["reply"]


def test_status_counts_review_without_classify_and_switches_survive_restart(app):
    from docarchive.server.control import Control
    cfg, conn, c, ing = app
    conn.execute("INSERT INTO review(ts, kind, path, reason, payload, resolved) VALUES ('t','classify','x','r','{}',0)")
    assert c.get("/api/status").json()["open_review"] == 0
    import threading

    class Ing2:
        paused = threading.Event()
    i2 = Ing2()
    ctl = Control(cfg, i2)
    ctl.set_auto(False)
    i3 = Ing2()
    i3.paused = threading.Event()
    Control(cfg, i3)  # a restart: 자동 정리 stays off
    assert i3.paused.is_set()
    ctl.set_auto(True)
    i4 = Ing2()
    i4.paused = threading.Event()
    Control(cfg, i4)
    assert not i4.paused.is_set()


def test_a_complaint_is_a_take_out_and_the_ai_does_not_put_it_back(app):
    from docarchive.ingest.pipeline import result_from_db
    from docarchive.organize.placer import place
    from test_classes import Brain
    cfg, conn, c, ing = app
    r = c.post("/api/chat", json={"message": "풍력발전기 실적은 연구 내용이 아닌데 왜 거기 넣었어? 재분류해라"}).json()
    prop = r["proposal"]
    assert r["intent"] == "unfile" and prop["kind"] == "unfile" and len(prop["doc_ids"]) == 1
    assert "풍력발전기 실적.txt (지금: 연구)" in r["reply"]  # only the named one, and where it is now
    doc = prop["doc_ids"][0]
    out = c.post("/api/chat/apply", json={"proposal": prop}).json()
    assert out["moved"] == 1 and "뺐습니다" in out["reply"] and ing.poked == 1
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc,)).fetchone()
    assert row["class_dir"] is None and row["note_path"] == "기존/연구/풍력발전기 실적 (txt).md"  # back by its original
    assert conn.execute("SELECT folder FROM refusals WHERE doc_id=?", (doc,)).fetchone()[0] == "연구"
    # judged again, the AI picks 연구 again: not filed there
    brain = Brain({"풍력발전기 실적.txt": ("풍력발전기", "연구", 0.95)})
    p = place(cfg, conn, brain, cfg.root("기존").path / row["rel_path"], result_from_db(conn, row))
    assert p.rel_dir is None and "아니라고 함" in p.reason
    # undone: no longer refused
    assert c.post(f"/api/organize/batches/{out['batch']}/undo").json()["back"] == 1
    assert conn.execute("SELECT COUNT(*) FROM refusals WHERE doc_id=?", (doc,)).fetchone()[0] == 0


def test_take_out_by_folder_then_number_and_a_real_move_stays_a_move(app):
    cfg, conn, c, _ = app
    r = c.post("/api/chat", json={"message": "연구 폴더 문서가 잘못 들어갔어, 빼줘"}).json()
    assert r["proposal"] is None and len(r["docs"]) == 2 and "번호로 알려 주세요" in r["reply"]
    shown = [d["doc_id"] for d in r["docs"]]
    r = c.post("/api/chat", json={"message": "1번 빼줘", "shown": shown}).json()
    assert r["proposal"]["kind"] == "unfile" and r["proposal"]["doc_ids"] == [shown[0]]
    r = c.post("/api/chat", json={"message": "연구 아니야, 주거 폴더로 옮겨줘"}).json()
    assert r["proposal"]["kind"] == "move" and r["proposal"]["folder"] == "주거"  # it says where to: a move
    assert "(지금: 분류 전" in r["reply"]


def test_screen_font_home_folders_and_examples(app):
    cfg, conn, c, _ = app
    r = c.get("/fonts/PretendardVariable.woff2")  # shipped with the app: the screen looks the same offline
    assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and r.content[:4] == b"wOF2"
    assert c.get("/fonts/OFL-Pretendard.txt").status_code == 404 and c.get("/fonts/..%2Fconfig.toml").status_code == 404
    assert c.get("/api/folders").json()["folders"] == [{"name": "연구", "n": 2}]
    assert "연구 폴더의 1번 문서는 잘못 들어갔어, 빼줘" in c.get("/api/guidance").json()["examples"]
    html = c.get("/").text
    assert 'id="home"' in html and 'id="nav-pending"' in html and "/fonts/PretendardVariable.woff2" in html


def test_a_background_ai_call_waits_while_the_screen_is_asking(monkeypatch):
    """Search and chat go first: classification does not start a new AI call while a person waits for one."""
    import threading
    import time

    import httpx

    from docarchive.config import LLMConfig
    from docarchive.llm import client as client_mod

    order, release = [], threading.Event()

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "{}"}}]}

    def post(url, json, **kw):
        who = json["messages"][0]["content"]
        order.append(who + " start")
        if who == "screen":
            release.wait(5)
        order.append(who + " end")
        return R()

    monkeypatch.setattr(httpx, "post", post)
    cfg = LLMConfig(enabled=True)
    screen = threading.Thread(target=lambda: client_mod.LLMClient(cfg, screen=True).chat_json("screen", "u", {}))
    screen.start()
    while "screen start" not in order:
        time.sleep(0.01)
    back = threading.Thread(target=lambda: client_mod.LLMClient(cfg).chat_json("background", "u", {}))
    back.start()
    time.sleep(0.3)
    assert "background start" not in order  # it waits
    release.set()
    screen.join(5)
    back.join(5)
    assert order == ["screen start", "screen end", "background start", "background end"]


def test_a_question_is_answered_from_the_documents_text(app):
    """The AI reads the parts of the documents that match and answers from them, naming the document it used."""
    cfg, conn, c, _ = app
    r = c.post("/api/chat", json={"message": "풍력발전기 시제품은 몇 차까지 만들었어?"}).json()
    assert r["intent"] == "ask" and r["reply"].startswith("시제품은 2차까지 만들었습니다.")
    assert "근거: 풍력발전기 실적.txt" in r["reply"] and [d["name"] for d in r["docs"]] == ["풍력발전기 실적.txt"]
    router = c.app.state.llm
    assert "풍력발전기 시제품 2차 제작 완료" in router.seen[-1] and router.seen[-1].endswith("질문: 풍력발전기 시제품은 몇 차까지 만들었어?")


def test_a_question_about_a_listed_document_reads_that_one(app):
    cfg, conn, c, _ = app
    shown = [d["doc_id"] for d in c.post("/api/chat", json={"message": "풍력발전기 자료 찾아줘"}).json()["docs"]]
    first = conn.execute("SELECT rel_path FROM documents WHERE doc_id=?", (shown[0],)).fetchone()[0]
    c.post("/api/chat", json={"message": "1번 문서에 발표가 몇 건이야?", "shown": shown})
    asked = c.app.state.llm.seen[-1]
    assert f"[1] {Path(first).name}" in asked and "[2]" not in asked  # only the document pointed at


def test_no_answer_in_the_documents_is_said_plainly(app):
    cfg, conn, c, _ = app
    r = c.post("/api/chat", json={"message": "도서관 보증금은 얼마야?"}).json()
    assert "답을 찾지 못했습니다" in r["reply"] and r["docs"]  # the documents it read are still shown
    r = c.post("/api/chat", json={"message": "우주선 연료는 뭐야?"}).json()
    assert "문서를 찾지 못했습니다" in r["reply"] and r["docs"] == []


def test_questions_about_the_program_are_answered_from_its_settings(app):
    """Which AI, where the files are: the program says it (a 4B model answered 'I am not an AI model' and
    'the program does not keep the originals' paths')."""
    cfg, conn, c, _ = app
    cfg.llm.model_path = "C:/DocArchive/llm/Qwen3.5-9B-IQ4_XS.gguf"
    r = c.post("/api/chat", json={"message": "너는 지금 9B 모델이야?"}).json()
    assert "Qwen3.5-9B-IQ4_XS" in r["reply"]
    r = c.post("/api/chat", json={"message": "지금 원본 파일들 어디 경로에 있니"}).json()
    assert str(cfg.root("문서함").path) in r["reply"] and str(cfg.root("기존").path) in r["reply"]
    assert str(cfg.inbox) in r["reply"] and str(cfg.vault) in r["reply"]
    shown = [d["doc_id"] for d in c.post("/api/chat", json={"message": "풍력발전기 자료 찾아줘"}).json()["docs"]]
    r = c.post("/api/chat", json={"message": "1번 원본은 어디에 있어?", "shown": shown}).json()
    row = conn.execute("SELECT rel_path FROM documents WHERE doc_id=?", (shown[0],)).fetchone()
    assert str(cfg.root("기존").path / row[0]) in r["reply"]


def test_the_previous_message_goes_to_the_ai_and_plural_summaries_cover_each(app):
    cfg, conn, c, _ = app
    c.post("/api/chat", json={"message": "가팀 쪽 말이야", "prev": "분기실적들을 요약하면?"})
    assert "직전 사용자 말: 분기실적들을 요약하면?" in c.app.state.llm.seen[-1]
    c.app.state.llm.routes["풍력발전기 문서들 요약해줘"] = {"intent": "summary", "query": "풍력발전기"}
    r = c.post("/api/chat", json={"message": "풍력발전기 문서들 요약해줘"}).json()
    assert "풍력발전기 실적.txt" in r["reply"] and "풍력발전기 계획.txt" in r["reply"] and len(r["docs"]) == 2


def test_what_is_in_the_archive_is_an_overview_not_a_document_to_find(app):
    """'보관돼 있는 문서에 어떤 내용이 있어?' read as a summary of a document named so answered 'not found'."""
    cfg, conn, c, _ = app
    c.app.state.llm.routes["보관돼있는 문서에 어떤 내용이 있어?"] = {"intent": "summary", "query": "보관돼있는 문서"}
    r = c.post("/api/chat", json={"message": "보관돼있는 문서에 어떤 내용이 있어?"}).json()
    assert r["intent"] == "overview" and r["reply"].startswith("보관한 문서는 3개입니다(TXT 3).")
    assert "분류 폴더 1개: 연구(2)" in r["reply"] and "- 풍력발전기 시제품을 만들었다" in r["reply"]
    asked = c.app.state.llm.seen[-1]  # the AI read the list of documents with their summaries
    assert asked.startswith("문서 목록:") and "- 풍력발전기 실적.txt: 연구/풍력발전기 실적.txt 요약" in asked
