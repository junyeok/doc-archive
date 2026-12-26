from __future__ import annotations

import copy
from pathlib import Path

import pytest

from docarchive.config import Config, LLMConfig, Policy, Root
from docarchive.db import connect

KOREAN_FONT_CANDIDATES = [
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/AppleMyungjo.ttf",
    "C:/Windows/Fonts/malgun.ttf",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
]


def _usable_korean_font():
    from fpdf import FPDF
    for f in KOREAN_FONT_CANDIDATES:
        if not Path(f).exists():
            continue
        try:
            FPDF().add_font("K", fname=f)
            return f
        except Exception:
            continue
    return None


KOREAN_FONT = _usable_korean_font()
KOREAN_FONTS = [KOREAN_FONT] if KOREAN_FONT else []


def make_docx(path: Path, *, tracked=True, merged=True) -> Path:
    from docx import Document
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    d = Document()
    d.core_properties.author = "김철수"
    d.core_properties.title = "구매 지침"
    d.add_heading("1. 구매 승인 기준", level=1)
    d.add_paragraph("1회 구매가 200만 원을 초과하면 본부장 승인을 받는다.")
    d.add_paragraph("긴급 구매는 예외로 한다.", style="List Bullet")
    d.add_heading("1.1 세부 절차", level=2)
    p = d.add_paragraph("결재는 전자결재로 진행")
    if tracked:
        p._p.append(parse_xml(f'<w:ins {nsdecls("w")} w:id="1" w:author="a" w:date="2025-01-01T00:00:00Z">'
                              f'<w:r><w:t xml:space="preserve"> (추가된 문장)</w:t></w:r></w:ins>'))
        p._p.append(parse_xml(f'<w:del {nsdecls("w")} w:id="2" w:author="a" w:date="2025-01-01T00:00:00Z">'
                              f'<w:r><w:delText>삭제된 문장</w:delText></w:r></w:del>'))
    t = d.add_table(rows=3, cols=3)
    t.cell(0, 0).text, t.cell(0, 1).text, t.cell(0, 2).text = "구분", "승인권자", "비고"
    t.cell(1, 0).text, t.cell(1, 1).text, t.cell(1, 2).text = "일반", "팀장", "A-017"
    t.cell(2, 0).text, t.cell(2, 1).text = "긴급", "본부장"
    if merged:
        t.cell(2, 1).merge(t.cell(2, 2))
    d.add_paragraph("## 이건 제목이 아님 [[링크아님]] %%주석아님%%")
    d.save(path)
    return path


def make_pptx(path: Path) -> Path:
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    prs.core_properties.author = "김OO"
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "3분기 납품 일정"
    s1.placeholders[1].text = "고객 요청으로 납기 2주 당김"
    s1.notes_slide.notes_text_frame.text = "발표 메모: A식품 요청"
    s2 = prs.slides.add_slide(prs.slide_layouts[5])
    s2.shapes.title.text = "숨긴 슬라이드"
    s2._element.set("show", "0")
    s3 = prs.slides.add_slide(prs.slide_layouts[5])
    s3.shapes.title.text = "품목표"
    rows = s3.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    rows.cell(0, 0).text, rows.cell(0, 1).text = "품목", "수량"
    rows.cell(1, 0).text, rows.cell(1, 1).text = "A-017", "1,200"
    grp = s3.shapes.add_group_shape()
    tb = grp.shapes.add_textbox(Inches(1), Inches(4), Inches(3), Inches(1))
    tb.text_frame.text = "그룹 안 텍스트"
    prs.save(path)
    return path


def make_pdf(path: Path, pages: list[str]) -> Path:
    from fpdf import FPDF

    pdf = FPDF()
    font = next((f for f in KOREAN_FONTS if Path(f).exists()), None)
    if font:
        pdf.add_font("K", fname=font)
        pdf.set_font("K", size=12)
    else:
        pdf.set_font("Helvetica", size=12)
    for text in pages:
        pdf.add_page()
        if text:
            pdf.multi_cell(0, 8, text if font else text.encode("ascii", "replace").decode())
    pdf.set_author("PDF Author")
    pdf.output(str(path))
    return path


@pytest.fixture
def has_korean_font():
    return any(Path(f).exists() for f in KOREAN_FONTS)


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "문서함"
    root.mkdir()
    inbox = tmp_path / "입력"
    inbox.mkdir()
    cfg = Config(
        app_dir=tmp_path / "data",
        vault=tmp_path / "vault",
        roots=[Root(name="문서함", path=root, mode="target")],
        inbox=inbox,
        inbox_target_root="문서함",
        stable_seconds=0,
        convert_isolated=False,
        llm=LLMConfig(enabled=False),
        policy=Policy(),
    )
    conn = connect(cfg.db_path)
    yield cfg, conn
    conn.close()
