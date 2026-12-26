"""Regression tests for stage S4 (AI organizing)."""
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from docarchive.ingest.inbox import process_inbox
from docarchive.ingest.scanner import scan_root
from docarchive.llm.client import LLMError
from docarchive.organize import meta as meta_mod
from docarchive.organize import pending as pending_mod
from docarchive.organize import plan as plan_mod
from docarchive.organize import projects as projects_mod
from docarchive.organize import rules as rules_mod
from docarchive.organize.placer import existing_folders, make_placer, place
from docarchive.server.app import create_app
from docarchive.vault.notes import read_frontmatter

from test_clue import FakeLLM
from test_organize import _result, _write


def _doc(conn, rel):
    return conn.execute("SELECT * FROM documents WHERE rel_path=?", (rel,)).fetchone()


def _meta(conn, rel, **m):
    meta_mod.save_meta(conn, _doc(conn, rel)["doc_id"], {"source": "rules", "confidence": 0.9, **m})


def _approved(conn, rules):
    v = rules_mod.save(conn, "", rules)
    rules_mod.approve(conn, v)
    return v


# ---------------------------------------------------------------- R1 / R5 undo scope and listing

def test_r1_r5_only_organize_batches_undo_and_always_listed(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "받은/A식품 견적.txt", "견적")
    scan_root(cfg, conn, root)
    _meta(conn, "받은/A식품 견적.txt", customer="A식품", doc_type="견적서", year="2025")
    v = _approved(conn, {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}"}]})
    plan = plan_mod.make_plan(cfg, conn, v)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    for i in range(35):
        (cfg.inbox / f"새 {i}.txt").write_text(f"새 문서 {i}", encoding="utf-8")
    process_inbox(cfg, conn)
    rows = plan_mod.batches(conn)
    assert rows[0]["batch_id"] == out["batch_id"] and rows[0]["undoable"]
    assert all(not r["batch_id"].startswith("inbox-") for r in rows)  # arrivals are not filing batches
    inbox_batch = conn.execute("SELECT batch_id FROM moves WHERE batch_id LIKE 'inbox-%' LIMIT 1").fetchone()[0]
    with pytest.raises(ValueError):
        plan_mod.undo(cfg, conn, inbox_batch)


# ---------------------------------------------------------------- R2 / R3 real folder names

def test_r2_case_only_difference_uses_existing_folder(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "영업/SAMSUNG/견적서.txt", "견적")
    _write(root, "받은/마바전자 제안.txt", "제안")
    scan_root(cfg, conn, root)
    for rel in ("영업/SAMSUNG/견적서.txt", "받은/마바전자 제안.txt"):
        _meta(conn, rel, customer="Samsung", doc_type="제안서", year="2025")
    v = _approved(conn, {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}"}]})
    plan = plan_mod.make_plan(cfg, conn, v)
    assert [(i["name"], i["dst_rel"]) for i in plan["items"]] == [("마바전자 제안.txt", "영업/SAMSUNG")]
    plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    scan_root(cfg, conn, root)
    assert plan_mod.make_plan(cfg, conn, v)["items"] == []  # nothing to do the second time, no '(2)'
    assert sorted(p.name for p in (root.path / "영업").iterdir()) == ["SAMSUNG"]


def test_r3_existing_folder_with_brackets_is_used(env):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "[2025] A식품").mkdir()
    (cfg.inbox / "x.txt").write_text("우주 망원경", encoding="utf-8")
    cfg.organize.enabled = True
    process_inbox(cfg, conn, make_placer(cfg))
    item = pending_mod.list_pending(cfg, conn)[0]
    out = pending_mod.resolve(cfg, conn, item["id"], "[2025] A식품")
    assert out["folder"] == "[2025] A식품" and (root.path / "[2025] A식품" / "x.txt").exists()
    assert not (root.path / "_2025_ A식품").exists()


# ---------------------------------------------------------------- R4 / R11 evidence for automatic placement

def test_r4_single_lookalike_does_not_auto_place(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "총무/차량/차량 보고서.txt", "차량 점검 보고서")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "해외 전시회 참가 보고서.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("해외 전시회 참가 결과 보고서"))
    assert p.rel_dir is None and p.suggested_dir == "총무/차량"


def test_r11_missing_documents_and_unsorted_folder(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(4):
        _write(root, f"영업/A식품/납품 {i}.txt", f"A식품 납품 일정 물류 납기 {i}")
    for i in range(15):
        _write(root, f"_신규/납품 메모 {i}.txt", f"A식품 납품 일정 물류 납기 메모 {i}")
    for i in range(3):
        _write(root, f"없어질/납품 {i}.txt", f"A식품 납품 일정 물류 납기 옛 {i}")
    scan_root(cfg, conn, root)
    import shutil
    shutil.rmtree(root.path / "없어질")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "새 납품.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("A식품 납품 일정 물류 납기 변경"))
    assert p.suggested_dir == "영업/A식품"  # not the vanished folder, not _신규


# ---------------------------------------------------------------- R6 rule confidence, R10 year

def test_r10_year_from_file_date_for_txt(env):
    cfg, conn = env
    _approved(conn, {"rules": [{"name": "회의록", "when": {"doc_type": ["회의록"]}, "target": "회의록/{year}"}]})
    src = cfg.inbox / "주간 회의록.txt"
    src.write_text("회의", encoding="utf-8")
    import time
    t = time.mktime((2025, 3, 4, 10, 0, 0, 0, 0, -1))
    os.utime(src, (t, t))
    p = place(cfg, conn, None, src, _result("주간 회의 내용"))
    assert p.meta["year"] == "2025"  # from the file's date (approved rules no longer file documents)


# ---------------------------------------------------------------- R7 rule guesses

@pytest.mark.parametrize("rel,expect", [
    ("영업/Monthly Report.docx", {"doc_type": None}),
    ("영업/제안서/A식품 견적서.docx", {"doc_type": "견적서", "customer": "A식품"}),
    ("보고/결과보고서.docx", {"doc_type": "결과보고"}),
    ("개발그룹/설계.docx", {"customer": None}),
    ("제품/A-2031 사양.docx", {"year": None}),
])
def test_r7_rule_meta(rel, expect):
    d = {"rel_path": rel, "name": Path(rel).name, "title": None, "date": "", "text": ""}
    m = meta_mod.rule_meta(d)
    for k, v in expect.items():
        assert m[k] == v, (rel, k, m[k])


def test_r7_short_known_customer_needs_boundary():
    d = {"rel_path": "교육/교육 대상자 명단.docx", "name": "교육 대상자 명단.docx", "title": None, "date": "", "text": ""}
    assert meta_mod.rule_meta(d, {"customers": ["대상"], "projects": []})["customer"] is None


# ---------------------------------------------------------------- R8 failing LLM keeps good values

def test_r8_llm_failure_keeps_existing_values(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(7):
        _write(root, f"a{i}.txt", f"본문 {i}")
    scan_root(cfg, conn, root)
    meta_mod.save_meta(conn, _doc(conn, "a0.txt")["doc_id"], {"customer": "A식품", "doc_type": "견적서",
                                                               "confidence": 0.9, "source": "llm"})
    with pytest.raises(LLMError):
        meta_mod.extract_all(conn, FakeLLM(fail=True), only_missing=False)
    row = conn.execute("SELECT * FROM meta WHERE doc_id=?", (_doc(conn, "a0.txt")["doc_id"],)).fetchone()
    assert row["customer"] == "A식품" and row["source"] == "llm"
    assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1  # failures are not saved


# ---------------------------------------------------------------- R9 partial edit

def test_r9_partial_meta_edit(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    doc_id = _doc(conn, "a.txt")["doc_id"]
    meta_mod.save_meta(conn, doc_id, {"customer": "A", "project": "P", "doc_type": "견적서", "year": "2025",
                                      "source": "llm", "confidence": 0.8})
    c = TestClient(create_app(cfg, token="T", llm=FakeLLM(fail=True)))
    c.headers.update({"X-Token": "T"})
    assert c.put(f"/api/organize/meta/{doc_id}", json={"customer": "B"}).status_code == 200
    m = c.get(f"/api/organize/meta/{doc_id}").json()
    assert (m["customer"], m["project"], m["doc_type"], m["year"], m["source"]) == ("B", "P", "견적서", "2025", "user")
    c.put(f"/api/organize/meta/{doc_id}", json={"project": None})
    assert c.get(f"/api/organize/meta/{doc_id}").json()["project"] is None


# ---------------------------------------------------------------- R13 / R16 rule validation

def test_r13_r16_rule_validation():
    for bad in ({"rules": [{"when": {"customer": ""}, "target": "x"}]},
                {"rules": [{"when": {"doc_type": []}, "target": "x"}]},
                {"rules": [{"when": {}, "target": "x"}]}):
        with pytest.raises(rules_mod.RuleError):
            rules_mod.validate(bad)
    assert rules_mod.validate({"rules": [{"when": {}, "all": True, "target": "보관"}]})["rules"][0]["all"]
    with pytest.raises(rules_mod.RuleError):
        rules_mod.validate({"roots": ["없는함"], "rules": [{"when": {"customer": "*"}, "target": "x"}]}, ["문서함"])


# ---------------------------------------------------------------- R14 locked items can be retried

def test_r14_locked_item_stays_proposed(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "받은/A식품 견적.txt", "견적")
    scan_root(cfg, conn, root)
    _meta(conn, "받은/A식품 견적.txt", customer="A식품")
    v = _approved(conn, {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}"}]})
    plan = plan_mod.make_plan(cfg, conn, v)
    from docarchive.organize import moving
    real = moving.safe_move

    def locked(*a, **k):
        raise PermissionError("open in Word")

    monkeypatch.setattr(moving, "safe_move", locked)
    ids = [i["id"] for i in plan["items"]]
    assert plan_mod.execute(cfg, conn, plan["plan_id"], ids)["skipped"] == 1
    monkeypatch.setattr(moving, "safe_move", real)
    assert plan_mod.execute(cfg, conn, plan["plan_id"], ids)["done"] == 1


# ---------------------------------------------------------------- R15 / R17 / extra: project notes

def test_r15_project_names_with_slash_and_case(env):
    cfg, conn = env
    root = cfg.roots[0]
    for rel in ("a.txt", "b.txt", "c.txt"):
        _write(root, rel, "본문 " + rel)
    scan_root(cfg, conn, root)
    _meta(conn, "a.txt", project="A/S 개선")
    _meta(conn, "b.txt", project="ERP 구축")
    _meta(conn, "c.txt", project="erp 구축")
    projects_mod.refresh(cfg, conn)
    assert (cfg.vault / "_프로젝트" / "A_S 개선.md").exists()
    fm = read_frontmatter(cfg.vault / _doc(conn, "a.txt")["note_path"])
    assert fm["project"] == "[[_프로젝트/A_S 개선|A/S 개선]]"
    assert conn.execute("SELECT COUNT(*) FROM projects WHERE lower(name) LIKE 'erp%'").fetchone()[0] == 1
    rs = rules_mod.validate({"rules": [{"name": "p", "when": {"project": "*"}, "target": "프로젝트/{project}"}]})
    assert rules_mod.target_for(rs, "a.txt", ".txt", {"project": "A/S 개선"})[0] == "프로젝트/A_S 개선"


def test_r17_refresh_survives_locked_note_and_clears_projects(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    for rel in ("a.txt", "b.txt"):
        _write(root, rel, "본문 " + rel)
    scan_root(cfg, conn, root)
    _meta(conn, "a.txt", project="P1")
    _meta(conn, "b.txt", project="P1")
    real = projects_mod.rerender_note
    bad = _doc(conn, "a.txt")["doc_id"]

    def flaky(cfg_, conn_, doc_id):
        if doc_id == bad:
            raise PermissionError("note locked")
        return real(cfg_, conn_, doc_id)

    monkeypatch.setattr(projects_mod, "rerender_note", flaky)
    out = projects_mod.refresh(cfg, conn)
    assert out["documents_failed"] == 1 and out["documents_changed"] == 1
    assert _doc(conn, "a.txt")["project_id"] is None  # rolled back with the note
    monkeypatch.setattr(projects_mod, "rerender_note", real)
    conn.execute("UPDATE meta SET project=NULL WHERE doc_id=?", (_doc(conn, "b.txt")["doc_id"],))
    projects_mod.refresh(cfg, conn)
    assert _doc(conn, "b.txt")["project_id"] is None


def test_extra_user_note_mentioning_marker_is_not_overwritten(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    _meta(conn, "a.txt", project="P1")
    note = cfg.vault / "_프로젝트" / "P1.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("내 메모: generated_by: docarchive-project 라고 쓰면 덮어쓴대", encoding="utf-8")
    projects_mod.refresh(cfg, conn)
    assert note.read_text(encoding="utf-8").startswith("내 메모")


# ---------------------------------------------------------------- R18 folder list breadth-first

def test_r18_existing_folders_breadth_first(tmp_path):
    for d in range(10):
        for s in range(5):
            (tmp_path / f"부서{d}" / f"하위{s}").mkdir(parents=True)
    out = existing_folders(tmp_path, depth=2, limit=15)
    assert out[:10] == [f"부서{d}" for d in range(10)] and "." not in out


# ---------------------------------------------------------------- R20 undo is journaled, replaced files stay

def test_r20_undo_journaled_and_replaced_file_kept(env):
    cfg, conn = env
    root = cfg.roots[0]
    for rel in ("받은/A식품 견적.txt", "받은/A식품 제안.txt"):
        _write(root, rel, "본문 " + rel)
    scan_root(cfg, conn, root)
    for rel in ("받은/A식품 견적.txt", "받은/A식품 제안.txt"):
        _meta(conn, rel, customer="A식품")
    v = _approved(conn, {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}"}]})
    plan = plan_mod.make_plan(cfg, conn, v)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    moved = root.path / "영업/A식품/A식품 제안.txt"
    tmp = moved.with_name("tmp.txt")
    tmp.write_text("다른 파일", encoding="utf-8")
    os.replace(tmp, moved)  # same name, different file
    res = plan_mod.undo(cfg, conn, out["batch_id"])
    assert res["back"] == 1 and res["skipped"] == 1
    assert moved.exists() and (root.path / "받은/A식품 견적.txt").exists()
    rows = conn.execute("SELECT state FROM moves WHERE batch_id=?", ("undo-" + out["batch_id"],)).fetchall()
    assert [r["state"] for r in rows] == ["done"]


# ---------------------------------------------------------------- R21 clear API errors

def test_r21_file_changed_is_409(env, monkeypatch):
    cfg, conn = env
    (cfg.inbox / "x.txt").write_text("우주 망원경", encoding="utf-8")
    cfg.organize.enabled = True
    process_inbox(cfg, conn, make_placer(cfg))
    rid = pending_mod.list_pending(cfg, conn)[0]["id"]
    from docarchive.paths import FileChanged

    def changed(*a, **k):
        raise FileChanged("x")

    from docarchive.organize import moving
    monkeypatch.setattr(moving, "safe_move", changed)
    c = TestClient(create_app(cfg, token="T", llm=FakeLLM(fail=True)))
    c.headers.update({"X-Token": "T"})
    r = c.post(f"/api/organize/pending/{rid}", json={"folder": "연구"})
    assert r.status_code == 409 and "바뀌" in r.json()["detail"]


# ================================================================ round 2

def test_n1_placement_project_survives_project_refresh(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(4):
        _write(root, f"영업/A식품/납품 일정 {i}.txt", f"A식품 납품 일정 물류 {i}")
    scan_root(cfg, conn, root)

    def respond(user):
        if "후보 폴더" in user:
            return {"folder": "영업/A식품", "is_new": False, "project": "A식품 2025 납품", "confidence": 0.9, "reason": "x"}
        return {"customer": "A식품", "project": None, "doc_type": "계획서", "confidence": 0.8}

    cfg.organize.enabled = True
    placer = make_placer(cfg)
    import docarchive.organize.placer as placer_mod
    llm = FakeLLM(interpret=respond)
    (cfg.inbox / "A식품 납품 일정 변경.txt").write_text("A식품 납품 일정 물류 변경", encoding="utf-8")
    process_inbox(cfg, conn, lambda c, k, s, r: placer_mod.place(c, k, llm, s, r))
    doc = _doc(conn, "영업/A식품/A식품 납품 일정 변경.txt")
    assert doc["project_id"]
    projects_mod.refresh(cfg, conn)
    assert _doc(conn, "영업/A식품/A식품 납품 일정 변경.txt")["project_id"] == doc["project_id"]


@pytest.mark.parametrize("name,year", [("회의록-2024-03-05.txt", "2024"), ("회의록 20241005.txt", "2024"),
                                       ("A-2031 사양.txt", None)])
def test_n2_years_in_names(name, year):
    d = {"rel_path": name, "name": name, "title": None, "date": "", "text": ""}
    assert meta_mod.rule_meta(d)["year"] == year


def test_n3_project_folder_with_brackets_is_not_duplicated(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "프로젝트/[2025] A식품 납품/a.txt", "본문")
    scan_root(cfg, conn, root)
    _meta(conn, "프로젝트/[2025] A식품 납품/a.txt", project="[2025] A식품 납품")
    v = _approved(conn, {"rules": [{"name": "p", "when": {"project": "*"}, "target": "프로젝트/{project}"}]})
    assert plan_mod.make_plan(cfg, conn, v)["items"] == []


def test_n4_common_word_alone_does_not_auto_place(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(6):
        _write(root, f"총무/차량/차량 점검 보고서 {i}.txt", f"차량 점검 결과 보고서 {i}")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "해외 출장 결과 보고서.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("해외 출장 결과 보고서"))
    assert p.rel_dir is None and p.suggested_dir == "총무/차량"


def test_n5_rule_guess_keeps_rule_confidence_when_model_says_none(env):
    llm = FakeLLM(interpret=lambda u: {"customer": None, "project": None, "doc_type": "기타", "confidence": 0.95})
    d = {"rel_path": "직장상사 면담.txt", "name": "직장상사 면담.txt", "title": None, "date": "", "text": ""}
    m, _ = meta_mod.infer_meta(llm, d, {"customers": [], "projects": []})
    assert m["field_conf"].get("customer", 0) < 0.75


def test_n6_one_approved_version(env):
    cfg, conn = env
    v1 = _approved(conn, {"rules": [{"name": "a", "when": {"customer": "*"}, "target": "x"}]})
    v2 = _approved(conn, {"rules": [{"name": "b", "when": {"customer": "*"}, "target": "y"}]})
    rules_mod.unapprove(conn, v2)
    assert rules_mod.active(conn) is None and not rules_mod.get(conn, v1)["approved"]


def test_n7_withdrawn_approval_stops_execution(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(3):
        _write(root, f"받은/A식품 {i}.txt", f"본문 {i}")
    scan_root(cfg, conn, root)
    for i in range(3):
        _meta(conn, f"받은/A식품 {i}.txt", customer="A식품")
    v = _approved(conn, {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "영업/{customer}"}]})
    plan = plan_mod.make_plan(cfg, conn, v)
    real = plan_mod._move_one
    calls = []

    def move_then_withdraw(*a, **k):
        calls.append(1)
        out = real(*a, **k)
        rules_mod.unapprove(conn, v)
        return out

    monkeypatch.setattr(plan_mod, "_move_one", move_then_withdraw)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    assert out["stopped"] and out["done"] == 1 and len(calls) == 1


def test_n10_project_ids_survive_db_loss(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "a.txt", "본문")
    scan_root(cfg, conn, root)
    _meta(conn, "a.txt", project="P1")
    projects_mod.refresh(cfg, conn)
    pid = conn.execute("SELECT project_id FROM projects").fetchone()[0]
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM projects")
    from docarchive.search.index import rebuild_from_vault
    rebuild_from_vault(cfg, conn)
    assert conn.execute("SELECT project_id FROM projects WHERE name='P1'").fetchone()[0] == pid
    assert _doc(conn, "a.txt")["project_id"] == pid


def test_b_rule_validation_extras():
    with pytest.raises(rules_mod.RuleError):
        rules_mod.validate({"rules": [{"when": {"customer": [""]}, "target": "x"}]})
    with pytest.raises(rules_mod.RuleError):
        rules_mod.validate({"rules": [{"name": "a", "when": {"customer": "*"}, "target": "x"},
                                      {"name": "a", "when": {"doc_type": ["견적서"]}, "target": "y"}]})


# ================================================================ round 3

def test_n4_words_must_be_together_in_folder(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(6):
        _write(root, f"총무/차량/차량 점검 보고서 {i}.txt", f"차량 점검 보고서 실적 {i}")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "영업 실적 보고서.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("영업 매출 실적 보고서"))
    assert p.rel_dir is None


def test_n5_model_says_no_customer_rule_guess_not_trusted(env):
    llm = FakeLLM(interpret=lambda u: {"customer": None, "project": None, "doc_type": "기타", "confidence": 0.95})
    d = {"rel_path": "화재보험/보험증권 사본.txt", "name": "보험증권 사본.txt", "title": None, "date": "", "text": ""}
    m, _ = meta_mod.infer_meta(llm, d, {"customers": ["화재보험"], "projects": []})
    assert m["field_conf"].get("customer", 0) < 0.75


def test_m1_m4_m5_small_items():
    llm = FakeLLM(interpret=lambda u: {"rules": [{"name": "a", "when": {"customer": "*"}, "target": "x"},
                                                 {"name": "a", "when": {"doc_type": ["견적서"]}, "target": "y"}]})
    rs = rules_mod.draft(llm, "기준", {})
    assert [r["name"] for r in rs["rules"]] == ["a", "a (2)"]
    d = {"rel_path": "LG-2024 제안서.docx", "name": "LG-2024 제안서.docx", "title": None, "date": "", "text": ""}
    assert meta_mod.rule_meta(d)["year"] == "2024"
    assert projects_mod.project_link("[2025] A식품") == "[[_프로젝트/_2025_ A식품|[2025] A식품]]"


# ================================================================ final

def test_final_n4_generic_words_are_not_evidence(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(6):
        _write(root, f"총무/차량/차량 점검 결과 보고서 {i}.txt", f"차량 점검 결과 보고서 {i}")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "결과 보고서_전시회.txt"
    src.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, src, _result("전시회 참가 결과 보고서"))
    assert p.rel_dir is None


def test_final2_n4_numbers_are_not_evidence(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(1, 9):
        _write(root, f"총무/차량/2026년 {i}월 {i}호차 차량 점검 보고서.txt", f"2026년 {i}월 {i}호차 차량 점검 보고서 정비")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "2026년 10월 결과 보고서.txt"
    src.write_text("x", encoding="utf-8")
    assert place(cfg, conn, None, src, _result("2026년 10월 전시회 참가 결과 보고서")).rel_dir is None
    car = cfg.inbox / "2026년 10월 9호차 차량 점검 보고서.txt"
    car.write_text("x", encoding="utf-8")
    p = place(cfg, conn, None, car, _result("2026년 10월 9호차 차량 점검 보고서 정비"))
    assert p.rel_dir is None and p.suggested_dir == "총무/차량"  # without AI the look-alike folder is only suggested


def test_final3_n4_look_alike_folder_is_only_suggested_without_ai(env):
    cfg, conn = env
    root = cfg.roots[0]
    for i in range(1, 9):
        _write(root, f"총무/차량/차량 정기 점검 보고서 {i}호차.txt", f"차량 정기 점검 보고서 {i}호차 정비")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "정기 점검 보고서_소방.txt"
    src.write_text("x", encoding="utf-8")
    assert place(cfg, conn, None, src, _result("소방 설비 정기 점검 보고서")).rel_dir is None


def _pending_from(cfg, conn, folder, name):
    """A single file judged with the folder it came in (the customer guess comes from that folder name) and archived
    in 분류대기, as the inbox does for one it is unsure about. (A dropped folder is placed as one unit instead.)"""
    from docarchive.convert import convert_file
    from docarchive.db import add_review
    from docarchive.ingest.inbox import _pending_payload
    from docarchive.ingest.pipeline import index_file
    sub = cfg.inbox / folder
    sub.mkdir(exist_ok=True)
    src = sub / name
    src.write_text(f"{folder} {name}", encoding="utf-8")  # distinct contents: not duplicates
    placement = make_placer(cfg)(cfg, conn, src, convert_file(src, cfg))
    assert placement.rel_dir is None, placement
    root = cfg.roots[0]
    dst = root.path / "분류대기" / name
    dst.parent.mkdir(exist_ok=True)
    os.replace(src, dst)
    out = index_file(cfg, conn, root, dst)
    add_review(conn, "classify", path=str(dst), doc_id=out.doc_id, reason=placement.reason,
               payload=_pending_payload(placement))
    return next(p for p in pending_mod.list_pending(cfg, conn) if p["name"] == name)


def test_final2_n5_fill_without_llm_does_not_make_folder_names_known(env):
    cfg, conn = env
    root = cfg.roots[0]
    _write(root, "총무/화재보험/보험증권.txt", "보험증권")
    scan_root(cfg, conn, root)
    meta_mod.extract_all(conn, None)
    assert conn.execute("SELECT customer FROM meta").fetchone()[0] == "화재보험"  # kept as a guess
    assert "화재보험" not in meta_mod.known_names(conn)["customers"]
    meta_mod.save_meta(conn, _doc(conn, "총무/화재보험/보험증권.txt")["doc_id"],
                       {"customer": "화재보험", "source": "user", "confidence": 1.0}, keep_user=False)
    assert "화재보험" in meta_mod.known_names(conn)["customers"]


def test_final4_n14_look_alike_suggestion_does_not_confirm_customer(env):
    cfg, conn = env
    root = cfg.roots[0]
    cfg.organize.enabled = True
    cfg.llm.enabled = False
    for i in range(6):
        _write(root, f"총무/화재보험/보험 갱신 {i}.txt", f"화재보험 보험 갱신 안내 {i}")
    scan_root(cfg, conn, root)
    item = _pending_from(cfg, conn, "화재보험", "갱신 안내.txt")
    assert item["suggestion"] == "총무/화재보험"  # from look-alike documents, not from a customer rule
    pending_mod.resolve(cfg, conn, item["id"], item["suggestion"])
    assert "화재보험" not in meta_mod.known_names(conn)["customers"]
    assert rules_mod.confirmed_fields({"rules": [{"name": "a", "when": {"customer": "*"}, "target": "영업/공통"}]},
                                      "a") == set()
    assert rules_mod.confirmed_fields({"rules": [{"name": "a", "when": {"customer": ["*"]}, "target": "영업/공통"}]},
                                      "a") == set()
    assert rules_mod.confirmed_fields({"rules": [{"name": "a", "when": {"customer": ["A식품"]}, "target": "영업/공통"}]},
                                      "a") == {"customer"}

