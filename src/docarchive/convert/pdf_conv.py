"""PDF -> one section per page with block anchors (^pN). Text layer first, OCR for image-only pages."""
from __future__ import annotations

import re
from pathlib import Path

import pdfplumber

from ..config import Policy
from ..paths import long_path
from .model import ConvertError, ConvertResult, Section, escape_md, md_table
from . import ocr as ocr_mod

MIN_TEXT_CHARS = 25


def _pdf_date(v) -> str | None:
    if not v:
        return None
    s = v.decode("latin-1", "ignore") if isinstance(v, bytes) else str(v)
    m = re.match(r"D?:?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?", s)
    if not m:
        return None
    y, mo, d, h, mi, se = (m.group(i) for i in range(1, 7))
    out = f"{y}-{mo or '01'}-{d or '01'}"
    if h:
        out += f"T{h}:{mi or '00'}:{se or '00'}"
    return out


def _meta_str(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bytes):
        for enc in ("utf-16", "utf-8", "latin-1"):
            try:
                return v.decode(enc).strip() or None
            except UnicodeDecodeError:
                continue
    s = str(v).strip()
    return s or None


def convert_pdf(path: Path, policy: Policy, ocr_engine: str = "none") -> ConvertResult:
    res = ConvertResult(converter="pdf")
    try:
        pdf = pdfplumber.open(long_path(path))
    except Exception as e:
        raise ConvertError(f"PDF를 열 수 없음(암호/손상?): {type(e).__name__}: {e}") from e
    engine = ocr_mod.get_engine(ocr_engine)
    need_ocr: list[int] = []
    ocr_done = 0
    with pdf:
        meta = pdf.metadata or {}
        res.title = _meta_str(meta.get("Title"))
        res.author = _meta_str(meta.get("Author"))
        res.created = _pdf_date(meta.get("CreationDate"))
        res.modified = _pdf_date(meta.get("ModDate"))
        for i, page in enumerate(pdf.pages, start=1):
            parts: list[str] = [f"p.{i} ^p{i}"]
            try:
                tables = page.find_tables()
            except Exception:
                tables = []
                res.warnings.append(f"p.{i} 표 찾기 오류(표 글자는 본문으로 둠)")
            # extract tables first; only cells of tables that came out well are removed from the running text,
            # so text inside a table frame but outside any cell, or in a table that failed, is never lost
            table_mds: list[str] = []
            cell_boxes: list[tuple] = []
            for t in tables:
                try:
                    rows = t.extract()
                except Exception as e:
                    res.warnings.append(f"p.{i} 표 추출 실패({type(e).__name__}) — 본문 텍스트로 둠")
                    continue
                tm = md_table([[escape_md(c or "") for c in r] for r in rows])
                if not tm:
                    continue
                table_mds.append(tm)
                cell_boxes += [c for c in (t.cells or []) if c]

            def outside(obj, _b=cell_boxes):
                if obj.get("object_type") != "char":
                    return True
                x0, top, x1, bottom = obj.get("x0", 0), obj.get("top", 0), obj.get("x1", 0), obj.get("bottom", 0)
                cx, cy = (x0 + x1) / 2, (top + bottom) / 2
                for bx0, btop, bx1, bbottom in _b:  # same test pdfplumber uses to put a char in a cell
                    if bx0 <= cx < bx1 and btop <= cy < bbottom:
                        return False
                return True

            try:
                text = (page.filter(outside).extract_text() if cell_boxes else page.extract_text()) or ""
            except Exception as e:
                text = ""
                res.warnings.append(f"p.{i} 텍스트 추출 오류: {type(e).__name__}")
            full_chars = len(page.chars)
            bad = text.count("\ufffd")
            if bad and bad > len(text) * 0.05:
                res.warnings.append(f"p.{i} 깨진 글자 많음({bad}자)")
            if text.strip():
                parts.append(escape_md(text.strip()))
            for tm in table_mds:
                parts += ["", tm]
            if full_chars < MIN_TEXT_CHARS and page.images:
                if engine is not None:
                    try:
                        ocr_text = engine.ocr_pdf_page(path, i - 1)
                        if ocr_text.strip():
                            parts.append("> [!note] OCR로 읽은 쪽")
                            parts.append(escape_md(ocr_text.strip()))
                            ocr_done += 1
                        else:
                            need_ocr.append(i)
                    except Exception as e:
                        need_ocr.append(i)
                        res.warnings.append(f"p.{i} OCR 실패: {type(e).__name__}")
                else:
                    need_ocr.append(i)
            res.sections.append(Section(md="\n\n".join(parts), loc={"page": i}, anchor=f"^p{i}"))
    if need_ocr:
        pages = ", ".join(f"p.{n}" for n in need_ocr[:20]) + (" …" if len(need_ocr) > 20 else "")
        res.warnings.append(f"글자 없는 스캔 쪽 {len(need_ocr)}개({pages}) — OCR {'실패' if engine else '미설정'}")
    if ocr_done:
        res.excluded.append(f"OCR로 읽은 쪽 {ocr_done}개(오인식 가능)")
    return res
