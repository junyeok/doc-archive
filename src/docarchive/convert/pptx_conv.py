"""PPTX -> one section per slide (original slide numbers kept), tables, groups, charts, speaker notes."""
from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from ..config import Policy
from ..paths import long_path
from .model import ConvertError, ConvertResult, Section, escape_md, md_table


def _iso(dt) -> str | None:
    try:
        return dt.isoformat() if dt else None
    except Exception:
        return None


def _pos(shape) -> tuple[int, int]:
    return (shape.top or 0, shape.left or 0)


def _iter_shapes(shapes):
    for sh in sorted(shapes, key=_pos):
        if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _iter_shapes(sh.shapes)
        else:
            yield sh


def _chart_md(chart) -> str:
    try:
        title = chart.chart_title.text_frame.text if chart.has_title else ""
    except Exception:
        title = ""
    try:
        plot = chart.plots[0]
        cats = [str(c) for c in plot.categories]
        rows = [["", *cats]]
        for s in plot.series:
            rows.append([s.name or "", *[("" if v is None else f"{v:g}") for v in s.values]])
        table = md_table(rows)
    except Exception:
        table = ""
    head = f"차트: {title}" if title else "차트"
    return "\n".join(x for x in (head, table) if x)


def convert_pptx(path: Path, policy: Policy) -> ConvertResult:
    try:
        prs = Presentation(long_path(path))
    except Exception as e:
        raise ConvertError(f"PPTX를 열 수 없음: {type(e).__name__}: {e}") from e

    res = ConvertResult(converter="pptx")
    cp = prs.core_properties
    res.title = (cp.title or "").strip() or None
    res.author = (cp.author or "").strip() or None
    res.created = _iso(cp.created)
    res.modified = _iso(cp.modified)

    hidden_skipped = 0
    pictures = 0
    unreadable = 0
    for idx, slide in enumerate(prs.slides, start=1):
        hidden = (slide._element.get("show") or "").strip().lower() in ("0", "false")
        if hidden and not policy.include_hidden_slides:
            hidden_skipped += 1
            continue
        title_shape = slide.shapes.title
        title = (title_shape.text_frame.text if title_shape is not None and title_shape.has_text_frame else "")
        title = " ".join(title.replace("\x0b", " ").split())  # every line of a wrapped/two-line title
        heading = f"슬라이드 {idx:02d}" + (f" · {title}" if title else "")
        if hidden:
            heading += " (숨김)"
        lines: list[str] = []
        for sh in _iter_shapes(slide.shapes):
            if title_shape is not None and sh.shape_id == title_shape.shape_id:
                continue
            if sh.has_text_frame:
                for para in sh.text_frame.paragraphs:
                    t = (para.text or "").replace("\x0b", "\n").strip()
                    if not t:
                        continue
                    lvl = para.level or 0
                    lines.append("  " * lvl + "- " + escape_md(t).replace("\n", " "))
            elif getattr(sh, "has_table", False) and sh.has_table:
                rows = [[cell.text for cell in row.cells] for row in sh.table.rows]
                t = md_table([[escape_md(c) for c in r] for r in rows])
                if t:
                    lines += ["", t, ""]
            elif getattr(sh, "has_chart", False) and sh.has_chart:
                lines += ["", _chart_md(sh.chart), ""]
            elif sh.shape_type == MSO_SHAPE_TYPE.PICTURE:
                pictures += 1
            elif sh.shape_type in (MSO_SHAPE_TYPE.EMBEDDED_OLE_OBJECT, MSO_SHAPE_TYPE.LINKED_OLE_OBJECT):
                unreadable += 1
        if policy.include_speaker_notes and slide.has_notes_slide:
            notes = (slide.notes_slide.notes_text_frame.text or "").strip() if slide.notes_slide.notes_text_frame else ""
            if notes:
                lines += ["", "### 발표자 노트", escape_md(notes)]
        res.sections.append(Section(heading=heading, level=2, md="\n".join(lines).strip(), loc={"slide": idx}))

    if hidden_skipped:
        res.excluded.append(f"숨긴 슬라이드 {hidden_skipped}장")
    if not policy.include_speaker_notes:
        res.excluded.append("발표자 노트(정책상 제외)")
    if pictures:
        res.excluded.append(f"그림 {pictures}개(원본에서 보기)")
    if unreadable:
        res.warnings.append(f"읽지 못한 개체 {unreadable}개(OLE 등)")
    if not res.sections:
        res.warnings.append("슬라이드 내용 없음")
    return res
