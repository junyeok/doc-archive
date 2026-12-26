"""Obsidian note rendering and placement. One source file = one note, mirrored folder tree."""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

import yaml

from ..convert.model import ConvertResult
from ..paths import atomic_write_text, long_path, safe_heading, safe_name


def class_note_path(class_dir: str, rel_path: str, doc_id: str, taken=None) -> str:
    """A note filed by subject: '<분류 폴더>/보고서 (docx).md', wherever its original is."""
    p = PurePosixPath(rel_path)
    parts = [safe_name(x) for x in PurePosixPath(class_dir).parts if x not in ("", ".", "..")]
    ext = p.suffix.lower().lstrip(".")
    stem = safe_name(p.stem if ext else p.name, 100)
    name = f"{stem} ({safe_name(ext, 10)}).md" if ext else f"{stem}.md"
    rel = str(PurePosixPath(*parts, name))
    if taken is not None and taken(rel):
        tag = f"{safe_name(ext, 10)}, {doc_id[:6]}" if ext else doc_id[:6]
        rel = str(PurePosixPath(*parts, f"{stem} ({tag}).md"))
    return rel


def topic_tag(topic: str) -> str:
    """Obsidian tag for a subject: no spaces or '#', under '주제/' so the tag pane groups them."""
    t = re.sub(r"[\s#,]+", "_", topic.strip()).strip("_/")
    return f"주제/{t[:40]}" if t else ""


def note_rel_path(root_name: str, rel_path: str, doc_id: str, taken=None) -> str:
    """'보고서 (docx).md' next to the original's folder path. The type keeps 보고서.docx and 보고서.pdf apart; only
    when another document already has that note (names that differ only in characters Windows or Obsidian cannot
    keep) the document id is added. taken(note_rel) -> True when another document uses that note."""
    p = PurePosixPath(rel_path)
    parts = [safe_name(root_name)] + [safe_name(x) for x in p.parent.parts if x not in ("", ".")]
    ext = p.suffix.lower().lstrip(".")
    stem = safe_name(p.stem if ext else p.name, 100)
    name = f"{stem} ({safe_name(ext, 10)}).md" if ext else f"{stem}.md"
    rel = str(PurePosixPath(*parts, name))
    if taken is not None and taken(rel):
        tag = f"{safe_name(ext, 10)}, {doc_id[:6]}" if ext else doc_id[:6]
        rel = str(PurePosixPath(*parts, f"{stem} ({tag}).md"))
    return rel


def file_uri(path: Path) -> str:
    return Path(os.path.abspath(path)).as_uri()


def _yaml_dump(d: dict) -> str:
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000)


FIX_HINT = "분류가 틀리면 Obsidian에서 이 노트를 맞는 폴더로 옮기세요(입력 폴더로 들어온 원본은 함께 옮겨집니다)"


def render_note(*, doc_id: str, root_name: str, rel_path: str, abs_source: Path, sha256: str, revision: int,
                result: ConvertResult, status: str, project: str | None = None, tags: list[str] | None = None,
                summary: str | None = None, topic: str | None = None) -> str:
    tags = list(tags or [])
    if topic and topic_tag(topic) and topic_tag(topic) not in tags:
        tags.append(topic_tag(topic))
    fm = {
        "doc_id": doc_id,
        "summary": summary,
        "topic": topic,
        "source": str(abs_source),
        "root": root_name,
        "source_rel": rel_path,
        "type": PurePosixPath(rel_path).suffix.lower().lstrip("."),
        "title": result.title,
        "author": result.author,
        "created": result.created,
        "modified": result.modified,
        "project": _project_link(project) if project else None,
        "tags": tags or [],
        "revision": revision,
        "sha256": sha256,
        "status": status,
        "excluded": result.excluded,
        "warnings": result.warnings,
    }
    fm = {k: v for k, v in fm.items() if v not in (None, [], "")} | {"doc_id": doc_id, "status": status}
    # one line (restore drops this line whole): how to correct a wrong filing, where the user sees it
    out = ["---", _yaml_dump(fm).rstrip(), "---", f"[원본 열기](<{file_uri(abs_source)}>) · {FIX_HINT}", ""]
    for s in result.sections:
        if s.heading and s.level:
            out.append("#" * s.level + " " + safe_heading(s.heading))
        elif s.heading:
            out.append("**" + safe_heading(s.heading) + "**")
        if s.md:
            out.append(s.md)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _project_link(name: str) -> str:
    from ..organize.projects import project_link
    return project_link(name)


MEMO_HEADING = "## 내 메모"  # what the user writes under this heading survives every rewrite of the note


def write_note(vault: Path, note_rel: str, text: str) -> Path:
    path = vault / Path(note_rel)
    try:
        old = Path(long_path(path)).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        old = ""
    lines = old.split("\n")
    if MEMO_HEADING in lines and MEMO_HEADING not in text.split("\n"):
        text = text.rstrip("\n") + "\n\n" + "\n".join(lines[lines.index(MEMO_HEADING):])
    atomic_write_text(path, text)
    return path


def move_note(vault: Path, old_rel: str | None, new_rel: str) -> None:
    if not old_rel or old_rel == new_rel:
        return
    old, new = vault / Path(old_rel), vault / Path(new_rel)
    if os.path.exists(long_path(old)):
        os.makedirs(long_path(new.parent), exist_ok=True)
        os.replace(long_path(old), long_path(new))
        _prune_empty_dirs(old.parent, vault)


def delete_note(vault: Path, note_rel: str | None) -> None:
    if not note_rel:
        return
    p = vault / Path(note_rel)
    try:
        os.remove(long_path(p))
        _prune_empty_dirs(p.parent, vault)
    except FileNotFoundError:
        pass


def set_note_status(vault: Path, note_rel: str | None, status: str) -> None:
    """Rewrite only the frontmatter 'status' line (used for missing sources)."""
    if not note_rel:
        return
    p = vault / Path(note_rel)
    try:
        text = Path(long_path(p)).read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    if not text.startswith("---\n"):
        return
    end = text.find("\n---\n", 4)
    if end < 0:
        return
    fm = yaml.safe_load(text[4:end]) or {}
    fm["status"] = status
    atomic_write_text(p, "---\n" + _yaml_dump(fm).rstrip() + text[end:])


def read_frontmatter(path: Path) -> dict:
    text = Path(long_path(path)).read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    return (yaml.safe_load(text[4:end]) or {}) if end > 0 else {}


def _prune_empty_dirs(d: Path, stop: Path) -> None:
    try:
        d, stop = d.resolve(), stop.resolve()
    except OSError:
        return
    while d != stop and stop in d.parents:
        try:
            os.rmdir(long_path(d))
        except OSError:
            return
        d = d.parent
