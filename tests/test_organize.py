"""S4 AI organizer: metadata, rules, plan/execute/undo, placer, 분류대기, project notes, API."""
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docarchive.ingest import inbox as inbox_mod
from docarchive.ingest.inbox import process_inbox
from docarchive.ingest.scanner import scan_root
from docarchive.organize import meta as meta_mod
from docarchive.organize import pending as pending_mod
from docarchive.organize import plan as plan_mod
from docarchive.organize import projects as projects_mod
from docarchive.organize import rules as rules_mod
from docarchive.organize.placer import make_placer, place
from docarchive.paths import sha256_file
from docarchive.server.app import create_app
from docarchive.vault.notes import read_frontmatter

from test_clue import FakeLLM


def _write(root, rel, text):
    p = root.path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _doc(conn, rel):
    return conn.execute("SELECT * FROM documents WHERE rel_path=?", (rel,)).fetchone()


# ---------------------------------------------------------------- rules / meta

def test_rules_validation():
    ok = rules_mod.validate({"rules": [{"name": "a", "when": {"customer": "*", "doc_type": ["제안서"], "ext": "pptx"},
                                        "target": "영업\\{customer}/{year}/"}]})
    assert ok["rules"][0]["target"] == "영업/{customer}/{year}" and ok["rules"][0]["when"]["ext"] == [".pptx"]
    for bad in ({"rules": []}, {"rules": [{"when": {}, "target": "/abs"}]}, {"rules": [{"when": {}, "target": "../x"}]},
                {"rules": [{"when": {}, "target": "C:/x"}]}, {"rules": [{"when": {}, "target": "{who}"}]},
                {"rules": [{"when": {"doc_type": ["편지"]}, "target": "x"}]}, {"rules": [{"when": {"color": "red"}, "target": "x"}]},
                "not json"):
        with pytest.raises(rules_mod.RuleError):
            rules_mod.validate(bad)


def test_target_for_skips_rules_with_empty_placeholders():
    rs = rules_mod.validate({"rules": [
        {"name": "프로젝트", "when": {"project": "*"}, "target": "프로젝트/{project}"},
        {"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}/{year}"}]})
    assert rules_mod.target_for(rs, "a/b.pptx", ".pptx", {"customer": "A식품", "year": "2025"}) == ("영업/A식품/2025", "고객")
    assert rules_mod.target_for(rs, "a/b.pptx", ".pptx", {"customer": "A식품"}) is None  # year missing
    assert rules_mod.target_for(rs, "a/b.pptx", ".pptx", {"project": "X|Y"}) == ("프로젝트/X_Y", "프로젝트")


def test_rule_meta_from_path_and_name():
    d = {"rel_path": "영업/A식품/2025_납품/A식품_제안서.pptx", "name": "A식품_제안서.pptx", "title": None,
         "date": "2025-10-02", "text": ""}
    m = meta_mod.rule_meta(d)
    assert (m["customer"], m["doc_type"], m["year"]) == ("A식품", "제안서", "2025")


def test_llm_meta_reuses_known_names_and_falls_back():
    d = {"rel_path": "x/견적.docx", "name": "견적.docx", "title": "견적", "date": "", "text": "에이식품 견적"}
    llm = FakeLLM(interpret=lambda u: {"customer": "A식품", "project": "A식품 2025 납품", "doc_type": "견적서",
                                       "confidence": 0.8})
    m, failed = meta_mod.infer_meta(llm, d, {"customers": ["A식품"], "projects": []})
    assert not failed and m["source"] == "llm" and m["customer"] == "A식품" and m["doc_type"] == "견적서"
    m2, failed2 = meta_mod.infer_meta(FakeLLM(fail=True), d, {"customers": [], "projects": []})
    assert failed2 and m2["source"] == "rules"


# ---------------------------------------------------------------- plan / execute / undo

@pytest.fixture
def library(env):
    cfg, conn = env
    root = cfg.roots[0]
    files = {"받은자료/A식품 제안서.txt": ("A식품", "제안서"), "받은자료/A식품 견적서.txt": ("A식품", "견적서"),
             "받은자료/B상사 제안서.txt": ("B상사", "제안서"), "받은자료/회의록.txt": (None, "회의록"),
             "다른곳/A식품 제안서.txt": ("A식품", "제안서")}
    for rel, (cust, kind) in files.items():
        _write(root, rel, f"{cust or '내부'} {kind} 본문 {rel}")
    scan_root(cfg, conn, root)
    for rel, (cust, kind) in files.items():
        meta_mod.save_meta(conn, _doc(conn, rel)["doc_id"],
                           {"customer": cust, "doc_type": kind, "year": "2025", "source": "rules", "confidence": 0.7})
    return cfg, conn, root


RULES = {"rules": [{"name": "고객사 문서", "when": {"customer": "*", "doc_type": ["제안서", "견적서"]},
                    "target": "영업/{customer}/{year}"}]}


def test_plan_needs_approval_then_moves_and_undo_restores(library):
    cfg, conn, root = library
    v = rules_mod.save(conn, "고객사별로", RULES)
    plan = plan_mod.make_plan(cfg, conn, v)
    dsts = sorted(i["dst_rel"] for i in plan["items"])  # the 분류 folder each document is filed under
    assert dsts == ["영업/A식품/2025"] * 3 + ["영업/B상사/2025"]
    with pytest.raises(PermissionError):
        plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    rules_mod.approve(conn, v)
    before = {p.relative_to(root.path).as_posix(): sha256_file(p) for p in root.path.rglob("*.txt")}
    chosen = [i["id"] for i in plan["items"] if "B상사" not in i["dst_rel"]]
    out = plan_mod.execute(cfg, conn, plan["plan_id"], chosen)
    assert (out["done"], out["skipped"], out["failed"]) == (3, 0, 0)
    assert (root.path / "영업/A식품/2025/A식품 견적서.txt").exists() and (root.path / "받은자료/B상사 제안서.txt").exists()
    assert {p.name for p in (root.path / "영업/A식품/2025").iterdir()} == {
        "A식품 견적서.txt", "A식품 제안서.txt", "A식품 제안서 (2).txt"}  # two same names: the second is numbered
    assert not (root.path / "다른곳").exists()  # emptied folder pruned
    row = _doc(conn, "영업/A식품/2025/A식품 견적서.txt")
    assert row is not None and (cfg.vault / row["note_path"]).exists()
    assert read_frontmatter(cfg.vault / row["note_path"])["source_rel"] == "영업/A식품/2025/A식품 견적서.txt"
    assert scan_root(cfg, conn, root).missing == 0
    back = plan_mod.undo(cfg, conn, out["batch_id"])
    assert back["back"] == 3
    after = {p.relative_to(root.path).as_posix(): sha256_file(p) for p in root.path.rglob("*.txt")}
    assert after == before
    st = scan_root(cfg, conn, root)
    assert st.missing == 0 and st.created == 0


def test_execute_skips_locked_files(library, monkeypatch):
    cfg, conn, root = library
    v = rules_mod.save(conn, "", RULES)
    rules_mod.approve(conn, v)
    plan = plan_mod.make_plan(cfg, conn, v)
    from docarchive.organize import moving
    real = moving.safe_move

    def locked(src, dst, *a, **k):
        if "견적서" in src.name:
            raise PermissionError("open in Word")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(moving, "safe_move", locked)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    assert out["skipped"] == 1 and out["done"] == 3
    assert (root.path / "받은자료/A식품 견적서.txt").exists()
    assert conn.execute("SELECT COUNT(*) FROM moves WHERE state='failed'").fetchone()[0] == 1


def test_execute_skips_items_moved_since_the_plan(library):
    cfg, conn, root = library
    v = rules_mod.save(conn, "", RULES)
    rules_mod.approve(conn, v)
    plan = plan_mod.make_plan(cfg, conn, v)
    os.rename(root.path / "받은자료/B상사 제안서.txt", root.path / "받은자료/B상사 제안서-최종.txt")
    scan_root(cfg, conn, root)
    # renamed in the same folder: still the same 분류, so it is filed (under its new name)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    assert out["done"] == 4 and (root.path / "영업/B상사/2025/B상사 제안서-최종.txt").exists()
    # filed elsewhere since the plan (by hand in Explorer): skipped
    v2 = rules_mod.save(conn, "", RULES)
    rules_mod.approve(conn, v2)
    p2 = plan_mod.make_plan(cfg, conn, v2)
    assert p2["items"] == []  # already filed as the rules say


# ---------------------------------------------------------------- placer

def _result(text, title=None):
    from docarchive.convert.model import ConvertResult, Section
    return ConvertResult(converter="txt", sections=[Section(md=text)], title=title)


def _archive(cfg, conn, root, n=4):
    for i in range(n):
        _write(root, f"영업/A식품/2025_납품/납품 일정 {i}.txt", f"A식품 납품 일정 조율 회의 {i} 물류 납기")
    _write(root, "총무/규정/출장비.txt", "출장비 정산 규정")
    scan_root(cfg, conn, root)


def test_approved_rules_no_longer_file_documents(env):
    cfg, conn = env
    root = cfg.roots[0]
    v = rules_mod.save(conn, "", {"rules": [{"name": "견적", "when": {"doc_type": ["견적서"]}, "target": "견적/{year}"}]})
    rules_mod.approve(conn, v)
    src = cfg.inbox / "2025 A식품 견적서.txt"
    src.write_text("견적", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("견적 금액"))
    assert p.rel_dir is None and "정리 기준" not in p.reason  # approved rules no longer file: the AI reads 분류 기준


def test_placer_vote_without_llm(env):
    cfg, conn = env
    root = cfg.roots[0]
    _archive(cfg, conn, root)
    src = cfg.inbox / "새 일정.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("A식품 납품 일정 변경 물류 납기"))
    assert p.rel_dir is None and p.suggested_dir == "영업/A식품/2025_납품"  # without AI: suggested, not moved
    other = cfg.inbox / "관측.txt"
    other.write_text("x", encoding="utf-8")
    p2 = place(cfg, conn, None, other, _result("전혀 관계없는 우주 망원경 관측 기록"))
    assert p2.rel_dir is None


def test_placer_llm_choice_and_low_confidence(env):
    cfg, conn = env
    root = cfg.roots[0]
    _archive(cfg, conn, root)
    src = cfg.inbox / "새 일정.txt"
    src.write_text("x", encoding="utf-8")

    def llm_with(answer):
        def respond(user):  # one call reads the document and picks the folder
            return {"customer": "A식품", "project": "A식품 2025 납품", "doc_type": "계획서", "info_confidence": 0.7,
                    "topic": "납품", "summary": "납품 일정"} | answer
        return FakeLLM(interpret=respond)

    sure = llm_with({"folder": "영업/A식품/2025_납품", "is_new": False, "project": "A식품 2025 납품",
                     "confidence": 0.9, "reason": "같은 납품 건"})
    p = place(cfg, conn, sure, src, _result("A식품 납품 일정"))
    assert p.rel_dir == "영업/A식품/2025_납품" and p.project == "A식품 2025 납품" and p.meta["customer"] == "A식품"
    unsure = llm_with({"folder": "영업/A식품/2025_납품", "is_new": False, "project": None, "confidence": 0.3,
                       "reason": "애매"})
    p = place(cfg, conn, unsure, src, _result("A식품 납품 일정"))
    assert p.rel_dir is None and p.suggested_dir == "영업/A식품/2025_납품"
    liar = llm_with({"folder": "없는/폴더", "is_new": False, "project": None, "confidence": 0.95, "reason": "x"})
    assert place(cfg, conn, liar, src, _result("A식품 납품 일정")).rel_dir is None
    escape = llm_with({"folder": "../밖", "is_new": True, "project": None, "confidence": 0.99, "reason": "x"})
    assert place(cfg, conn, escape, src, _result("A식품 납품 일정")).rel_dir is None


# ---------------------------------------------------------------- inbox integration, 분류대기, projects

def test_inbox_with_organizer_and_pending_resolution(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    _archive(cfg, conn, root)
    cfg.organize.enabled = True
    cfg.llm.enabled = False
    placer = make_placer(cfg)
    (cfg.inbox / "A식품 납품 일정 변경.txt").write_text("A식품 납품 일정 변경 물류 납기", encoding="utf-8")
    (cfg.inbox / "망원경.txt").write_text("우주 망원경 관측 기록", encoding="utf-8")
    items = {Path(i.path).name: i for i in process_inbox(cfg, conn, placer)}
    assert items["A식품 납품 일정 변경.txt"].action == "pending"  # without AI the look-alike folder is a suggestion
    assert items["망원경.txt"].action == "pending"
    pend = {p["name"]: p for p in pending_mod.list_pending(cfg, conn)}
    assert len(pend) == 2 and all(p["exists"] for p in pend.values())
    assert pend["A식품 납품 일정 변경.txt"]["suggestion"] == "영업/A식품/2025_납품"
    pending_mod.resolve(cfg, conn, pend["A식품 납품 일정 변경.txt"]["id"], "영업/A식품/2025_납품")
    assert (root.path / "영업/A식품/2025_납품/A식품 납품 일정 변경.txt").exists()
    pend = [pend["망원경.txt"]]
    out = pending_mod.resolve(cfg, conn, pend[0]["id"], "연구/관측")
    assert (root.path / "연구/관측/망원경.txt").exists() and out["doc_id"]
    assert not list((cfg.inbox / "분류대기").glob("*"))
    assert conn.execute("SELECT folder FROM examples ORDER BY id DESC").fetchone()["folder"] == "연구/관측"
    with pytest.raises(ValueError):
        pending_mod.resolve(cfg, conn, pend[0]["id"], "연구/관측")
    assert scan_root(cfg, conn, root).created == 0


def test_project_notes(library):
    cfg, conn, root = library
    for rel in ("받은자료/A식품 제안서.txt", "받은자료/A식품 견적서.txt"):
        conn.execute("UPDATE meta SET project='A식품 2025 납품' WHERE doc_id=?", (_doc(conn, rel)["doc_id"],))
    user_note = cfg.vault / "_프로젝트" / "직접 쓴 노트.md"
    user_note.parent.mkdir(parents=True, exist_ok=True)
    user_note.write_text("내 메모", encoding="utf-8")
    out = projects_mod.refresh(cfg, conn)
    assert out["notes_written"] == 1 and out["documents_changed"] == 2
    note = (cfg.vault / "_프로젝트" / "A식품 2025 납품.md").read_text(encoding="utf-8")
    assert "## 견적서 (1)" in note and "## 제안서 (1)" in note and "[[받은자료/A식품 견적서 (txt)|" in note
    fm = read_frontmatter(cfg.vault / _doc(conn, "받은자료/A식품 견적서.txt")["note_path"])
    assert fm["project"] == "[[_프로젝트/A식품 2025 납품|A식품 2025 납품]]"
    assert user_note.read_text(encoding="utf-8") == "내 메모"
    from docarchive.search.index import rebuild_from_vault
    conn.execute("DELETE FROM documents")
    assert rebuild_from_vault(cfg, conn) == 5  # project notes are not mistaken for documents


# ---------------------------------------------------------------- API

def test_api_flow(library):
    cfg, conn, root = library
    c = TestClient(create_app(cfg, token="T", llm=FakeLLM(fail=True)))
    c.headers.update({"X-Token": "T"})
    assert c.get("/api/organize/summary").json()["with_meta"] == 5
    assert c.post("/api/organize/rules/draft", json={"text": "고객사별"}).status_code == 502
    assert c.post("/api/organize/rules", json={"text": "x", "rules": {"rules": []}}).status_code == 422
    v = c.post("/api/organize/rules", json={"text": "고객사별", "rules": RULES}).json()["version"]
    plan = c.post("/api/organize/plan", json={"version": v}).json()
    ids = [i["id"] for i in plan["items"]]
    assert c.post(f"/api/organize/plan/{plan['plan_id']}/execute", json={"item_ids": ids}).status_code == 403
    assert c.post(f"/api/organize/rules/{v}/approve").json()["approved"]
    r = c.post(f"/api/organize/plan/{plan['plan_id']}/execute", json={"item_ids": ids}).json()
    assert r["done"] == 4
    batches = c.get("/api/organize/batches").json()
    assert batches[0]["kind"] == "정리 기준" and batches[0]["done"] == 4
    assert c.post(f"/api/organize/batches/{r['batch_id']}/undo").json()["back"] == 4
    doc_id = _doc(conn, "받은자료/회의록.txt")["doc_id"]
    assert c.put(f"/api/organize/meta/{doc_id}", json={"doc_type": "편지"}).status_code == 400
    assert c.put(f"/api/organize/meta/{doc_id}", json={"customer": "C사", "project": "C사 점검", "doc_type": "회의록"}).json()["ok"]
    assert conn.execute("SELECT source FROM meta WHERE doc_id=?", (doc_id,)).fetchone()["source"] == "user"
    assert c.get("/organize.js").status_code == 200 and "loadOrganize" in c.get("/organize.js").text
