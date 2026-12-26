"""DOCX -> sections, keeping heading levels, lists, tables, footnotes; tracked changes accepted."""
from __future__ import annotations

import re
import zipfile
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from lxml import etree

from ..config import Policy
from ..paths import long_path
from .model import ConvertError, ConvertResult, Section, escape_md, md_table

_HEADING = re.compile(r"^(?:heading|제목)\s*(\d)$", re.I)
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
MC_ALT, MC_CHOICE, MC_FALLBACK = f"{{{MC_NS}}}AlternateContent", f"{{{MC_NS}}}Choice", f"{{{MC_NS}}}Fallback"
W_P, W_TBL, W_TR, W_TC, W_SDT = qn("w:p"), qn("w:tbl"), qn("w:tr"), qn("w:tc"), qn("w:sdt")
W_T, W_TAB, W_BR, W_CR = qn("w:t"), qn("w:tab"), qn("w:br"), qn("w:cr")
_WRAPPERS = (qn("w:customXml"), qn("w:smartTag"))


def _iso(dt) -> str | None:
    try:
        return dt.isoformat() if dt else None
    except Exception:
        return None


def _para_text(p_el) -> str:
    """Text as shown after accepting tracked changes: w:t (incl. w:ins) yes, w:delText no.
    Text boxes are stored twice (mc:Choice for new Word, mc:Fallback for old): the first branch that has
    text is used, so a box is neither doubled nor lost when only the fallback carries the text."""
    out: list[str] = []

    def walk(el):
        for ch in el:
            tag = ch.tag
            if tag == MC_ALT:
                start, first = len(out), None
                for branch in [c for c in ch if c.tag == MC_CHOICE] + [c for c in ch if c.tag == MC_FALLBACK]:
                    walk(branch)
                    got = out[start:]
                    del out[start:]
                    if first is None:
                        first = got
                    if "".join(got).strip():
                        first = got
                        break
                out.extend(first or [])  # no branch with text: keep the first one's breaks/tabs
                continue
            if tag == W_T:
                if ch.text:
                    out.append(ch.text)
            elif tag == W_TAB:
                out.append("\t")
            elif tag in (W_BR, W_CR):
                out.append("\n")
            else:
                walk(ch)

    walk(p_el)
    return "".join(out)


def _is_toc(sdt) -> bool:
    gal = sdt.find(f"{qn('w:sdtPr')}/{qn('w:docPartObj')}/{qn('w:docPartGallery')}")
    return gal is not None and "table of contents" in (gal.get(qn("w:val")) or "").lower()


def _blocks(parent, skipped: list | None = None):
    """Paragraphs and tables in reading order, looking inside content controls (w:sdt) and custom XML.
    Automatic tables of contents are skipped (they only repeat the headings)."""
    for ch in parent.iterchildren():
        tag = ch.tag
        if tag in (W_P, W_TBL):
            yield ch
        elif tag == W_SDT:
            if _is_toc(ch):
                if skipped is not None:
                    skipped.append("toc")
                continue
            content = ch.find(qn("w:sdtContent"))
            if content is not None:
                yield from _blocks(content, skipped)
        elif tag in _WRAPPERS:
            yield from _blocks(ch, skipped)


def _children(parent, want):
    """Direct children with tag `want`, also when wrapped in content controls (rows/cells inside w:sdt)."""
    for ch in parent.iterchildren():
        if ch.tag == want:
            yield ch
        elif ch.tag == W_SDT:
            content = ch.find(qn("w:sdtContent"))
            if content is not None:
                yield from _children(content, want)
        elif ch.tag in _WRAPPERS:
            yield from _children(ch, want)


def _heading_level(par: Paragraph) -> int:
    try:
        name = (par.style.name or "").strip()
    except Exception:
        name = ""
    m = _HEADING.match(name)
    if m:
        return max(1, min(6, int(m.group(1))))
    if name.lower() == "title" or name == "제목":
        return 1
    ppr = par._p.pPr
    if ppr is not None:
        ol = ppr.find(qn("w:outlineLvl"))
        if ol is not None:
            try:
                lvl = int(ol.get(qn("w:val"))) + 1
                if 1 <= lvl <= 6:
                    return lvl
            except (TypeError, ValueError):
                pass
    return 0


def _is_list(par: Paragraph) -> int:
    """Return list indent level+1 if numbered/bulleted, else 0."""
    ppr = par._p.pPr
    if ppr is None or ppr.numPr is None:
        try:
            if (par.style.name or "").lower().startswith("list"):
                return 1
        except Exception:
            pass
        return 0
    ilvl = ppr.numPr.ilvl
    try:
        return int(ilvl.val) + 1 if ilvl is not None else 1
    except Exception:
        return 1


def _cell_text(tc) -> str:
    out = []
    for b in _blocks(tc):
        if b.tag == W_P:
            out.append(_para_text(b))
        else:  # nested table: flatten so its words stay searchable
            rows, _ = _table_rows(b)
            out.append(" / ".join(" ; ".join(c for c in r if c) for r in rows))
    return "\n".join(out).strip()


MAX_COLS = 64  # a damaged file must not make us build huge rows


def _grid_skip(tr, name: str) -> int:
    trpr = tr.find(qn("w:trPr"))
    el = trpr.find(qn(name)) if trpr is not None else None
    try:
        return min(MAX_COLS, max(0, int(el.get(qn("w:val"))))) if el is not None else 0
    except (TypeError, ValueError):
        return 0


def _table_rows(tbl_el, overflow: list | None = None) -> tuple[list[list[str]], bool]:
    """Rows of cell texts. Merged cells repeat the same text (keeps every row searchable).
    Cells past MAX_COLS go to `overflow` so their words are kept outside the table."""
    merged = False
    rows: list[list[str]] = []
    above: dict[int, str] = {}
    for tr in _children(tbl_el, W_TR):
        before = _grid_skip(tr, "w:gridBefore")  # row starts later in the grid (leading cells omitted)
        cells: list[str] = [""] * before
        col = before
        for tc in _children(tr, W_TC):
            span, vmerge = 1, None
            tcpr = tc.find(qn("w:tcPr"))
            if tcpr is not None:
                gs = tcpr.find(qn("w:gridSpan"))
                if gs is not None:
                    try:
                        span = min(MAX_COLS, max(1, int(gs.get(qn("w:val")) or 1)))
                    except ValueError:
                        span = 1
                vm = tcpr.find(qn("w:vMerge"))
                if vm is not None:
                    vmerge = vm.get(qn("w:val")) or "continue"
            merged = merged or span > 1 or vmerge is not None
            text = above.get(col, "") if vmerge == "continue" else _cell_text(tc)
            if col >= MAX_COLS:
                if overflow is not None and text and text not in overflow:
                    overflow.append(text)
            for k in range(span):
                if col + k >= MAX_COLS:
                    break
                cells.append(text)
                above[col + k] = text
            col += span
        rows.append(cells[:MAX_COLS])
    return rows, merged


def _footnotes(path: Path) -> list[str]:
    try:
        with zipfile.ZipFile(long_path(path)) as z:
            if "word/footnotes.xml" not in z.namelist():
                return []
            root = etree.fromstring(z.read("word/footnotes.xml"))
    except Exception:
        return []
    notes = []
    for fn in root.findall(f"{{{W_NS}}}footnote"):
        if fn.get(f"{{{W_NS}}}type") in ("separator", "continuationSeparator"):
            continue
        text = "".join(t.text or "" for t in fn.iter(f"{{{W_NS}}}t")).strip()
        if text:
            notes.append(f"[{fn.get(f'{{{W_NS}}}id')}] {text}")
    return notes


def convert_docx(path: Path, policy: Policy) -> ConvertResult:
    try:
        doc = Document(long_path(path))
    except Exception as e:  # corrupt / encrypted / not really docx
        raise ConvertError(f"DOCX를 열 수 없음: {type(e).__name__}: {e}") from e

    res = ConvertResult(converter="docx")
    cp = doc.core_properties
    res.title = (cp.title or "").strip() or None
    res.author = (cp.author or "").strip() or None
    res.created = _iso(cp.created)
    res.modified = _iso(cp.modified)

    body = doc.element.body
    deleted = len(body.findall(".//" + qn("w:del")))
    if deleted:
        res.excluded.append(f"변경 추적 삭제 {deleted}건(수락본 기준)")

    cur = Section()
    lines: list[str] = []
    merged_tables = 0
    wide_tables = 0

    def flush():
        nonlocal cur, lines
        cur.md = "\n".join(lines).strip()
        if cur.heading or cur.md:
            res.sections.append(cur)
        cur, lines = Section(), []

    skipped: list[str] = []
    for child in _blocks(body, skipped):
        if child.tag == W_P:
            par = Paragraph(child, doc._body)
            text = _para_text(child).strip()
            level = _heading_level(par)
            if level and text:
                flush()
                cur = Section(heading=text.replace("\n", " "), level=level, anchor=None)
                continue
            if not text:
                if lines and lines[-1] != "":
                    lines.append("")
                continue
            indent = _is_list(par)
            body_txt = escape_md(text)
            if indent:
                lines.append("  " * (indent - 1) + "- " + body_txt.replace("\n", " "))
            else:
                lines.append(body_txt)
                lines.append("")
        elif child.tag == W_TBL:
            extra: list[str] = []
            rows, merged = _table_rows(child, extra)
            merged_tables += merged
            t = md_table([[escape_md(c) for c in r] for r in rows])
            if t:
                lines += ["", t, ""]
            if extra:
                lines += [escape_md(" / ".join(extra)), ""]
                wide_tables += 1
    flush()

    if skipped:
        res.excluded.append("자동 목차(제목과 중복)")
    notes = _footnotes(path)
    if notes:
        res.sections.append(Section(heading="각주", level=2, md="\n".join(escape_md(n) for n in notes)))
    if merged_tables:
        res.warnings.append(f"병합 셀이 있는 표 {merged_tables}개(값을 반복해 표시)")
    if wide_tables:
        res.warnings.append(f"{MAX_COLS}열이 넘는 표 {wide_tables}개(넘친 칸은 표 아래 본문으로)")
    if not any(s.md or s.heading for s in res.sections):
        res.warnings.append("본문 텍스트 없음")
    return res
