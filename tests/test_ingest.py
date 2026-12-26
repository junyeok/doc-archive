import os
import shutil
from pathlib import Path

from docarchive.ingest.inbox import Placement, process_inbox, recover_interrupted_moves
from docarchive.ingest.pipeline import index_file
from docarchive.ingest.scanner import handle_path_event, scan_root
from docarchive.paths import safe_name, sha256_file
from docarchive.vault.notes import read_frontmatter

from conftest import make_docx, make_pptx


def _doc(conn, rel):
    return conn.execute("SELECT * FROM documents WHERE rel_path=?", (rel,)).fetchone()


def test_scan_creates_mirrored_notes_with_source_link(env):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "영업" / "A식품").mkdir(parents=True)
    make_docx(root.path / "영업" / "A식품" / "구매 지침.docx")
    make_pptx(root.path / "영업" / "제안서.pptx")
    (root.path / "~$임시.docx").write_bytes(b"x")
    (root.path / "memo.xyz").write_text("x")
    st = scan_root(cfg, conn, root)
    assert st.created == 3 and st.seen == 3  # memo.xyz too: archived with a name-only note; ~$ lock file skipped
    row = _doc(conn, "영업/A식품/구매 지침.docx")
    note = cfg.vault / row["note_path"]
    # in the target root the folders are the 분류 tree: the note is filed under the same folders (no root prefix)
    assert note.exists() and row["note_path"] == "영업/A식품/구매 지침 (docx).md" and row["class_dir"] == "영업/A식품"
    other = _doc(conn, "memo.xyz")
    assert other["status"] == "ok" and other["note_path"] == "문서함/memo (xyz).md"
    assert "이름으로만 찾습니다" in (cfg.vault / other["note_path"]).read_text(encoding="utf-8")
    fm = read_frontmatter(note)
    assert fm["source_rel"] == "영업/A식품/구매 지침.docx" and fm["author"] == "김철수"
    assert fm["sha256"] == sha256_file(root.path / "영업/A식품/구매 지침.docx")
    text = note.read_text(encoding="utf-8")
    assert "[원본 열기](<file://" in text and "# 1. 구매 승인 기준" in text
    # second scan: nothing to do
    st2 = scan_root(cfg, conn, root)
    assert st2.unchanged == 3 and st2.created == 0


def test_scan_detects_change_move_and_missing(env):
    cfg, conn = env
    root = cfg.roots[0]
    a = make_docx(root.path / "a.docx")
    b = make_pptx(root.path / "b.pptx")
    scan_root(cfg, conn, root)
    a_id = _doc(conn, "a.docx")["doc_id"]
    old_note = cfg.vault / _doc(conn, "a.docx")["note_path"]
    # move/rename a, modify b, delete nothing yet
    (root.path / "sub").mkdir()
    os.rename(a, root.path / "sub" / "a2.docx")
    make_docx(b.with_suffix(".docx"), tracked=False)  # new file
    st = scan_root(cfg, conn, root)
    assert st.moved == 1 and st.created == 1
    moved = _doc(conn, "sub/a2.docx")
    assert moved["doc_id"] == a_id and not old_note.exists()
    assert (cfg.vault / moved["note_path"]).exists()
    assert read_frontmatter(cfg.vault / moved["note_path"])["source_rel"] == "sub/a2.docx"
    # delete b -> missing, note kept
    b_row = _doc(conn, "b.pptx")
    os.remove(b)
    st = scan_root(cfg, conn, root)
    assert st.missing == 1
    assert _doc(conn, "b.pptx")["status"] == "missing"
    assert read_frontmatter(cfg.vault / b_row["note_path"])["status"] == "missing"


def test_changed_content_bumps_revision(env):
    cfg, conn = env
    root = cfg.roots[0]
    p = root.path / "t.txt"
    p.write_text("첫 버전", encoding="utf-8")
    index_file(cfg, conn, root, p)
    p.write_text("두번째 버전 내용", encoding="utf-8")
    os.utime(p, (1, 2_000_000_000))
    out = index_file(cfg, conn, root, p)
    assert out.action == "updated"
    row = _doc(conn, "t.txt")
    assert row["revision"] == 2
    assert "두번째 버전" in (cfg.vault / row["note_path"]).read_text(encoding="utf-8")


def test_failed_conversion_recorded_for_review(env):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "bad.docx").write_bytes(b"PK\x03\x04 broken zip")  # a Word file that is damaged (not DRM)
    st = scan_root(cfg, conn, root)
    row = _doc(conn, "bad.docx")  # unreadable: archived anyway, found by name, listed for the user
    assert st.created == 1 and row["status"] == "warning" and "내용을 읽지 못함" in row["status_detail"]
    assert "이름으로만 찾습니다" in (cfg.vault / row["note_path"]).read_text(encoding="utf-8")
    assert conn.execute("SELECT COUNT(*) FROM review WHERE kind='convert_failed'").fetchone()[0] == 1
    scan_root(cfg, conn, root)  # a second scan does not pile up review entries
    assert conn.execute("SELECT COUNT(*) FROM review WHERE kind='convert_failed'").fetchone()[0] == 1


def test_watcher_event_handling(env):
    cfg, conn = env
    root = cfg.roots[0]
    p = make_docx(root.path / "w.docx")
    assert handle_path_event(cfg, conn, p) == "created"
    q = root.path / "renamed.docx"
    os.rename(p, q)
    assert handle_path_event(cfg, conn, q) == "moved"
    os.remove(q)
    assert handle_path_event(cfg, conn, q) == "missing"


def test_inbox_moves_into_root_and_empties_inbox(env):
    cfg, conn = env
    sub = cfg.inbox / "고객사A"
    sub.mkdir()
    make_docx(sub / "견적.docx")
    (sub / "단가표.xlsx").write_bytes(b"PK xlsx")       # not a document: travels with its folder, named note
    items = process_inbox(cfg, conn)
    assert [i.action for i in items] == ["moved"]        # the folder is one unit
    dst = Path(items[0].dst)
    assert dst == cfg.roots[0].path / "_신규" / "고객사A" and (dst / "견적.docx").exists() and (dst / "단가표.xlsx").exists()
    assert not sub.exists()                              # inbox emptied, the folder too
    row = conn.execute("SELECT * FROM documents WHERE rel_path=?", ("_신규/고객사A/견적.docx",)).fetchone()
    assert (cfg.vault / row["note_path"]).exists()
    xl = conn.execute("SELECT * FROM documents WHERE rel_path=?", ("_신규/고객사A/단가표.xlsx",)).fetchone()
    assert xl["note_path"] == "문서함/_신규/고객사A/단가표 (xlsx).md"
    assert {r[0] for r in conn.execute("SELECT state FROM moves")} == {"done"}


def test_inbox_duplicate_and_failed_and_pending(env):
    cfg, conn = env
    make_docx(cfg.roots[0].path / "원본.docx")
    scan_root(cfg, conn, cfg.roots[0])
    shutil.copy(cfg.roots[0].path / "원본.docx", cfg.inbox / "복사본.docx")
    (cfg.inbox / "깨진.pptx").write_bytes(b"junk")
    items = {Path(i.path).name: i for i in process_inbox(cfg, conn)}
    assert items["복사본.docx"].action == "duplicate" and not (cfg.inbox / "복사본.docx").exists()
    # unreadable: archived anyway (name-only note), the inbox does not keep it
    assert items["깨진.pptx"].action == "moved" and (cfg.roots[0].path / "_신규" / "깨진.pptx").exists()
    assert process_inbox(cfg, conn) == []
    # pending (placer can't decide): archived and searchable in <target>/분류대기, listed for a better folder
    make_pptx(cfg.inbox / "애매.pptx")
    items = process_inbox(cfg, conn, placer=lambda c, k, s, r: Placement(None, 0.3, "확신 낮음"))
    parked = cfg.roots[0].path / "분류대기" / "애매.pptx"
    assert items[0].action == "pending" and parked.exists() and not (cfg.inbox / "애매.pptx").exists()
    row = conn.execute("SELECT * FROM documents WHERE rel_path='분류대기/애매.pptx'").fetchone()
    assert row["status"] == "ok" and (cfg.vault / row["note_path"]).exists()
    assert conn.execute("SELECT doc_id FROM review WHERE kind='classify' AND resolved=0").fetchone()[0] == row["doc_id"]


def test_inbox_waits_until_stable(env):
    cfg, conn = env
    cfg.stable_seconds = 10
    make_docx(cfg.inbox / "new.docx")
    assert process_inbox(cfg, conn, now=1000.0)[0].action == "waiting"
    assert process_inbox(cfg, conn, now=1005.0)[0].action == "waiting"
    assert process_inbox(cfg, conn, now=1011.0)[0].action == "moved"


def test_inbox_name_collision_and_unsafe_names(env):
    cfg, conn = env
    target = cfg.roots[0].path / "_신규"
    target.mkdir()
    (target / "a.txt").write_text("기존", encoding="utf-8")
    (cfg.inbox / "a.txt").write_text("새 파일 내용", encoding="utf-8")
    items = process_inbox(cfg, conn)
    assert Path(items[0].dst).name == "a (2).txt"
    assert (target / "a.txt").read_text(encoding="utf-8") == "기존"
    assert safe_name('con.txt') == "_con.txt" and safe_name('a:b#c|d?.txt') == "a_b_c_d_.txt"


def test_recover_interrupted_moves(env):
    cfg, conn = env
    src, dst = cfg.inbox / "x.txt", cfg.roots[0].path / "x.txt"
    dst.write_text("moved")
    conn.execute("INSERT INTO moves(batch_id, src, dst, state, ts) VALUES ('b', ?, ?, 'planned', 'now')", (str(src), str(dst)))
    assert recover_interrupted_moves(conn) == 1
    assert conn.execute("SELECT state FROM moves").fetchone()[0] == "done"



def test_a_drm_document_is_archived_by_name_and_counted_not_listed(env):
    """Company DRM wraps a document in its own container: never decrypted, found by name, counted on the screen
    instead of filling 확인이 필요한 문서 with hundreds of entries."""
    from docarchive.convert import DRM_NOTE, protected
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "기밀.docx").write_bytes(b"SCDSA002" + b"\x00" * 200)
    (root.path / "기밀.pdf").write_bytes(b"<DRM container>" + b"\x01" * 200)
    (root.path / "암호.pptx").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 200)
    scan_root(cfg, conn, root)
    assert DRM_NOTE in _doc(conn, "기밀.docx")["status_detail"] and DRM_NOTE in _doc(conn, "기밀.pdf")["status_detail"]
    assert "암호가 걸린 문서" in _doc(conn, "암호.pptx")["status_detail"]
    assert conn.execute("SELECT COUNT(*) FROM review WHERE kind='convert_failed' AND path LIKE '%기밀%'").fetchone()[0] == 0
    assert protected(root.path / "기밀.docx") == DRM_NOTE
