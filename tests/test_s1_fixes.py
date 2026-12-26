"""Regression tests for stage S1 (collection, conversion, notes). Test names carry the finding id."""
import os
import sys
import unicodedata
from pathlib import Path

import pytest

from docarchive import paths as paths_mod
from docarchive.config import Config, LLMConfig, Policy, Root, validate
from docarchive.convert import convert_in_process
from docarchive.convert.model import escape_md_line
from docarchive.ingest import inbox as inbox_mod
from docarchive.ingest import pipeline as pipeline_mod
from docarchive.ingest import scanner as scanner_mod
from docarchive.ingest.inbox import process_inbox, recover_interrupted_moves
from docarchive.ingest.pipeline import index_file
from docarchive.ingest.scanner import scan_root
from docarchive.paths import FileChanged, rel_posix, safe_filename, safe_move, sha256_file, strip_long

from conftest import make_docx, make_pptx


def _doc(conn, rel):
    return conn.execute("SELECT * FROM documents WHERE rel_path=?", (rel,)).fetchone()


def _cfg(tmp_path, roots, inbox, target=None):
    return Config(app_dir=tmp_path / "data", vault=tmp_path / "vault", roots=roots, inbox=inbox,
                  inbox_target_root=target, llm=LLMConfig())


# ---------------------------------------------------------------- R1 inbox overlapping a root

def test_r1_config_rejects_inbox_equal_or_above_root(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    with pytest.raises(ValueError):
        validate(_cfg(tmp_path, [Root("a", root, "target")], root))
    with pytest.raises(ValueError):
        validate(_cfg(tmp_path, [Root("a", root, "target")], tmp_path))  # root inside inbox
    cfg = _cfg(tmp_path, [Root("a", root, "target")], root / "입력")  # inbox inside root is fine
    validate(cfg)
    assert cfg.inbox_target_root == "a"


def test_r1_duplicate_check_never_matches_the_file_itself(env):
    cfg, conn = env
    root = cfg.roots[0]
    f = root.path / "only.txt"
    f.write_text("유일한 원본", encoding="utf-8")
    scan_root(cfg, conn, root)
    assert inbox_mod._existing_copy(cfg, conn, f, sha256_file(f)) is None
    assert f.exists()


# ---------------------------------------------------------------- R2 file re-saved mid-processing

def test_r2_inbox_file_changed_before_move_is_left_alone(env):
    cfg, conn = env
    src = cfg.inbox / "보고.txt"
    src.write_text("첫 버전", encoding="utf-8")

    def placer(cfg_, conn_, path, result):
        path.write_text("두 번째 버전, 길이도 다름", encoding="utf-8")  # user saves again
        return inbox_mod.Placement(rel_dir="_신규")

    items = process_inbox(cfg, conn, placer)
    assert items[0].action == "waiting"
    assert src.read_text(encoding="utf-8").startswith("두 번째")
    assert not list(cfg.roots[0].path.rglob("보고*.txt"))
    items = process_inbox(cfg, conn)  # next round: the new version goes through
    assert items[0].action == "moved"
    row = _doc(conn, "_신규/보고.txt")
    text = " ".join(r["text"] for r in conn.execute("SELECT text FROM sections WHERE doc_id=?", (row["doc_id"],)))
    assert "두 번째" in text


def test_r2_inbox_duplicate_not_deleted_if_changed(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("같은 내용", encoding="utf-8")
    scan_root(cfg, conn, root)
    src = cfg.inbox / "a.txt"
    src.write_text("같은 내용", encoding="utf-8")
    real = inbox_mod._existing_copy

    def racing(*a, **k):
        hit = real(*a, **k)
        src.write_text("같은 내용 + 새로 고친 줄", encoding="utf-8")
        return hit

    monkeypatch.setattr(inbox_mod, "_existing_copy", racing)
    items = process_inbox(cfg, conn)
    assert items[0].action == "waiting" and src.exists()


def test_r2_index_file_rejects_text_from_older_bytes(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    f = root.path / "a.txt"
    f.write_text("옛 본문", encoding="utf-8")
    real = pipeline_mod.convert_file

    def convert_then_save(path, cfg_):
        res = real(path, cfg_)
        f.write_text("새 본문이 더 길다", encoding="utf-8")
        return res

    monkeypatch.setattr(pipeline_mod, "convert_file", convert_then_save)
    with pytest.raises(FileChanged):
        index_file(cfg, conn, root, f)
    assert _doc(conn, "a.txt") is None
    monkeypatch.setattr(pipeline_mod, "convert_file", real)
    assert scan_root(cfg, conn, root).created == 1
    secs = conn.execute("SELECT text FROM sections WHERE doc_id=?", (_doc(conn, "a.txt")["doc_id"],)).fetchall()
    assert any("새 본문" in s["text"] for s in secs)


# ---------------------------------------------------------------- R4 cross-volume move

def test_r4_cross_volume_source_delete_failure_leaves_no_copy(tmp_path, monkeypatch):
    src = tmp_path / "a" / "x.txt"
    src.parent.mkdir()
    src.write_text("data")
    dst = tmp_path / "b" / "x.txt"
    monkeypatch.setattr(paths_mod, "same_device", lambda a, b: False)
    real_remove = os.remove

    def remove(p, *a, **k):
        if strip_long(str(p)) == str(src):
            raise PermissionError("locked")
        return real_remove(p, *a, **k)

    monkeypatch.setattr(os, "remove", remove)
    with pytest.raises(PermissionError):
        safe_move(src, dst, sha256_file(src))
    assert src.exists() and not dst.exists()
    assert not list((tmp_path / "b").glob("*"))


def test_r4_recover_finishes_copy_that_was_not_cleaned(env):
    cfg, conn = env
    src, dst = cfg.inbox / "x.txt", cfg.roots[0].path / "x.txt"
    src.write_text("same")
    dst.write_text("same")
    conn.execute("INSERT INTO moves(batch_id, src, dst, sha256, state, ts) VALUES ('b', ?, ?, ?, 'planned', 'now')",
                 (str(src), str(dst), sha256_file(src)))
    assert recover_interrupted_moves(conn) == 1
    assert not src.exists() and dst.exists()
    assert conn.execute("SELECT state FROM moves").fetchone()["state"] == "done"


# ---------------------------------------------------------------- R5 index failure after move

def test_r5_index_failure_after_move_is_reported(env, monkeypatch):
    cfg, conn = env
    (cfg.inbox / "a.txt").write_text("본문", encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(inbox_mod, "index_file", boom)
    items = process_inbox(cfg, conn)
    assert items[0].action == "moved" and Path(items[0].dst).exists()
    assert conn.execute("SELECT count(*) FROM review WHERE kind='index_failed'").fetchone()[0] == 1
    monkeypatch.undo()
    assert scan_root(cfg, conn, cfg.roots[0]).created == 1


# ---------------------------------------------------------------- R7 long names keep the extension

def test_r7_long_filename_keeps_extension(env):
    cfg, conn = env
    long_name = "가" * 130 + ".txt"
    assert safe_filename(long_name).endswith(".txt") and len(safe_filename(long_name)) <= 120
    (cfg.inbox / long_name).write_text("긴 이름", encoding="utf-8")
    items = process_inbox(cfg, conn)
    assert items[0].action == "moved" and items[0].dst.endswith(".txt")
    st = scan_root(cfg, conn, cfg.roots[0])
    assert st.missing == 0 and st.unchanged == 1


# ---------------------------------------------------------------- R8 inbox target must be a target root

def test_r8_inbox_target_must_be_target_mode(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with pytest.raises(ValueError):
        validate(_cfg(tmp_path, [Root("a", a, "link")], tmp_path / "in"))
    with pytest.raises(ValueError):
        validate(_cfg(tmp_path, [Root("a", a, "link"), Root("b", b, "target")], tmp_path / "in", target="a"))
    cfg = _cfg(tmp_path, [Root("a", a, "link"), Root("b", b, "target")], tmp_path / "in")
    validate(cfg)
    assert cfg.inbox_target_root == "b"


# ---------------------------------------------------------------- R9 all duplicate candidates

def test_r9_duplicate_found_even_if_first_candidate_vanished(env):
    cfg, conn = env
    root = cfg.roots[0]
    for n in ("a.txt", "b.txt"):
        (root.path / n).write_text("중복 내용", encoding="utf-8")
        index_file(cfg, conn, root, root.path / n)
    (root.path / "a.txt").unlink()  # DB still says ok
    (cfg.inbox / "c.txt").write_text("중복 내용", encoding="utf-8")
    items = process_inbox(cfg, conn)
    assert items[0].action == "duplicate" and items[0].dst.endswith("b.txt")


# ---------------------------------------------------------------- R10 atomic index

def test_r10_failure_inside_index_rolls_back(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    make_docx(root.path / "a.docx")

    def boom(conn_, doc_id):
        raise RuntimeError("index crashed")

    monkeypatch.setattr(pipeline_mod, "_notify", boom)
    st = scan_root(cfg, conn, root)
    assert st.errors and _doc(conn, "a.docx") is None
    assert conn.execute("SELECT count(*) FROM sections").fetchone()[0] == 0
    assert not list(cfg.vault.rglob("*.md"))  # no orphan note
    monkeypatch.undo()
    assert scan_root(cfg, conn, root).created == 1
    assert conn.execute("SELECT count(*) FROM sections").fetchone()[0] > 0


# ---------------------------------------------------------------- R11 rename + same-size edit

def test_r11_rename_with_same_size_edit_refreshes_text(env):
    cfg, conn = env
    root = cfg.roots[0]
    f = root.path / "a.txt"
    f.write_text("A" * 200, encoding="utf-8")
    scan_root(cfg, conn, root)
    doc_id = _doc(conn, "a.txt")["doc_id"]
    g = root.path / "b.txt"
    os.rename(f, g)
    with open(g, "r+", encoding="utf-8") as fh:  # same inode, same size, new bytes
        fh.write("B" * 200)
    st0 = os.stat(g)
    os.utime(g, ns=(st0.st_atime_ns, st0.st_mtime_ns + 5_000_000_000))
    st = scan_root(cfg, conn, root)
    assert st.moved == 1
    row = _doc(conn, "b.txt")
    assert row["doc_id"] == doc_id
    text = conn.execute("SELECT group_concat(text) t FROM sections WHERE doc_id=?", (doc_id,)).fetchone()["t"]
    assert "BBBB" in text and "AAAA" not in text


# ---------------------------------------------------------------- R12 long paths (string level)

def test_r12_long_prefix_roundtrip():
    lw = paths_mod._long_win
    assert lw("C:\\a\\b") == "\\\\?\\C:\\a\\b"
    assert lw("\\\\srv\\share\\x") == "\\\\?\\UNC\\srv\\share\\x"
    assert strip_long(lw("C:\\a\\b")) == "C:\\a\\b"
    assert strip_long(lw("\\\\srv\\share\\x")) == "\\\\srv\\share\\x"
    assert lw("\\\\?\\C:\\x") == "\\\\?\\C:\\x"


# ---------------------------------------------------------------- R13 unreadable folder

@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_r13_unreadable_folder_is_not_missing(env):
    cfg, conn = env
    root = cfg.roots[0]
    sub = root.path / "잠김"
    sub.mkdir()
    (sub / "a.txt").write_text("안쪽", encoding="utf-8")
    scan_root(cfg, conn, root)
    os.chmod(sub, 0)
    try:
        st = scan_root(cfg, conn, root)
    finally:
        os.chmod(sub, 0o755)
    assert st.missing == 0 and any("폴더를 읽을 수 없음" in e for e in st.errors)
    assert _doc(conn, "잠김/a.txt")["status"] == "ok"


# ---------------------------------------------------------------- R14 locked file during move detection

def test_r14_locked_new_file_does_not_abort_scan(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "old.txt").write_text("1234567890", encoding="utf-8")
    scan_root(cfg, conn, root)
    (root.path / "old.txt").unlink()
    (root.path / "locked.txt").write_text("abcdefghij", encoding="utf-8")  # same size as the vanished doc
    (root.path / "other.txt").write_text("다른 새 문서", encoding="utf-8")
    real = scanner_mod.sha256_file

    def sha(p, *a, **k):
        if Path(p).name == "locked.txt":
            raise PermissionError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(scanner_mod, "sha256_file", sha)
    st = scan_root(cfg, conn, root)
    assert st.created == 1 and st.missing == 0 and st.errors
    assert _doc(conn, "other.txt") is not None


# ---------------------------------------------------------------- R15 missing keeps the reason

def test_r15_missing_then_back_restores_warning_reason(env, tmp_path):
    cfg, conn = env
    root = cfg.roots[0]
    f = make_docx(root.path / "a.docx")  # merged table -> warning
    scan_root(cfg, conn, root)
    before = _doc(conn, "a.docx")
    assert before["status"] == "warning" and before["status_detail"]
    parked = tmp_path / "a.docx"
    os.rename(f, parked)
    scan_root(cfg, conn, root)
    assert _doc(conn, "a.docx")["status"] == "missing"
    assert _doc(conn, "a.docx")["status_detail"] == before["status_detail"]
    os.rename(parked, root.path / "a2.docx")
    scan_root(cfg, conn, root)
    after = _doc(conn, "a2.docx")
    assert after["doc_id"] == before["doc_id"] and after["status"] == "warning"
    assert after["status_detail"] == before["status_detail"]


def test_r15_failed_doc_comes_back_failed(env, tmp_path):
    cfg, conn = env
    root = cfg.roots[0]
    bad = root.path / "bad.docx"
    bad.write_bytes(b"not a zip")
    scan_root(cfg, conn, root)
    parked = tmp_path / "bad.docx"
    os.rename(bad, parked)
    scan_root(cfg, conn, root)
    os.rename(parked, root.path / "bad2.docx")
    scan_root(cfg, conn, root)
    row = _doc(conn, "bad2.docx")  # still unreadable after coming back: archived by name, still listed
    assert row["status"] == "warning" and "내용을 읽지 못함" in row["status_detail"]


# ---------------------------------------------------------------- R16 deleted notes come back

def test_r16_deleted_note_is_regenerated(env):
    cfg, conn = env
    root = cfg.roots[0]
    make_pptx(root.path / "p.pptx")
    scan_root(cfg, conn, root)
    note = cfg.vault / _doc(conn, "p.pptx")["note_path"]
    original = note.read_text(encoding="utf-8")
    note.unlink()
    st = scan_root(cfg, conn, root)
    assert st.unchanged == 1 and note.exists()
    assert note.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------- R17 NFD names are kept as-is

def test_r17_rel_posix_keeps_normalization():
    nfd = unicodedata.normalize("NFD", "보고서.docx")
    assert rel_posix(Path("/r"), Path("/r") / nfd) == nfd


# ---------------------------------------------------------------- converters

def test_r18_hidden_slide_false_value(tmp_path):
    from pptx import Presentation
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "숨김 false"
    s._element.set("show", "false")
    prs.save(tmp_path / "h.pptx")
    res = convert_in_process(tmp_path / "h.pptx", Policy())
    assert not res.sections and any("숨긴 슬라이드" in e for e in res.excluded)


def test_r19_failed_table_keeps_its_text(tmp_path, monkeypatch):
    import pdfplumber.table
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(0, 8, "Intro paragraph before table")
    with pdf.table() as t:
        for r in [["ItemName", "Qty"], ["WidgetA", "1200"]]:
            row = t.row()
            for c in r:
                row.cell(c)
    pdf.output(str(tmp_path / "t.pdf"))
    cfg = Policy()
    ok = convert_in_process(tmp_path / "t.pdf", cfg)
    assert "| WidgetA | 1200 |" in ok.sections[0].md and ok.sections[0].md.count("WidgetA") == 1

    def broken(self, *a, **k):
        raise RuntimeError("bad table")

    monkeypatch.setattr(pdfplumber.table.Table, "extract", broken)
    res = convert_in_process(tmp_path / "t.pdf", cfg)
    assert "WidgetA" in res.sections[0].md and any("표 추출 실패" in w for w in res.warnings)


def test_r20_links_images_html_are_literal():
    assert escape_md_line("![그림](a.png)") == "!\\[그림]\\(a.png)" or "]\\(" in escape_md_line("![그림](a.png)")
    assert "]\\(" in escape_md_line("[여기](http://x)")
    assert escape_md_line("<img src=x>").startswith("\\<img")
    assert "\\<TBD>" in escape_md_line("값: <TBD>")
    assert escape_md_line("3 < 5") == "3 < 5"


def test_r21_two_line_slide_title_kept(tmp_path):
    from pptx import Presentation
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "사업 제안서\n(2025년 3분기 개정)"
    prs.save(tmp_path / "t.pptx")
    res = convert_in_process(tmp_path / "t.pptx", Policy())
    assert res.sections[0].heading == "슬라이드 01 · 사업 제안서 (2025년 3분기 개정)"


def _docx_with_xml(path: Path, *xml_blocks: str) -> Path:
    from docx import Document
    from docx.oxml import parse_xml
    d = Document()
    d.add_paragraph("앞 문단")
    body = d.element.body
    for x in xml_blocks:
        body.insert(len(body) - 1, parse_xml(x))
    d.save(path)
    return path


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


def test_r22_content_controls_are_read_and_toc_skipped(tmp_path):
    f = _docx_with_xml(
        tmp_path / "sdt.docx",
        f'<w:sdt {W}><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj></w:sdtPr>'
        f'<w:sdtContent><w:p><w:r><w:t>목차항목</w:t></w:r></w:p></w:sdtContent></w:sdt>',
        f'<w:sdt {W}><w:sdtPr/><w:sdtContent><w:p><w:r><w:t>컨트롤 안 문단</w:t></w:r></w:p></w:sdtContent></w:sdt>',
        f'<w:tbl {W}><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid><w:tr>'
        f'<w:tc><w:sdt><w:sdtPr/><w:sdtContent><w:p><w:r><w:t>셀 안 컨트롤</w:t></w:r></w:p></w:sdtContent></w:sdt></w:tc>'
        f'<w:sdt><w:sdtPr/><w:sdtContent><w:tc><w:p><w:r><w:t>컨트롤 셀</w:t></w:r></w:p></w:tc></w:sdtContent></w:sdt>'
        f'</w:tr></w:tbl>',
    )
    res = convert_in_process(f, Policy())
    md = res.plain_text()
    assert "컨트롤 안 문단" in md and "셀 안 컨트롤" in md and "컨트롤 셀" in md
    assert "목차항목" not in md and any("자동 목차" in e for e in res.excluded)


def test_docx_text_box_not_duplicated(tmp_path):
    box = '<w:txbxContent><w:p><w:r><w:t>상자글</w:t></w:r></w:p></w:txbxContent>'
    f = _docx_with_xml(
        tmp_path / "box.docx",
        f'<w:p {W} {MC}><w:r><mc:AlternateContent><mc:Choice Requires="wps">{box}</mc:Choice>'
        f'<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:r></w:p>',
    )
    md = convert_in_process(f, Policy()).plain_text()
    assert md.count("상자글") == 1


# ---------------------------------------------------------------- R23 one review item per failing doc

def test_r23_repeated_failure_one_review_item(env):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "bad.docx").write_bytes(b"PK\x03\x04 damaged")  # damaged Word file (a non-zip one is taken for DRM)
    for _ in range(3):
        scan_root(cfg, conn, root)
    n = conn.execute("SELECT count(*) FROM review WHERE kind='convert_failed' AND resolved=0").fetchone()[0]
    assert n == 1
    make_docx(root.path / "bad.docx")  # fixed by the user
    scan_root(cfg, conn, root)
    assert conn.execute("SELECT count(*) FROM review WHERE kind='convert_failed' AND resolved=0").fetchone()[0] == 0


def test_copy_failure_leaves_no_temp(tmp_path, monkeypatch):
    import shutil
    src = tmp_path / "a" / "x.txt"
    src.parent.mkdir()
    src.write_text("data")
    dst = tmp_path / "b" / "x.txt"
    monkeypatch.setattr(paths_mod, "same_device", lambda a, b: False)

    def partial_copy(s, d, *a, **k):
        Path(d).write_text("da")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", partial_copy)
    with pytest.raises(OSError):
        safe_move(src, dst)
    assert src.exists() and not list((tmp_path / "b").glob("*"))


# ================================================================ round 2

def test_n1_interrupt_after_source_delete_keeps_copy(tmp_path, monkeypatch):
    src = tmp_path / "a" / "x.txt"
    src.parent.mkdir()
    src.write_text("data")
    dst = tmp_path / "b" / "x.txt"
    monkeypatch.setattr(paths_mod, "same_device", lambda a, b: False)
    real_remove = os.remove

    def remove_then_interrupt(p, *a, **k):
        real_remove(p, *a, **k)
        if strip_long(str(p)) == str(src):
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "remove", remove_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        safe_move(src, dst, sha256_file(src))
    assert dst.exists() and dst.read_text() == "data"


def test_r2_source_replaced_with_same_size_and_time_is_kept(tmp_path, monkeypatch):
    import shutil
    src = tmp_path / "a" / "x.txt"
    src.parent.mkdir()
    src.write_text("old1")
    st = os.stat(src)
    dst = tmp_path / "b" / "x.txt"
    monkeypatch.setattr(paths_mod, "same_device", lambda a, b: False)
    real_copy = shutil.copy2

    def copy_then_replace(s, d, *a, **k):
        real_copy(s, d, *a, **k)
        tmp = src.with_name("save.tmp")
        tmp.write_text("new2")  # same size
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, src)  # editor-style save: new inode

    monkeypatch.setattr(shutil, "copy2", copy_then_replace)
    with pytest.raises(FileChanged):
        safe_move(src, dst)
    assert src.read_text() == "new2" and not dst.exists()


def test_n2_unsettled_move_source_is_not_ingested_again(env, monkeypatch):
    cfg, conn = env
    src, dst = cfg.inbox / "x.txt", cfg.roots[0].path / "x.txt"
    src.write_text("same")
    dst.write_text("same")
    conn.execute("INSERT INTO moves(batch_id, src, dst, sha256, state, ts) VALUES ('b', ?, ?, ?, 'planned', 'now')",
                 (str(src), str(dst), sha256_file(src)))
    real = inbox_mod.sha256_file

    def sha(p, *a, **k):
        if str(p) == str(dst):
            raise PermissionError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(inbox_mod, "sha256_file", sha)
    assert recover_interrupted_moves(conn) == 0
    items = process_inbox(cfg, conn)
    assert items[0].action == "waiting" and src.exists()
    assert not (cfg.roots[0].path / "_신규").exists()


def test_n3_failed_relocate_puts_note_back(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("본문", encoding="utf-8")
    scan_root(cfg, conn, root)
    old_note = cfg.vault / _doc(conn, "a.txt")["note_path"]
    os.rename(root.path / "a.txt", root.path / "b.txt")

    def boom(conn_, doc_id):
        raise RuntimeError("index crashed")

    monkeypatch.setattr(pipeline_mod, "_notify", boom)
    scan_root(cfg, conn, root)
    assert _doc(conn, "a.txt") is not None and old_note.exists()
    assert len(list(cfg.vault.rglob("*.md"))) == 1


def test_r9_locked_first_candidate_does_not_hide_duplicate(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    for n in ("a.txt", "b.txt"):
        (root.path / n).write_text("중복 내용", encoding="utf-8")
        index_file(cfg, conn, root, root.path / n)
    real = inbox_mod.sha256_file

    def sha(p, *a, **k):
        if Path(p).name == "a.txt":
            raise PermissionError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(inbox_mod, "sha256_file", sha)
    (cfg.inbox / "c.txt").write_text("중복 내용", encoding="utf-8")
    items = process_inbox(cfg, conn)
    assert items[0].action == "duplicate" and items[0].dst.endswith("b.txt")


def test_r11_extension_change_reconverts(env):
    from conftest import make_pdf
    cfg, conn = env
    root = cfg.roots[0]
    make_pdf(root.path / "x.txt", ["Quarterly delivery plan"])  # a PDF saved with the wrong extension
    scan_root(cfg, conn, root)
    os.rename(root.path / "x.txt", root.path / "x.pdf")
    st = scan_root(cfg, conn, root)
    row = _doc(conn, "x.pdf")
    assert st.moved == 1 and row["ext"] == ".pdf" and row["status"] in ("ok", "warning")
    text = conn.execute("SELECT group_concat(text) t FROM sections WHERE doc_id=?", (row["doc_id"],)).fetchone()["t"]
    assert "Quarterly delivery plan" in text


def test_r14_locked_note_keeps_missing_retryable(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("본문", encoding="utf-8")
    scan_root(cfg, conn, root)
    note = cfg.vault / _doc(conn, "a.txt")["note_path"]
    (root.path / "a.txt").unlink()

    def locked(*a, **k):
        raise PermissionError("note open in another app")

    monkeypatch.setattr(pipeline_mod, "set_note_status", locked)
    st = scan_root(cfg, conn, root)
    assert st.errors and _doc(conn, "a.txt")["status"] == "ok"
    monkeypatch.undo()
    scan_root(cfg, conn, root)
    assert _doc(conn, "a.txt")["status"] == "missing" and "status: missing" in note.read_text(encoding="utf-8")


def test_n4_grid_before_keeps_vertical_merge_column(tmp_path):
    tbl = (f'<w:tbl {W}><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/><w:gridCol/></w:tblGrid>'
           '<w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc>'
           '<w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc>'
           '<w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc></w:tr>'
           '<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>'
           '<w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>'
           '<w:tc><w:p><w:r><w:t>D</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    f = _docx_with_xml(tmp_path / "g.docx", tbl)
    md = convert_in_process(f, Policy()).plain_text()
    assert "|  | B | D |" in md


def test_n5_text_only_in_fallback_is_read(tmp_path):
    box = '<w:txbxContent><w:p><w:r><w:t>대체 상자글</w:t></w:r></w:p></w:txbxContent>'
    f = _docx_with_xml(
        tmp_path / "fb.docx",
        f'<w:p {W} {MC}><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing/></mc:Choice>'
        f'<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:r></w:p>',
    )
    assert convert_in_process(f, Policy()).plain_text().count("대체 상자글") == 1


def test_r20_reference_links_and_heading_html():
    from docarchive.paths import safe_heading
    assert "!\\[" in escape_md_line("![img][id]") and "]\\[" in escape_md_line("[글][id]")
    assert escape_md_line("[id]: http://x").startswith("\\[id]")
    assert "<img" not in safe_heading("제목 <img src=x>")


# ================================================================ round 3

def test_r3_new_file_under_source_name_after_delete_keeps_copy(tmp_path, monkeypatch):
    src = tmp_path / "a" / "x.txt"
    src.parent.mkdir()
    src.write_text("old version")
    dst = tmp_path / "b" / "x.txt"
    monkeypatch.setattr(paths_mod, "same_device", lambda a, b: False)
    real_remove = os.remove

    def remove_recreate_interrupt(p, *a, **k):
        real_remove(p, *a, **k)
        if strip_long(str(p)) == str(src):
            src.write_text("brand new")
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "remove", remove_recreate_interrupt)
    with pytest.raises(KeyboardInterrupt):
        safe_move(src, dst)
    assert dst.read_text() == "old version" and src.read_text() == "brand new"


def test_r3_only_candidate_locked_means_retry_not_second_copy(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("중복 내용", encoding="utf-8")
    scan_root(cfg, conn, root)
    real = inbox_mod.sha256_file

    def sha(p, *a, **k):
        if Path(p).name == "a.txt" and Path(p).parent == root.path:
            raise PermissionError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(inbox_mod, "sha256_file", sha)
    (cfg.inbox / "a.txt").write_text("중복 내용", encoding="utf-8")
    items = process_inbox(cfg, conn)
    assert items[0].action == "locked" and (cfg.inbox / "a.txt").exists()
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 1


def test_r3_recovery_retried_on_later_rounds(env, monkeypatch):
    cfg, conn = env
    src, dst = cfg.inbox / "x.txt", cfg.roots[0].path / "x.txt"
    src.write_text("same")
    dst.write_text("same")
    conn.execute("INSERT INTO moves(batch_id, src, dst, sha256, state, ts) VALUES ('b', ?, ?, ?, 'planned', 'now')",
                 (str(src), str(dst), sha256_file(src)))
    real = inbox_mod.sha256_file
    locked = {"on": True}

    def sha(p, *a, **k):
        if locked["on"] and str(p) == str(dst):
            raise PermissionError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(inbox_mod, "sha256_file", sha)
    assert process_inbox(cfg, conn)[0].action == "waiting"
    locked["on"] = False
    process_inbox(cfg, conn)
    assert not src.exists() and dst.exists()
    assert conn.execute("SELECT state FROM moves").fetchone()["state"] == "done"


def test_r3_inode_change_after_move_rehashes(env):
    cfg, conn = env
    root = cfg.roots[0]
    f = root.path / "a.txt"
    f.write_text("AAAA", encoding="utf-8")
    from docarchive.convert import convert_in_process
    st = os.stat(f)
    old_result, old_sha = convert_in_process(f, cfg.policy), sha256_file(f)
    tmp = root.path / "t.tmp"
    tmp.write_text("BBBB", encoding="utf-8")
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, f)  # same size, same time, new inode, new bytes
    index_file(cfg, conn, root, f, sha=old_sha, result=old_result,
               expect_sig=(st.st_size, st.st_mtime_ns, st.st_ino))
    text = conn.execute("SELECT group_concat(text) t FROM sections").fetchone()["t"]
    assert "BBBB" in text and _doc(conn, "a.txt")["sha256"] == sha256_file(f)


def test_r3_failed_missing_db_update_restores_note(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("본문", encoding="utf-8")
    scan_root(cfg, conn, root)
    note = cfg.vault / _doc(conn, "a.txt")["note_path"]
    (root.path / "a.txt").unlink()

    def boom(conn_, doc_id):
        raise RuntimeError("index crashed")

    monkeypatch.setattr(pipeline_mod, "_notify", boom)
    scan_root(cfg, conn, root)
    assert _doc(conn, "a.txt")["status"] == "ok" and "status: ok" in note.read_text(encoding="utf-8")


def test_r3_huge_grid_values_are_clamped(tmp_path):
    tbl = (f'<w:tbl {W}><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>'
           '<w:tr><w:trPr><w:gridBefore w:val="10000"/></w:trPr>'
           '<w:tc><w:tcPr><w:gridSpan w:val="99999"/></w:tcPr><w:p><w:r><w:t>X</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    md = convert_in_process(_docx_with_xml(tmp_path / "huge.docx", tbl), Policy()).plain_text()
    assert len(md) < 2000


def test_r3_breaks_kept_when_no_branch_has_text(tmp_path):
    f = _docx_with_xml(
        tmp_path / "br.docx",
        f'<w:p {W} {MC}><w:r><w:t>100</w:t></w:r><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:br/></mc:Choice>'
        f'<mc:Fallback><w:br/></mc:Fallback></mc:AlternateContent></w:r><w:r><w:t>200</w:t></w:r></w:p>',
    )
    md = convert_in_process(f, Policy()).plain_text()
    assert "100200" not in md and "100" in md and "200" in md


def test_r3_already_escaped_angle_not_doubled():
    assert escape_md_line("\\<img src=x>") == "\\<img src=x>"
    assert escape_md_line("\\\\<img src=x>") == "\\\\\\<img src=x>"


# ================================================================ round 4

def test_r4_wide_table_keeps_overflow_text(tmp_path):
    cells = "".join(f"<w:tc><w:p><w:r><w:t>C{i}</w:t></w:r></w:p></w:tc>" for i in range(70))
    tbl = f'<w:tbl {W}><w:tblPr/><w:tblGrid/><w:tr>{cells}</w:tr></w:tbl>'
    res = convert_in_process(_docx_with_xml(tmp_path / "wide.docx", tbl), Policy())
    assert "C69" in res.plain_text() and any("64열" in w for w in res.warnings)


def test_r4_backslash_run_is_linear():
    import time as _t
    t0 = _t.monotonic()
    escape_md_line("\\" * 40000)
    assert _t.monotonic() - t0 < 0.5


def test_r4_unstatable_candidate_means_retry(env, monkeypatch):
    cfg, conn = env
    root = cfg.roots[0]
    (root.path / "a.txt").write_text("중복 내용", encoding="utf-8")
    scan_root(cfg, conn, root)
    real_stat = os.stat
    target = str(root.path / "a.txt")

    def stat(p, *a, **k):
        if strip_long(str(p)) == target:
            raise PermissionError("share hiccup")
        return real_stat(p, *a, **k)

    (cfg.inbox / "a.txt").write_text("중복 내용", encoding="utf-8")
    monkeypatch.setattr(inbox_mod.os, "stat", stat)
    items = process_inbox(cfg, conn)
    assert items[0].action == "locked" and (cfg.inbox / "a.txt").exists()


def test_r4_recovery_waits_when_it_cannot_tell(env, monkeypatch):
    cfg, conn = env
    src, dst = cfg.inbox / "x.txt", cfg.roots[0].path / "x.txt"
    dst.write_text("same")
    conn.execute("INSERT INTO moves(batch_id, src, dst, sha256, state, ts) VALUES ('b', ?, ?, ?, 'planned', 'now')",
                 (str(src), str(dst), sha256_file(dst)))
    real_stat = os.stat

    def stat(p, *a, **k):
        if strip_long(str(p)) == str(src):
            raise PermissionError("offline")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(inbox_mod.os, "stat", stat)
    assert recover_interrupted_moves(conn) == 0
    assert conn.execute("SELECT state FROM moves").fetchone()["state"] == "planned"
