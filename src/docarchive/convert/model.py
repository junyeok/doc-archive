"""Converter output model."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field


class ConvertError(Exception):
    """Conversion failed; message is shown to the user (Korean ok)."""


@dataclass
class Section:
    heading: str = ""          # display heading ('' = no heading line)
    level: int = 0             # markdown heading level (0 = none)
    md: str = ""               # markdown body without the heading line
    loc: dict = field(default_factory=dict)  # {"slide": 7} | {"page": 12} | {}
    anchor: str | None = None  # Obsidian link target inside the note: heading text or ^blockid


@dataclass
class ConvertResult:
    converter: str
    sections: list[Section] = field(default_factory=list)
    title: str | None = None
    author: str | None = None
    created: str | None = None
    modified: str | None = None
    excluded: list[str] = field(default_factory=list)   # what was deliberately left out
    warnings: list[str] = field(default_factory=list)   # what could not be read well

    @property
    def status(self) -> str:
        return "warning" if self.warnings else "ok"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ConvertResult":
        secs = [Section(**s) for s in d.get("sections", [])]
        return cls(**{**d, "sections": secs})

    def plain_text(self) -> str:
        return "\n\n".join(f"{s.heading}\n{s.md}".strip() for s in self.sections)


def escape_md_line(line: str) -> str:
    """Stop source text from turning into Obsidian syntax (headings, comments, links, embeds, tags)."""
    s = line
    stripped = s.lstrip()
    if stripped.startswith("#"):
        s = s.replace("#", "\\#", 1)
    s = s.replace("%%", "\\%\\%").replace("[[", "\\[\\[").replace("]]", "\\]\\]")
    s = s.replace("](", "]\\(").replace("][", "]\\[").replace("![", "!\\[")  # inline/reference links, images
    if re.match(r"\s*\[[^\]]+\]:", s):              # [id]: url  (link definition line)
        s = s.replace("[", "\\[", 1)
    # <img ...>, <TBD>, <!-- --> are not HTML in a note; an odd run of backslashes already escapes the '<'
    s = re.sub(r"(?<!\\)(\\*)<(?=[A-Za-z/!?])", lambda m: m.group(1) + ("<" if len(m.group(1)) % 2 else "\\<"), s)
    if stripped.startswith("---") and set(stripped) <= {"-"}:
        s = s.replace("---", "\\---", 1)
    if stripped.startswith(">"):
        s = s.replace(">", "\\>", 1)
    return s


def escape_md(text: str) -> str:
    return "\n".join(escape_md_line(x) for x in text.split("\n"))


def md_table(rows: list[list[str]]) -> str:
    rows = [[("" if c is None else str(c)) for c in r] for r in rows if r]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    norm = []
    for r in rows:
        cells = [c.replace("\r", "").replace("\n", "<br>").replace("|", "\\|").strip() for c in r]
        cells += [""] * (width - len(cells))
        norm.append(cells)
    head = norm[0] if any(norm[0]) else [f"열{i + 1}" for i in range(width)]
    body = norm[1:] if any(norm[0]) else norm[1:]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(lines)
