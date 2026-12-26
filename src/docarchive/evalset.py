"""Evaluation set runner: how often does the right document show up near the top?

File format (UTF-8 TSV, '#' lines are comments):
    질의<TAB>방식(keyword|clue)<TAB>정답(파일 이름이나 경로 일부, 여러 개면 | 로 구분)
Example:
    출장비 정산<TAB>keyword<TAB>출장비 정산규정.txt
    작년 가을 김 과장이 발표한 납기 PPT<TAB>clue<TAB>영업/A식품/3분기 제안.pptx

Cells are taken literally (no CSV quoting): "구매 승인 기준" keeps its quotes and is searched as a phrase.
A query counts as a hit at k when any expected document (substring of the result's root/rel_path, NFC, case-folded)
is among the first k results."""
from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from .search import textproc as tp


@dataclass
class Case:
    query: str
    mode: str
    expected: list[str]
    line: int = 0


@dataclass
class CaseResult:
    query: str
    mode: str
    expected: list[str]
    rank: int | None          # 1-based rank of the first expected document, None if not in the top N
    top: list[str]            # first results (root/rel_path)
    seconds: float
    note: str = ""


@dataclass
class Report:
    cases: list[CaseResult] = field(default_factory=list)

    def summary(self) -> dict:
        out = {}
        for mode in sorted({c.mode for c in self.cases}):
            cs = [c for c in self.cases if c.mode == mode]
            n = len(cs)
            hit = lambda k: sum(1 for c in cs if c.rank is not None and c.rank <= k) / n  # noqa: E731
            secs = sorted(c.seconds for c in cs)
            p95 = secs[(95 * n + 99) // 100 - 1]  # nearest-rank percentile
            out[mode] = {"n": n, "hit@1": round(hit(1), 3), "hit@5": round(hit(5), 3), "hit@10": round(hit(10), 3),
                         "mrr": round(sum(1 / c.rank for c in cs if c.rank) / n, 3),
                         "p95_seconds": round(p95, 3)}
        return out


def load_cases(path: Path) -> list[Case]:
    cases = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE), 1):  # "구절" stays quoted
            if not row or not row[0].strip() or row[0].lstrip().startswith("#"):
                continue
            if len(row) < 3:
                raise ValueError(f"{path}:{i}: 질의, 방식, 정답 세 칸이 필요합니다")
            mode = row[1].strip().lower()
            if mode not in ("keyword", "clue"):
                raise ValueError(f"{path}:{i}: 방식은 keyword 또는 clue")
            exp = [e.strip() for e in row[2].split("|") if e.strip()]
            if not exp:
                raise ValueError(f"{path}:{i}: 정답이 비어 있습니다")
            cases.append(Case(row[0].strip(), mode, exp, i))
    return cases


def _key(s: str) -> str:
    return tp.nfc(s).replace("\\", "/").casefold()


def run(engine, llm, cases: list[Case], *, depth: int = 10, today: date | None = None) -> Report:
    """depth is at least 10 so hit@5 and hit@10 are always measured."""
    from .search.clue import clue_search
    depth = max(10, int(depth))
    rep = Report()
    for c in cases:
        t0 = time.monotonic()
        note = ""
        if c.mode == "keyword":
            res = engine.search(c.query, limit=depth)
        else:
            res = clue_search(engine, llm, c.query, limit=depth, today=today)
            note = res.get("fallback") or ""
        secs = time.monotonic() - t0
        top = [f"{r['root']}/{r['rel_path']}" for r in res["results"][:depth]]
        exp = [_key(e) for e in c.expected]
        rank = next((i for i, p in enumerate(top, 1) if any(e in _key(p) for e in exp)), None)
        rep.cases.append(CaseResult(c.query, c.mode, c.expected, rank, top[:5], round(secs, 3), note))
    return rep


def write_report(rep: Report, path: Path) -> None:
    data = {"summary": rep.summary(), "cases": [asdict(c) for c in rep.cases]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def format_text(rep: Report) -> str:
    lines = []
    for mode, s in rep.summary().items():
        lines.append(f"[{mode}] {s['n']}개 · 1위 {s['hit@1']:.0%} · 5위 안 {s['hit@5']:.0%} · 10위 안 {s['hit@10']:.0%}"
                     f" · MRR {s['mrr']} · p95 {s['p95_seconds']}초")
    misses = [c for c in rep.cases if c.rank is None or c.rank > 5]
    if misses:
        lines.append("")
        lines.append("5위 안에 못 찾은 질의:")
        for c in misses[:50]:
            got = c.top[0] if c.top else "(결과 없음)"
            lines.append(f"- [{c.mode}] {c.query} → 정답 {' | '.join(c.expected)} / 순위 {c.rank or '없음'} / 1위 {got}"
                         + (f" ({c.note})" if c.note else ""))
    return "\n".join(lines)
