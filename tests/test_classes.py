"""분류 in the vault: notes are filed by subject; originals move only in the target root (what came in through the
inbox). The existing archive (link roots) keeps its originals; its notes start next to them and are filed later."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from docarchive.config import Config, LLMConfig, OrganizeConfig, Policy, Root
from docarchive.db import connect
from docarchive.ingest.inbox import process_inbox
from docarchive.ingest.scanner import scan_root
from docarchive.organize import classes as classes_mod
from docarchive.organize import plan as plan_mod
from docarchive.organize.grouping import group_subjects
from docarchive.organize.placer import make_placer, place
from docarchive.vault.notes import read_frontmatter


class Brain:
    """A fake AI: per document name -> (topic, folder or '', confidence); folders for groups."""
    enabled = True

    def __init__(self, reading=None, groups=None, reject=None, refuse=None):
        self.reading, self.groups, self.calls = reading or {}, groups or [], []
        self.reject = reject or {}  # folder -> subject numbers the checking question takes out
        self.refuse = refuse or set()  # document names the filing check (confirm_fit) says do not fit
        self.confirms = []

    def chat_json(self, system, user, schema, **kw):
        if "fits" in schema["properties"]:
            name = next((ln.removeprefix("넣으려는 문서: ") for ln in user.split("\n") if ln.startswith("넣으려는 문서: ")), "")
            self.confirms.append(name)
            return {"fits": name not in self.refuse, "reason": "테스트"}
        if "folders" in schema["properties"]:
            self.calls.append("group")
            return {"folders": self.groups}
        if "out" in schema["properties"]:
            self.calls.append("verify")
            folder = user.split("\n")[0].removeprefix("폴더: ")
            return {"out": self.reject.get(folder, [])}
        self.calls.append("place")
        name = next((k for k in self.reading if k in user.split("\n")[0]), None)
        topic, folder, conf = self.reading.get(name, ("기타", "", 0.0))
        return {"summary": f"{name} 요약", "topic": topic, "doc_type": "기타", "customer": None, "project": None,
                "info_confidence": 0.8, "folder": folder, "is_new": False, "confidence": conf, "reason": "테스트"}


@pytest.fixture
def two_roots(tmp_path):
    old = tmp_path / "기존"           # the existing archive: originals stay
    new = tmp_path / "문서함"          # where inbox files are filed
    for d in (old, new, tmp_path / "입력"):
        d.mkdir()
    cfg = Config(app_dir=tmp_path / "data", vault=tmp_path / "vault",
                 roots=[Root("문서함", new, "target"), Root("기존", old, "link")], inbox=tmp_path / "입력",
                 inbox_target_root="문서함", stable_seconds=0, convert_isolated=False,
                 llm=LLMConfig(enabled=True), policy=Policy(), organize=OrganizeConfig(enabled=True))
    cfg.app_dir.mkdir()
    return cfg, connect(cfg.db_path)


def _w(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _doc(conn, root, rel):
    return conn.execute("SELECT * FROM documents WHERE root=? AND rel_path=?", (root, rel)).fetchone()


def _read_and_file(cfg, conn, brain, root, rel):
    """What the background filing does for one existing document."""
    from docarchive.ingest.pipeline import result_from_db
    from docarchive.organize.meta import save_meta
    row = _doc(conn, root, rel)
    p = place(cfg, conn, brain, cfg.root(root).path / rel, result_from_db(conn, row))
    save_meta(conn, row["doc_id"], p.meta)
    if p.rel_dir:
        classes_mod.set_class(cfg, conn, row["doc_id"], p.rel_dir, source="ai", batch="ai-t", reason=p.reason)
    else:
        from docarchive.ingest.pipeline import rerender_note
        rerender_note(cfg, conn, row["doc_id"])
    return p


def test_existing_archive_notes_are_filed_without_moving_originals(two_roots):
    cfg, conn = two_roots
    old = cfg.root("기존").path
    names = ["견학 준비.txt", "견학 질문.txt", "신청서 A.txt", "신청서 B.txt", "강릉 여행.txt"]
    for n in names:
        _w(old / "잡동사니" / n, n + " 내용")
    scan_root(cfg, conn, cfg.root("기존"))
    row = _doc(conn, "기존", "잡동사니/견학 준비.txt")
    assert row["note_path"] == "기존/잡동사니/견학 준비 (txt).md" and row["class_dir"] is None  # next to the original

    brain = Brain({n: ("행사 준비", "", 0.0) for n in names[:4]} | {"강릉 여행.txt": ("여행", "", 0.0)})
    for n in names:
        p = _read_and_file(cfg, conn, brain, "기존", f"잡동사니/{n}")
        assert p.rel_dir is None  # no folder shares the subject yet, and one document never makes a folder
    note = cfg.vault / _doc(conn, "기존", "잡동사니/견학 준비.txt")["note_path"]
    fm = read_frontmatter(note)
    assert fm["topic"] == "행사 준비" and "주제/행사_준비" in fm["tags"] and fm["summary"]

    brain.groups = [{"folder": "행사 준비", "topics": ["행사 준비"]}, {"folder": "여행", "topics": ["여행"]}]
    out = group_subjects(cfg, conn, brain)
    assert out["filed"] == 4  # four of the same subject make a folder; the single travel note waits
    for n in names[:4]:
        r = _doc(conn, "기존", f"잡동사니/{n}")
        assert r["class_dir"] == "행사 준비" and r["note_path"].startswith("행사 준비/")
        assert (cfg.vault / r["note_path"]).exists() and (old / "잡동사니" / n).exists()  # original untouched
    assert _doc(conn, "기존", "잡동사니/강릉 여행.txt")["class_dir"] is None
    assert not (cfg.vault / "기존/잡동사니/견학 준비 (txt).md").exists()

    # the next one of that subject goes straight into the folder that now exists
    _w(old / "새" / "견학 후기.txt", "견학 후기")
    scan_root(cfg, conn, cfg.root("기존"))
    brain.reading["견학 후기.txt"] = ("행사 준비", "행사 준비", 0.9)
    assert _read_and_file(cfg, conn, brain, "기존", "새/견학 후기.txt").rel_dir == "행사 준비"
    assert _doc(conn, "기존", "새/견학 후기.txt")["note_path"] == "행사 준비/견학 후기 (txt).md"
    # a folder the AI invents for a single document is not made
    _w(old / "새" / "보험.txt", "보험 증권")
    scan_root(cfg, conn, cfg.root("기존"))
    brain.reading["보험.txt"] = ("보험", "보험", 0.95)
    assert _read_and_file(cfg, conn, brain, "기존", "새/보험.txt").rel_dir is None


def test_parallel_folder_is_allowed(two_roots):
    from docarchive.organize.placer import parallel_ok
    assert parallel_ok("보고서/2025", ["보고서", "보고서/2023", "보고서/2024"])
    assert not parallel_ok("보고서/2025", ["보고서", "보고서/2024"])          # one sibling is not a pattern
    assert not parallel_ok("보고서/요약", ["보고서/2023", "보고서/2024"])      # not the same shape
    assert parallel_ok("실적/3분기", ["실적/1분기", "실적/2분기"])


def test_inbox_file_is_filed_with_its_original_and_unsure_one_waits(two_roots):
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    _w(new / "행사 준비" / "이력서.txt", "이력서")
    scan_root(cfg, conn, cfg.root("문서함"))  # a 분류 folder in the target root (made by hand)
    assert _doc(conn, "문서함", "행사 준비/이력서.txt")["class_dir"] == "행사 준비"
    brain = Brain({"견학 메모.txt": ("행사 준비", "행사 준비", 0.9), "아무거나.txt": ("기타", "", 0.0)})
    _w(cfg.inbox / "견학 메모.txt", "견학")
    _w(cfg.inbox / "아무거나.txt", "뭔지 모름")
    placer = lambda c, k, s, r: place(c, k, brain, s, r)  # noqa: E731
    items = {Path(i.path).name: i for i in process_inbox(cfg, conn, placer)}
    assert items["견학 메모.txt"].action == "moved" and items["아무거나.txt"].action == "pending"
    r = _doc(conn, "문서함", "행사 준비/견학 메모.txt")
    assert r["class_dir"] == "행사 준비" and r["note_path"] == "행사 준비/견학 메모 (txt).md"
    w = _doc(conn, "문서함", "분류대기/아무거나.txt")
    assert w["class_dir"] is None and w["note_path"] == "문서함/분류대기/아무거나 (txt).md"
    assert conn.execute("SELECT topic FROM meta WHERE doc_id=?", (w["doc_id"],)).fetchone()[0] == "기타"


def test_note_moved_in_obsidian_is_the_users_filing(two_roots):
    cfg, conn = two_roots
    old, new = cfg.root("기존").path, cfg.root("문서함").path
    _w(old / "a" / "계약서.txt", "계약")
    _w(new / "분류대기" / "청구서.txt", "청구")
    scan_root(cfg, conn, cfg.root("기존"))
    scan_root(cfg, conn, cfg.root("문서함"))
    a = _doc(conn, "기존", "a/계약서.txt")
    b = _doc(conn, "문서함", "분류대기/청구서.txt")
    # the user drags both notes into a folder made in Obsidian
    (cfg.vault / "생활" / "서류").mkdir(parents=True)
    for row in (a, b):
        os.replace(cfg.vault / row["note_path"], cfg.vault / "생활" / "서류" / Path(row["note_path"]).name)
    assert classes_mod.reconcile_vault(cfg, conn) == 2
    a2 = _doc(conn, "기존", "a/계약서.txt")
    assert a2["class_dir"] == "생활/서류" and a2["class_source"] == "user" and (old / "a" / "계약서.txt").exists()
    b2 = conn.execute("SELECT * FROM documents WHERE doc_id=?", (b["doc_id"],)).fetchone()
    assert b2["rel_path"] == "생활/서류/청구서.txt" and (new / "생활" / "서류" / "청구서.txt").exists()  # follows
    assert b2["note_path"] == "생활/서류/청구서 (txt).md" and (cfg.vault / b2["note_path"]).exists()
    assert conn.execute("SELECT COUNT(*) FROM examples WHERE folder='생활/서류'").fetchone()[0] == 2  # learned
    assert classes_mod.reconcile_vault(cfg, conn) == 0  # nothing more to take in
    # a renamed note keeps the name the user gave it
    os.replace(cfg.vault / a2["note_path"], cfg.vault / "생활" / "서류" / "계약서 원본.md")
    classes_mod.note_moved(cfg, conn, cfg.vault / "생활" / "서류" / "계약서 원본.md")
    assert _doc(conn, "기존", "a/계약서.txt")["note_path"] == "생활/서류/계약서 원본.md"
    scan_root(cfg, conn, cfg.root("기존"))  # a later scan leaves it there
    assert (cfg.vault / "생활" / "서류" / "계약서 원본.md").exists()


def test_rules_file_notes_and_undo_puts_them_back(two_roots):
    cfg, conn = two_roots
    old, new = cfg.root("기존").path, cfg.root("문서함").path
    _w(old / "x" / "A식품 견적.txt", "견적")
    _w(new / "받은" / "A식품 제안.txt", "제안")
    for r in cfg.roots:
        scan_root(cfg, conn, r)
    from docarchive.organize import meta as meta_mod
    from docarchive.organize import rules as rules_mod
    for root, rel in (("기존", "x/A식품 견적.txt"), ("문서함", "받은/A식품 제안.txt")):
        meta_mod.save_meta(conn, _doc(conn, root, rel)["doc_id"], {"customer": "A식품", "source": "user"})
    v = rules_mod.save(conn, "", {"rules": [{"name": "고객", "when": {"customer": "*"}, "target": "고객/{customer}"}]})
    rules_mod.approve(conn, v)
    plan = plan_mod.make_plan(cfg, conn, v)
    out = plan_mod.execute(cfg, conn, plan["plan_id"], [i["id"] for i in plan["items"]])
    assert out["done"] == 2
    assert (old / "x" / "A식품 견적.txt").exists()                      # the existing archive's original stays
    assert (new / "고객" / "A식품" / "A식품 제안.txt").exists()          # an inbox-side original follows its note
    assert (cfg.vault / "고객/A식품/A식품 견적 (txt).md").exists() and (cfg.vault / "고객/A식품/A식품 제안 (txt).md").exists()
    back = plan_mod.undo(cfg, conn, out["batch_id"])
    assert back["back"] == 2
    assert (new / "받은" / "A식품 제안.txt").exists() and not (new / "고객").exists()
    assert _doc(conn, "기존", "x/A식품 견적.txt")["note_path"] == "기존/x/A식품 견적 (txt).md"
    assert (cfg.vault / "기존/x/A식품 견적 (txt).md").exists()


def test_background_filing_round(two_roots, monkeypatch):
    from docarchive.ingest.service import Ingestor
    cfg, conn = two_roots
    old = cfg.root("기존").path
    for i in range(4):
        _w(old / f"신청서 {i}.txt", f"신청서 {i}")
    scan_root(cfg, conn, cfg.root("기존"))
    brain = Brain({f"신청서 {i}.txt": ("행사 준비", "", 0.0) for i in range(4)},
                  groups=[{"folder": "행사 준비", "topics": ["행사 준비"]}])
    ing = Ingestor(cfg, lambda c, k, s, r: place(c, k, brain, s, r), use_watcher=False, scan_on_start=False)
    monkeypatch.setattr("docarchive.ingest.service.ai_alive", lambda cfg: True)
    monkeypatch.setattr("docarchive.llm.client.LLMClient", lambda c: brain)
    done = 0
    while ing._classify_round(conn):
        done += 1
    assert done == 4 and ing.status["classify"]["done"] == 4
    ing._classify_round(conn)  # nothing left to read: the gathered subjects are grouped
    assert {r[0] for r in conn.execute("SELECT class_dir FROM documents")} == {"행사 준비"}


def test_a_dropped_folder_waiting_moves_as_one_with_its_subject(two_roots):
    """A folder dropped into the inbox waits as 분류대기/<name>; when its subject gets a folder it moves whole,
    keeping its name and inner folders, the files no one could read included."""
    from docarchive.organize.meta import save_meta
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    for rel in ("가팀/논문.txt", "가팀/실험/결과.txt", "가팀/실험/사진.jpg", "가팀/계획.txt", "풍력발전기 메모.txt"):
        _w(new / "분류대기" / rel, rel)
    scan_root(cfg, conn, cfg.root("문서함"))
    topics = {"가팀/논문.txt": "풍력발전기", "가팀/실험/결과.txt": "풍력발전기", "가팀/계획.txt": "연구계획",
              "풍력발전기 메모.txt": "풍력발전기"}
    for rel, t in topics.items():
        save_meta(conn, _doc(conn, "문서함", f"분류대기/{rel}")["doc_id"], {"topic": t, "source": "llm"})
    brain = Brain(groups=[{"folder": "풍력발전기", "topics": ["풍력발전기", "연구계획"]}])
    out = group_subjects(cfg, conn, brain)
    assert out["folders"] == 1 and out["filed"] == 5  # the photo (no subject) goes with its folder
    for rel in ("가팀/논문.txt", "가팀/실험/결과.txt", "가팀/실험/사진.jpg", "가팀/계획.txt"):
        assert (new / "풍력발전기" / rel).exists()
    assert (new / "풍력발전기" / "풍력발전기 메모.txt").exists() and not (new / "분류대기" / "가팀").exists()
    r = _doc(conn, "문서함", "풍력발전기/가팀/실험/결과.txt")
    assert r["class_dir"] == "풍력발전기/가팀/실험" and r["note_path"] == "풍력발전기/가팀/실험/결과 (txt).md"


def test_grouping_answer_by_number_and_files_moving_together_count(two_roots):
    """The AI answers with the subjects' numbers. A new folder needs four documents of its subjects; the other files
    of a dropped folder (a photo) come along but do not count (one document with three photos is not four)."""
    from docarchive.organize.grouping import _match, _pick
    from docarchive.organize.meta import save_meta
    top = [("풍력발전기", ["a", "b"]), ("연구계획", ["c"])]
    by = dict(top)
    assert _pick(1, top, by) == "풍력발전기" and _pick("2", top, by) == "연구계획" and _pick(3, top, by) is None
    assert _pick("연구계획 (1개) — 요약", top, by) == "연구계획" and _pick(True, top, by) is None
    assert _match("풍력발전기 (2): 요약", by) == "풍력발전기"
    cfg, conn = two_roots
    new = cfg.root("문서함").path
    for rel in ("가팀/논문.txt", "가팀/계획.txt", "가팀/사진.jpg", "풍력발전기 메모.txt"):
        _w(new / "분류대기" / rel, rel)
    scan_root(cfg, conn, cfg.root("문서함"))
    for rel, t in {"가팀/논문.txt": "풍력발전기", "풍력발전기 메모.txt": "풍력발전기", "가팀/계획.txt": "연구계획"}.items():
        save_meta(conn, _doc(conn, "문서함", f"분류대기/{rel}")["doc_id"], {"topic": t, "source": "llm"})
    brain = Brain(groups=[{"folder": "풍력발전기 연구", "ids": [1, 2]}, {"folder": "혼자", "ids": []}, None, "x",
                          {"folder": 3, "ids": 5}])  # odd entries from a model are skipped
    assert group_subjects(cfg, conn, brain)["filed"] == 0  # 3 documents of the subjects (+ a photo): not yet
    _w(new / "분류대기" / "가팀" / "실험.txt", "실험")
    scan_root(cfg, conn, cfg.root("문서함"))
    save_meta(conn, _doc(conn, "문서함", "분류대기/가팀/실험.txt")["doc_id"], {"topic": "풍력발전기", "source": "llm"})
    out = group_subjects(cfg, conn, brain)
    assert out == {"folders": 1, "filed": 5, "ai_failed": False}  # four documents, the photo comes along
    assert (new / "풍력발전기 연구" / "가팀" / "사진.jpg").exists() and (new / "풍력발전기 연구" / "풍력발전기 메모.txt").exists()


def test_no_heap_folders_and_the_check_takes_out_what_does_not_belong(two_roots):
    """'개인'/'기타' names are refused; a folder about to be made is checked once more and loses the subjects that do
    not belong (then it may be too small to make)."""
    from docarchive.organize.meta import save_meta
    cfg, conn = two_roots
    old = cfg.root("기존").path
    files = {"a1.txt": "신청서", "a2.txt": "신청서", "b.txt": "견학", "c.txt": "견학 준비",
             "d.txt": "임대계약", "e.txt": "단가표", "f.txt": "회식", "g.txt": "여행"}
    for n in files:
        _w(old / n, n)
    scan_root(cfg, conn, cfg.root("기존"))
    for n, t in files.items():
        save_meta(conn, _doc(conn, "기존", n)["doc_id"], {"topic": t, "source": "llm"})
    # subjects by count: 1 신청서(2) 2 견학 3 견학 준비 4 임대계약 5 단가표 6 회식 7 여행
    brain = Brain(groups=[{"folder": "개인", "ids": [4, 5, 6, 7]}, {"folder": "행사 준비", "ids": [1, 2, 3]}])
    out = group_subjects(cfg, conn, brain)
    assert out["folders"] == 1 and out["filed"] == 4 and brain.calls == ["group", "verify"]  # '개인' never asked
    assert {r[0] for r in conn.execute("SELECT DISTINCT class_dir FROM documents")} == {"행사 준비", None}
    # a heap under a real-looking name: the check takes three out, one document is left, no folder
    brain = Brain(groups=[{"folder": "여행", "ids": [1, 2, 3, 4]}], reject={"여행": [1, 2, 3]})
    assert group_subjects(cfg, conn, brain)["filed"] == 0
    assert conn.execute("SELECT COUNT(*) FROM documents WHERE class_dir IS NULL").fetchone()[0] == 4


def test_the_ai_reads_without_holding_the_worker_lock(two_roots, monkeypatch):
    """The screen's actions (적용, 이 폴더로) wait on the worker lock: an AI call of seconds to a minute must not hold it."""
    from docarchive.ingest.service import Ingestor
    from docarchive.organize.pending import rejudge
    cfg, conn = two_roots
    _w(cfg.root("기존").path / "a.txt", "a")
    scan_root(cfg, conn, cfg.root("기존"))
    brain = Brain({"a.txt": ("주제", "", 0.0), "b.txt": ("기타", "", 0.0)})
    held = []

    def placer(c, k, s, r):
        held.append(ing.lock.locked())
        return place(c, k, brain, s, r)
    ing = Ingestor(cfg, placer, use_watcher=False, scan_on_start=False)
    monkeypatch.setattr("docarchive.ingest.service.ai_alive", lambda cfg: True)
    assert ing._classify_round(conn) and held == [False]
    _w(cfg.inbox / "b.txt", "b")
    assert process_inbox(cfg, conn, placer)[0].action == "pending"
    held.clear()
    out = rejudge(cfg, conn, placer, lock=ing.lock)
    assert out["still"] == 1 and held == [False]


def test_a_folder_the_user_named_is_made_for_fewer_documents(two_roots):
    """'임대계약서는 인사 서류 폴더로': the user named the folder, so it is made without waiting for four documents —
    by the filing of one document, and by grouping."""
    from docarchive.organize.meta import save_meta
    from docarchive.organize.placer import named_in
    cfg, conn = two_roots
    conn.execute("INSERT INTO guidance(ts, text, active) VALUES ('t', '임대계약서는 인사 서류 폴더로 모은다', 1)")
    assert named_in("인사 서류", ["임대계약서는 인사서류 폴더로"]) and named_in("주거", ["공고문은 '주거' 폴더에"])
    assert not named_in("인사", ["인사말 모음은 행사 폴더로"]) and not named_in("주거", ["주거 관련은 묶지 마"])
    brain = Brain({"임대계약서.txt": ("임대계약", "인사 서류", 0.9)})
    _w(cfg.inbox / "임대계약서.txt", "임대계약서")
    placer = lambda c, k, s, r: place(c, k, brain, s, r)  # noqa: E731
    assert process_inbox(cfg, conn, placer)[0].action == "moved"
    assert (cfg.root("문서함").path / "인사 서류" / "임대계약서.txt").exists()
    # grouping: two waiting documents into the named folder (and nothing for an unnamed pair)
    old = cfg.root("기존").path
    for n, t in (("연봉계약.txt", "연봉"), ("휴가신청.txt", "휴가"), ("a.txt", "여행"), ("b.txt", "여행 계획")):
        _w(old / n, n)
    scan_root(cfg, conn, cfg.root("기존"))
    for n, t in (("연봉계약.txt", "연봉"), ("휴가신청.txt", "휴가"), ("a.txt", "여행"), ("b.txt", "여행 계획")):
        save_meta(conn, _doc(conn, "기존", n)["doc_id"], {"topic": t, "source": "llm"})
    brain.groups = [{"folder": "인사 서류", "topics": ["연봉", "휴가"]}, {"folder": "여행", "topics": ["여행", "여행 계획"]}]
    # '인사 서류' exists now: each document is judged on its own before it joins (휴가신청 is judged not to belong)
    brain.reading.update({"연봉계약.txt": ("연봉", "인사 서류", 0.9), "휴가신청.txt": ("휴가", "", 0.0)})
    out = group_subjects(cfg, conn, brain)
    assert out["filed"] == 1 and _doc(conn, "기존", "연봉계약.txt")["class_dir"] == "인사 서류"
    assert _doc(conn, "기존", "휴가신청.txt")["class_dir"] is None
    assert _doc(conn, "기존", "a.txt")["class_dir"] is None
