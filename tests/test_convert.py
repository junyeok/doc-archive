from pathlib import Path

import pytest

from docarchive.config import Config, Policy
from docarchive.convert import ConvertError, convert_file, convert_in_process
from docarchive.convert.model import escape_md_line, md_table
from docarchive.convert.txt_conv import decode_text

from conftest import make_docx, make_pdf, make_pptx


def test_docx_headings_lists_tables_tracked(tmp_path):
    r = convert_in_process(make_docx(tmp_path / "a.docx"), Policy())
    assert r.author == "김철수" and r.title == "구매 지침"
    heads = [(s.heading, s.level) for s in r.sections]
    assert ("1. 구매 승인 기준", 1) in heads and ("1.1 세부 절차", 2) in heads
    body = r.plain_text()
    assert "200만 원을 초과" in body
    assert "- 긴급 구매는 예외" in body
    assert "(추가된 문장)" in body          # inserted text kept
    assert "삭제된 문장" not in body        # deleted text dropped
    assert any("변경 추적 삭제" in e for e in r.excluded)
    assert "| 구분 | 승인권자 | 비고 |" in body and "A-017" in body
    assert any("병합 셀" in w for w in r.warnings)
    # source text must not become Obsidian syntax
    assert "\\## 이건 제목이 아님" in body and "\\[\\[링크아님\\]\\]" in body and "\\%\\%주석아님" in body


def test_pptx_slides_hidden_notes_tables_groups(tmp_path):
    r = convert_in_process(make_pptx(tmp_path / "a.pptx"), Policy())
    heads = [s.heading for s in r.sections]
    assert heads[0] == "슬라이드 01 · 3분기 납품 일정"
    assert all("숨긴" not in h for h in heads)
    assert heads[1].startswith("슬라이드 03")  # original numbering kept after skipping hidden slide 2
    assert r.sections[1].loc == {"slide": 3}
    assert "납기 2주 당김" in r.sections[0].md
    assert "### 발표자 노트" in r.sections[0].md and "A식품 요청" in r.sections[0].md
    assert "| 품목 | 수량 |" in r.sections[1].md and "그룹 안 텍스트" in r.sections[1].md
    assert any("숨긴 슬라이드 1장" in e for e in r.excluded)


def test_pptx_policy_include_hidden_exclude_notes(tmp_path):
    r = convert_in_process(make_pptx(tmp_path / "a.pptx"), Policy(include_hidden_slides=True, include_speaker_notes=False))
    assert any(s.heading.startswith("슬라이드 02") and "(숨김)" in s.heading for s in r.sections)
    assert "발표자 노트" not in r.plain_text()


def test_txt_encodings(tmp_path):
    p = tmp_path / "cp949.txt"
    p.write_bytes("출장비 정산 규정\n# 제목처럼 보이는 줄".encode("cp949"))
    r = convert_in_process(p, Policy())
    assert "출장비 정산 규정" in r.plain_text() and "\\# 제목처럼" in r.plain_text()
    assert decode_text("한글".encode("utf-8"))[1] == "utf-8"
    assert decode_text(b"\xef\xbb\xbf" + "한글".encode())[0] == "한글"
    assert decode_text("한글".encode("utf-16"))[0] == "한글"
    with pytest.raises(ConvertError):
        decode_text(b"\xff\xff\xfe\x81\x00\xc8")


def test_pdf_pages_and_scan_warning(tmp_path, has_korean_font):
    text = "구매 승인 기준 200만 원 초과 시 본부장 승인" if has_korean_font else "purchase approval over 2M"
    p = make_pdf(tmp_path / "a.pdf", [text, "second page content here for testing"])
    r = convert_in_process(p, Policy())
    assert [s.loc for s in r.sections] == [{"page": 1}, {"page": 2}]
    assert r.sections[0].anchor == "^p1" and r.sections[0].md.startswith("p.1 ^p1")
    assert ("200만 원" if has_korean_font else "approval") in r.sections[0].md
    assert r.author == "PDF Author"


def test_corrupt_files_raise(tmp_path):
    for ext in (".docx", ".pptx", ".pdf"):
        p = tmp_path / f"bad{ext}"
        p.write_bytes(b"not a real file")
        with pytest.raises(ConvertError):
            convert_in_process(p, Policy())


def test_legacy_without_libreoffice(tmp_path):
    p = tmp_path / "old.doc"
    p.write_bytes(b"\xd0\xcf\x11\xe0")
    with pytest.raises(ConvertError, match="LibreOffice"):
        convert_in_process(p, Policy(), soffice="/nonexistent/soffice")


def test_isolated_worker_roundtrip(tmp_path, env):
    cfg, _ = env
    cfg.convert_isolated = True
    r = convert_file(make_docx(tmp_path / "w.docx"), cfg)
    assert any(s.heading == "1. 구매 승인 기준" for s in r.sections)
    bad = tmp_path / "bad.pptx"
    bad.write_bytes(b"xx")
    with pytest.raises(ConvertError):
        convert_file(bad, cfg)


def test_escape_and_table_helpers():
    assert escape_md_line("# x") == "\\# x"
    assert escape_md_line("---") == "\\---"
    assert escape_md_line("> quote") == "\\> quote"
    t = md_table([["a", "b|c"], ["1\n2", None]])
    assert "b\\|c" in t and "1<br>2" in t
