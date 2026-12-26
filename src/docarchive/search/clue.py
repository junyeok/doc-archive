"""Clue search: free-form sentence -> conditions (keywords, type, period, person, org) -> keyword engine with soft
boosts -> reasons. The LLM only interprets and explains; results are always real documents from the index.
Works without an LLM through a rule-based interpreter."""
from __future__ import annotations

import calendar
import contextlib
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath

from ..llm.client import LLMClient, LLMError
from . import textproc as tp
from .engine import SearchEngine

TYPE_WORDS = {  # format hints (soft preference). Document kinds like 보고서/제안서 stay keywords, not formats.
    "pptx": ["ppt", "피피티", "파워포인트", "발표자료", "발표 자료", "슬라이드", "장표"],
    "docx": ["워드", "word", "docx", "한글문서"],
    "pdf": ["pdf", "피디에프", "스캔본", "스캔"],
    "txt": ["txt", "메모장", "텍스트 파일"],
}
FORMAT_ONLY = {"ppt", "pptx", "피피티", "파워포인트", "슬라이드", "장표", "워드", "word", "docx", "한글문서", "pdf",
               "피디에프", "스캔본", "스캔", "txt", "메모장"}
NOT_NAMES = set("영업 기술 개발 총무 인사 재무 회계 구매 품질 생산 연구 기획 홍보 법무 전략 설계 운영 관리 경영 지원 "
                "자재 물류 해외 국내 전산 보안 안전 시설 고객 협력 담당 우리 저희 그쪽 거래처 그 저 이번 지난".split())
TYPE_LABEL = {"pptx": "PPT", "docx": "Word", "pdf": "PDF", "txt": "TXT"}
TYPE_EXTS = {"pptx": ["pptx", "ppt"], "docx": ["docx", "doc"], "pdf": ["pdf"], "txt": ["txt"]}  # chip -> file types
TITLES = "과장|부장|대리|차장|팀장|사원|주임|이사|상무|전무|대표|실장|본부장|선임|책임|수석"
_JOSA = r"(?:님)?(?:께서|한테|에게|이|가|은|는|의|을|를|께|도|과|와|이랑|랑)?"
FILLER = set("그 그거 그것 저 이 거 것 때 쯤 정도 관련 무슨 어떤 있잖아 있었지 어디 찾아 찾아줘 찾는 파일 문서 자료 내용 했던 하던 "
             "발표한 작성한 만든 보낸 받은 나온 나왔던 했던거 있던 거기 이번 지난 월 년 초 말 중순 회의 때 "
             "만들 보내 받 쓰 하 있 되 나오 찾 작성하 올리 주 썼던 쓴 올린 준".split())

# period expressions: one set of patterns used both to read the period and to remove it from the keywords
_P_REL = r"(재작년|작년|지난\s?해|올해|금년)"
_P_YEAR = r"(?<!\d)(19\d{2}|20\d{2}|\d{2})\s?년(?!\s?차)"
_P_YM = r"(?<!\d)(20\d{2})[.\-/](0?[1-9]|1[0-2])(?![\d.\-/])"
_P_YMD = r"(?<![\dA-Za-z\-])(20\d{2})[.\-/](0?[1-9]|1[0-2])[.\-/](0?[1-9]|[12]\d|3[01])(?!\d)"
_LETTER_CODE = re.compile(r"[A-Za-z]{1,10}[-_.]?\d++(?:[-_.][A-Za-z0-9]+)*+(?!년)")  # 'PPT2025년' is a date
_P_MREL = r"(지난\s?달|이번\s?달)"
# after a period word: an optional time word (consumed even when a word follows: '작년초보고서' -> 보고서), then an
# optional particle (consumed only before a word boundary: '작년도면' keeps 도면, '가을에는' is all period)
_JOSA_T = r"(?:에서|에는|에만|에도|부터는|부터|까지는|까지|엔|에|의|이|은|는|도)"
_TIME_GEN = r"(?:중순|쯤|경|초|말|께|즈음|무렵)"
_TIME_YEAR = r"(?:도|중순|쯤|경|초|말|께|즈음|무렵)"      # 2025년도매출 -> 매출
_TIME_SEASON = r"(?:철|쯤|경|께|즈음|무렵)"
_TIME_MONTH = r"(?:중순|분|자|중|쯤|경|초|말|께|즈음|무렵|치)"  # 10월분, 3월자, 5월중


def _tail(time: str) -> str:
    return rf"{time}?(?:{_JOSA_T}(?![가-힣])|)"


def _ends(time: str) -> str:
    """Lookahead for words that need a boundary ('여름이불', '10월급' are not periods)."""
    return rf"(?={time}|{_JOSA_T}(?![가-힣])|(?![가-힣]))"


_P_SEASON = rf"(?:(?<=[년해])|(?<![가-힣]))(봄|여름|가을|겨울){_ends(_TIME_SEASON)}"
_P_QUARTER = r"([1-4])\s?분기"
_P_HALF = r"(상반기|하반기)"
_P_MONTH = rf"(?<![\d.\-/])(1[0-2]|[1-9])\s?월{_ends(_TIME_MONTH)}"
_P_TAIL = _tail(_TIME_GEN)
# each pattern removes its own tail
_PERIOD_RE = re.compile("|".join(f"(?:{p}){t}" for p, t in [
    (_P_REL, _tail(_TIME_GEN)), (_P_YEAR, _tail(_TIME_YEAR)), (_P_YM, _tail(_TIME_GEN)), (_P_MREL, _tail(_TIME_GEN)),
    (_P_SEASON, _tail(_TIME_SEASON)), (_P_QUARTER, _tail(_TIME_GEN)), (_P_HALF, _tail(_TIME_GEN)),
    (_P_MONTH, _tail(_TIME_MONTH))]))
# month/day or full dates written with slashes stay one word ('10/15일', '2025/10/15'); other slashes separate
_SLASH_DATE = re.compile(r"(?<![\w])(\d{4}/\d{1,2}/\d{1,2}|\d{1,2}/\d{1,2})(?=일|[^\w]|$)")


@dataclass
class Interpretation:
    keywords: list[dict]      # [{"word": "납기", "alts": ["일정"]}]
    exts: list[str]
    date_from: str | None
    date_to: str | None
    date_label: str | None
    person: str | None
    org: str | None
    source: str               # "rules" | "llm"

    def chips(self) -> list[dict]:
        out = []
        if self.date_from and self.date_to:
            out.append({"key": "date", "label": self.date_label or f"{self.date_from[:7]}~{self.date_to[:7]}"})
        for e in self.exts:
            out.append({"key": f"type:{e}", "label": TYPE_LABEL.get(e, e)})
        if self.person:
            out.append({"key": "person", "label": f"작성자 {self.person}"})
        if self.org:
            out.append({"key": "org", "label": self.org})
        for k in self.keywords:
            out.append({"key": f"kw:{k['word']}", "label": k["word"] + (f" (+{', '.join(k['alts'][:2])})" if k.get("alts") else "")})
        return out

    def to_dict(self) -> dict:
        return {"keywords": self.keywords, "exts": self.exts, "date_from": self.date_from, "date_to": self.date_to,
                "date_label": self.date_label, "person": self.person, "org": self.org, "source": self.source,
                "chips": self.chips()}

    @classmethod
    def from_dict(cls, d: dict) -> "Interpretation":
        """From the browser (chip edits send the previous interpretation back): accept only well-formed parts."""
        if not isinstance(d, dict):
            d = {}
        kws = []
        for k in d.get("keywords") or []:
            if isinstance(k, dict) and _clean_term(k.get("word")):
                alts = k.get("alts") if isinstance(k.get("alts"), list) else []
                kws.append({"word": _clean_term(k["word"]), "alts": [a for a in map(_clean_term, alts) if a][:3]})
        exts = d.get("exts") if isinstance(d.get("exts"), list) else []
        return cls(keywords=kws[:8], exts=[e for e in exts if e in TYPE_LABEL],
                   date_from=_valid_date(d.get("date_from")), date_to=_valid_date(d.get("date_to")),
                   date_label=_short(d.get("date_label")), person=_short(d.get("person")), org=_short(d.get("org")),
                   source="llm" if d.get("source") == "llm" else "rules")


def _short(v, n: int = 40) -> str | None:
    return tp.nfc(v).strip()[:n] or None if isinstance(v, str) else None


def _clean_term(v) -> str:
    """A keyword as one search term: no quotes (phrase syntax) and no leading '-' (exclusion syntax)."""
    if not isinstance(v, str):
        return ""
    return tp.nfc(v).replace('"', " ").strip().lstrip("-").strip()[:40]


# ------------------------------------------------------------------ rule-based interpretation

def _month_end(y: int, m: int) -> str:
    return f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"


def parse_period(text: str, today: date) -> tuple[str | None, str | None, str | None]:
    t = tp.nfc(text)
    year = None
    m = re.search(_P_REL, t)
    if m:
        w = m.group(1).replace(" ", "")
        year = {"재작년": today.year - 2, "작년": today.year - 1, "지난해": today.year - 1}.get(w, today.year)
    m = re.search(_P_YEAR, t)
    if m:
        y = int(m.group(1))
        year = y if y >= 1900 else (2000 + y if y <= today.year % 100 + 1 else 1900 + y)
    m = re.search(_P_YMD, t)
    if m and _valid_date(f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"):
        y, mo = int(m.group(1)), int(m.group(2))
        return f"{y:04d}-{mo:02d}-01", _month_end(y, mo), f"{y}년 {mo}월"
    m = re.search(_P_YM, t)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        return f"{y:04d}-{mo:02d}-01", _month_end(y, mo), f"{y}년 {mo}월"
    m = re.search(_P_MREL, t)
    if m:
        if m.group(1).replace(" ", "") == "지난달":
            y, mo = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
            return f"{y:04d}-{mo:02d}-01", _month_end(y, mo), "지난달"
        return f"{today.year:04d}-{today.month:02d}-01", _month_end(today.year, today.month), "이번 달"
    m = re.search(_P_SEASON, t)
    if m:
        name = m.group(1)
        a, b = {"봄": (3, 5), "여름": (6, 8), "가을": (9, 11), "겨울": (12, 2)}[name]
        if name == "겨울":  # winter without a year = the latest one that has started (Dec..Feb)
            y = year or (today.year if today.month == 12 else today.year - 1)
            return f"{y:04d}-12-01", _month_end(y + 1, 2), f"{y}년 겨울"
        y = year or (today.year if a <= today.month else today.year - 1)
        return f"{y:04d}-{a:02d}-01", _month_end(y, b), f"{y}년 {name}"
    m = re.search(_P_QUARTER, t)
    if m:
        y = year or today.year
        a = (int(m.group(1)) - 1) * 3 + 1
        return f"{y:04d}-{a:02d}-01", _month_end(y, a + 2), f"{y}년 {m.group(1)}분기"
    m = re.search(_P_HALF, t)
    if m:
        y = year or today.year
        return (f"{y:04d}-01-01", f"{y:04d}-06-30", f"{y}년 상반기") if m.group(1) == "상반기" else \
               (f"{y:04d}-07-01", f"{y:04d}-12-31", f"{y}년 하반기")
    m = re.search(_P_MONTH, t)
    if m:
        y = year or today.year
        mo = int(m.group(1))
        return f"{y:04d}-{mo:02d}-01", _month_end(y, mo), f"{y}년 {mo}월"
    if year:
        return f"{year:04d}-01-01", f"{year:04d}-12-31", f"{year}년"
    return None, None, None


_PERSON_RE = re.compile(rf"(?:^|[\s,(])([가-힣]{{1,3}})(\s?)(?:{TITLES}){_JOSA}(?![가-힣])")


def _person(t: str) -> str | None:
    for m in _PERSON_RE.finditer(t):
        name, space = m.group(1), m.group(2)
        if name in NOT_NAMES or (not space and len(name) == 2):  # "영업팀장", "기술 이사" are not names
            continue
        return name  # "김 과장님이" -> 김, "김철수 부장" -> 김철수 (soft preference unless pinned)
    return None


def rule_interpret(text: str, today: date) -> Interpretation:
    t = tp.nfc(text)
    low = t.lower()
    exts = [e for e, words in TYPE_WORDS.items() if any(w in low for w in words)]
    masked = _LETTER_CODE.sub(lambda m: " " * len(m.group(0)), t)  # 'A-2025-10' is a code, not a date
    d_from, d_to, d_label = parse_period(masked, today)
    person = _person(t)
    body = list(t)
    for m in _PERIOD_RE.finditer(masked):
        if re.fullmatch(_P_YMD, m.group(0).strip()):
            continue
        body[m.start():m.end()] = " " * (m.end() - m.start())
    body = "".join(body)
    if person:
        body = re.sub(rf"{re.escape(person)}\s?(?:{TITLES})\S*", " ", body)
    body = re.sub(rf"(?<![가-힣])(?:{TITLES}){_JOSA}(?![가-힣])", " ", body)  # a bare "과장님이"
    titles = set(TITLES.split("|"))
    keywords: list[dict] = []

    def add(w: str):
        w = _clean_term(w)
        if w and w.lower() not in [k["word"].lower() for k in keywords]:
            keywords.append({"word": w, "alts": []})

    codes = [c for c in tp.codes(body, tails=False) if not re.fullmatch(r"\d{4}[-./]\d{1,2}", c)]  # 10/15 stays
    protected = _SLASH_DATE.sub(lambda m: m.group(0).replace("/", "\u2215"), body)
    for word in (w.replace("\u2215", "/") for w in re.split(r"[\s,;·/]+", protected)):  # 라인1/2공정 -> 두 단어
        if word in FILLER:
            continue
        toks = [x for x in tp.morph_tokens(word) if x not in FILLER and x not in titles and x not in FORMAT_ONLY
                and not re.fullmatch(r"\d+", x)]
        if not toks or word.lower() in FORMAT_ONLY:
            continue
        if re.search(r"(봄|여름|가을|겨울)", word) and len(toks) > 1:
            add("".join(toks))  # 여름이불: a compound, not a period
            continue
        if re.search(r"[A-Za-z0-9]", word) and re.search(r"[가-힣]", word) and not tp.codes(word):
            add("".join(tp.morph_tokens(word)[:2]))  # "A식품에서" -> "a식품": a mixed name stays one term
            continue
        if tp.codes(word):
            continue  # added whole below
        for x in toks:
            if len(x) >= 2 or re.fullmatch(r"[a-z0-9]", x):
                add(x)
    for c in codes:
        add(c)
    return Interpretation(keywords=keywords[:8], exts=exts, date_from=d_from, date_to=d_to, date_label=d_label,
                          person=person, org=None, source="rules")


# ------------------------------------------------------------------ LLM interpretation

INTERPRET_SCHEMA = {
    "type": "object",
    "properties": {
        "keywords": {"type": "array", "items": {"type": "object", "properties": {
            "word": {"type": "string"}, "alts": {"type": "array", "items": {"type": "string"}}},
            "required": ["word", "alts"]}},
        "type": {"type": "array", "items": {"type": "string", "enum": ["pptx", "docx", "pdf", "txt"]}},
        "date_from": {"type": ["string", "null"]},
        "date_to": {"type": ["string", "null"]},
        "person": {"type": ["string", "null"]},
        "org": {"type": ["string", "null"]},
    },
    "required": ["keywords", "type", "date_from", "date_to", "person", "org"],
}

INTERPRET_SYSTEM = (
    "너는 사내 문서 검색창에 들어온 말을 검색 조건으로 바꾼다. 질의에 있는 정보만 쓰고 추측으로 채우지 않는다.\n"
    "- keywords: 문서 본문에 나올 법한 핵심 단어(명사 위주, 최대 6개). alts에는 같은 뜻의 다른 표현이나 사내 약어(최대 3개).\n"
    "- type: 문서 형식(pptx/docx/pdf/txt). 언급이 없으면 빈 배열.\n"
    "- date_from/date_to: 'YYYY-MM-DD'. '작년 가을' 같은 표현은 오늘 날짜 기준으로 계산. 언급이 없으면 null.\n"
    "- person: 작성자 이름이나 성(직함 제외). 없으면 null. org: 고객사·거래처·프로젝트 이름. 없으면 null.\n"
    "JSON만 출력한다."
)


def llm_interpret(llm: LLMClient, text: str, today: date, base: Interpretation) -> Interpretation:
    out = llm.chat_json(INTERPRET_SYSTEM, f"오늘: {today.isoformat()}\n질의: {text}", INTERPRET_SCHEMA, max_tokens=400)
    kws = []
    for k in _arr(out.get("keywords")):
        if isinstance(k, dict) and _clean_term(k.get("word")):
            kws.append({"word": _clean_term(k["word"]), "alts": [a for a in map(_clean_term, _arr(k.get("alts"))) if a][:3]})
    kws = kws[:6]
    d_from, d_to = _valid_date(out.get("date_from")), _valid_date(out.get("date_to"))
    if d_from and d_to:  # the model's period only as a complete pair; otherwise the rule's period and label
        if d_from > d_to:
            d_from, d_to = d_to, d_from
        label = base.date_label if (d_from, d_to) == (base.date_from, base.date_to) else f"{d_from} ~ {d_to}"
    else:
        d_from, d_to, label = base.date_from, base.date_to, base.date_label
    return Interpretation(
        keywords=kws or base.keywords,
        exts=[e for e in _arr(out.get("type")) if isinstance(e, str) and e in TYPE_LABEL] or base.exts,
        date_from=d_from, date_to=d_to, date_label=label,
        person=_short(out.get("person")) or base.person, org=_short(out.get("org")), source="llm",
    )


def _arr(v) -> list:
    return v if isinstance(v, list) else []


def _valid_date(v) -> str | None:
    if not v or not isinstance(v, str):
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", v.strip())
    if not m:
        return None
    try:
        date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return v.strip()


# ------------------------------------------------------------------ search + reasons

RERANK_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
        "n": {"type": "integer"}, "relevant": {"type": "boolean"}, "reason": {"type": "string"}},
        "required": ["n", "relevant", "reason"]}}},
    "required": ["items"],
}
RERANK_SYSTEM = ("사용자가 찾는 문서의 단서와 후보 문서 목록이 주어진다. 각 후보가 단서에 맞는지 판단하고, 맞는 근거를 "
                 "후보 정보에 실제로 있는 내용만으로 한 줄(40자 이내)로 쓴다. 후보에 없는 사실을 지어내지 않는다. JSON만 출력.")


def clue_search(engine: SearchEngine, llm: LLMClient | None, text: str, *, today: date | None = None,
                filters: dict | None = None, interpretation: dict | None = None, removed: list[str] | None = None,
                pinned: list[str] | None = None, limit: int = 20, lock=None, rerank: bool = True) -> dict:
    """lock guards only the DB search; LLM calls run outside it so other requests are not blocked.
    The LLM gets one time budget (cfg timeout) for interpretation + re-ranking together.
    rerank=False: no second AI call (the screen shows these results first, then asks again with the interpretation)."""
    today = today or date.today()
    lock = lock or contextlib.nullcontext()
    removed, pinned = set(removed or []), set(pinned or [])
    use_llm = llm is not None and llm.enabled
    budget = float(getattr(getattr(llm, "cfg", None), "timeout", 30.0) or 30.0)
    t0 = time.monotonic()
    fallback = None
    if interpretation:
        interp = Interpretation.from_dict(interpretation)
        if use_llm and interp.source != "llm":  # interpretation failed before: don't wait for the LLM again
            use_llm, fallback = False, "AI 해석 없이 찾음"
    else:
        interp = rule_interpret(text, today)
        if use_llm:
            try:
                interp = llm_interpret(llm, text, today, interp)
            except LLMError as e:
                use_llm, fallback = False, "AI 해석 없이 찾음(" + str(e)[:40] + ")"
    active = _apply_chip_edits(interp, removed)

    terms = [k["word"] for k in active.keywords]
    must = [k["word"] for k in active.keywords if f"kw:{k['word']}" in pinned]
    expansions = {k["word"]: k["alts"] for k in active.keywords if k.get("alts")}
    ui = dict(filters or {})
    hard: dict = {k: v for k, v in ui.items() if k not in ("exts", "date_from", "date_to", "author")}
    soft: dict = {}

    # formats: pinned chips are a filter, the rest a preference; combined with the screen filter by intersection
    chip_exts = [x for e in active.exts for x in TYPE_EXTS.get(e, [e])]
    pin_exts = [x for e in active.exts if f"type:{e}" in pinned for x in TYPE_EXTS.get(e, [e])]
    ui_exts = [e.lstrip(".").lower() for e in (ui.get("exts") or []) if e]
    if pin_exts and ui_exts:
        hard["exts"] = [e for e in pin_exts if e in ui_exts]
        if not hard["exts"]:
            return _empty(interp, "고정한 형식과 화면의 형식 필터가 겹치지 않습니다")
    elif pin_exts or ui_exts:
        hard["exts"] = pin_exts or ui_exts
    if chip_exts and not pin_exts:
        soft["exts"] = chip_exts
    # period: pinned -> filter (narrowed by the screen dates), else preference
    d_from, d_to = ui.get("date_from") or None, ui.get("date_to") or None
    if active.date_from and active.date_to:
        if "date" in pinned:
            d_from = max(filter(None, [d_from, active.date_from]))
            d_to = min(filter(None, [d_to, active.date_to]))
            if d_from > d_to:
                return _empty(interp, "고정한 기간과 화면의 기간이 겹치지 않습니다")
        else:
            soft["date_from"], soft["date_to"] = active.date_from, active.date_to
    if d_from:
        hard["date_from"] = d_from
    if d_to:
        hard["date_to"] = d_to
    authors = [a for a in [ui.get("author")] if a]
    if active.person:
        if "person" in pinned:
            authors.append(active.person)
        else:
            soft["author"] = active.person
    if authors:
        hard["author"] = authors
    phrases = []
    if active.org:
        if "org" in pinned:
            if not tp.compact(active.org) or not engine._phrase_one(_clean_term(active.org)):
                return _empty(interp, "고정한 조직 이름으로는 찾을 수 있는 글자가 없습니다")
            phrases.append(_clean_term(active.org))
        else:
            soft["folder_terms"] = [active.org]
            if active.org not in terms:
                terms.append(active.org)

    q = " ".join(f'"{p}"' for p in phrases)  # keywords go in as whole terms (multi-word ones stay together)
    with lock:
        if terms or phrases:
            res = engine.search(q, limit=max(limit, 30), filters=hard, boosts=soft, extra_terms=terms,
                                extra_expansions=expansions, partial=True, must_terms=must)
        elif soft or any(hard.get(k) for k in ("exts", "date_from", "date_to", "author", "folder", "root")):
            # only conditions ("작년 가을 PPT"): list documents that fit them, best fit and newest first
            hard_any = any(hard.get(k) for k in ("exts", "date_from", "date_to", "author", "folder", "root"))
            res = engine.browse(limit=max(limit, 30), filters=hard, boosts=soft, soft_only=not hard_any)
        else:
            res = {"query": "", "expanded": {}, "results": [], "total": 0, "suggestions": []}
    results = res["results"]
    for r in results:
        r["why"] = _rule_reason(r, active)
    if use_llm and results and rerank:
        left = budget - (time.monotonic() - t0)
        if left < 5:
            fallback = fallback or "AI 재정렬 없이 찾음(시간 초과)"
        else:
            clue_text = text if not (removed or pinned) else " ".join(c["label"] for c in active.chips())
            if clue_text.strip():
                try:
                    results = _llm_rerank(llm, clue_text, results, timeout=left)
                except LLMError:
                    fallback = fallback or "AI 재정렬 없이 찾음"
    res["results"] = results[:limit]
    res["interpretation"] = interp.to_dict()
    res["clarify"] = _clarify(res["results"])
    if fallback:
        res["fallback"] = fallback
    return res


def _empty(interp: Interpretation, why: str) -> dict:
    return {"query": "", "expanded": {}, "results": [], "total": 0, "suggestions": [],
            "interpretation": interp.to_dict(), "clarify": None, "fallback": why}


def _apply_chip_edits(interp: Interpretation, removed: set[str]) -> Interpretation:
    return Interpretation(
        keywords=[k for k in interp.keywords if f"kw:{k['word']}" not in removed],
        exts=[e for e in interp.exts if f"type:{e}" not in removed],
        date_from=None if "date" in removed else interp.date_from,
        date_to=None if "date" in removed else interp.date_to,
        date_label=interp.date_label,
        person=None if "person" in removed else interp.person,
        org=None if "org" in removed else interp.org,
        source=interp.source,
    )


def _rule_reason(r: dict, it: Interpretation) -> str:
    parts = []
    ext = r["ext"].lstrip(".")
    chip = next((e for e in it.exts if ext in TYPE_EXTS.get(e, [e])), None)
    if chip:
        parts.append(f"형식 {TYPE_LABEL.get(chip, ext)}")
    d = (r.get("modified") or r.get("created") or "")[:10]
    if it.date_from and it.date_to and d and it.date_from <= d <= it.date_to:
        parts.append(f"날짜 {d}")
    if it.person and it.person in (r.get("author") or ""):
        parts.append(f"작성자 {r['author']}")
    words = re.findall(r"<<([^>]+)>>", r.get("snippet", ""))
    if words:
        loc = f"슬라이드 {r['loc']['slide']}" if r.get("loc", {}).get("slide") else (f"p.{r['loc']['page']}" if r.get("loc", {}).get("page") else "본문")
        parts.append(f"{loc}에 '{', '.join(dict.fromkeys(words[:3]))}'")
    return " · ".join(parts)


_GENERIC = set("언급 관련 문서 내용 자료 파일 포함 있음 해당 단서 일치 맞음 작성 기록 설명 년 월 일".split())


def _norm_dates(t: str) -> str:
    """'2025년 10월 15일', '2025.10.15', '2025/10/15' -> '2025-10-15' so the same date compares equal."""
    return re.sub(r"(?<![\dA-Za-z-])(20\d{2})\s*[년./-]\s*(\d{1,2})\s*[월./-]\s*(\d{1,2})(?:\s*일(?![가-힣]))?(?!\d)",
                  lambda m: f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", t)


def _unit(u: str) -> str:
    """'2주간' and '2주' are the same amount; '15개월' and '15개' are not."""
    return re.sub(r"(으로|에서|에게|까지|부터|간|의|에|로|을|를|이|가|은|는|도|만|씩|째|당|쯤)$", "", u) or u


def _grounded(reason: str, line: str) -> bool:
    """Keep an AI reason only if its numbers and most of its words appear in the candidate's own data."""
    body = _norm_dates(re.sub(r"^\[\d+\]\s*", "", tp.nfc(line)).lower())  # candidate number is not evidence
    reason_n = _norm_dates(tp.nfc(reason)).lower()
    code_re = r"[a-z]{1,10}[-_.]?\d+(?:[-_.][a-z0-9]+)*"  # A-017, A-2025-10-1512: compared whole, never as amounts
    line_codes = set(re.findall(code_re, body))
    if any(c not in line_codes for c in re.findall(code_re, reason_n)):
        return False
    date_re = r"(?<![\dA-Za-z])\d{4}-\d{2}-\d{2}(?!\d)"
    line_dates = set(re.findall(date_re, re.sub(code_re, " ", body)))
    if any(d not in line_dates for d in re.findall(date_re, re.sub(code_re, " ", reason_n))):
        return False
    plain = re.sub(date_re, " ", re.sub(code_re, " ", body))  # '…-2025-10-15 주간보고' backs no '15주'
    rest = re.sub(date_re, " ", re.sub(code_re, " ", reason_n))
    nums = set(re.findall(r"\d+", plain))
    with_unit = {(n, _unit(u)) for n, u in re.findall(r"(\d+)\s*([가-힣]+|[a-z]+|%)", plain)}
    for n, u in re.findall(r"(\d+)\s*([가-힣]+|[a-z]+|%)?", rest):
        if n not in nums or (u and (n, _unit(u)) not in with_unit):
            return False  # '15개' vs '15개월', '15g' vs '15kg', '15주' vs '15개'
    line_toks = set(tp.morph_tokens(body))
    toks = [t for t in tp.morph_tokens(reason) if t not in _GENERIC and not t.isdigit() and len(t) >= 2]
    if not toks:
        return True
    missing = [t for t in toks if t not in line_toks and t not in body]
    return len(missing) * 3 <= len(toks)


def _llm_rerank(llm: LLMClient, text: str, results: list[dict], top: int = 8, timeout: float | None = None) -> list[dict]:
    head = results[:top]
    lines = []
    for i, r in enumerate(head, 1):
        snip = re.sub(r"<<|>>", "", r.get("snippet", ""))[:180]
        lines.append(f"[{i}] 파일: {r['rel_path']} | 작성자: {r.get('author') or '-'} | 날짜: {(r.get('modified') or r.get('created') or '-')[:10]}"
                     f" | 위치: {r.get('heading') or '-'} | 발췌: {snip}")
    out = llm.chat_json(RERANK_SYSTEM, f"단서: {text}\n\n후보:\n" + "\n".join(lines), RERANK_SCHEMA, max_tokens=600,
                        timeout=timeout)
    verdict = {}
    for it in _arr(out.get("items")):
        if not isinstance(it, dict):
            continue
        n = it.get("n")
        if isinstance(n, bool):
            continue
        if isinstance(n, str) and re.fullmatch(r"[0-9]{1,3}", n.strip()):
            n = int(n.strip())
        if not isinstance(n, int):
            continue
        if 1 <= n <= len(head):
            reason = re.sub(r"(\d) (년|월|일|개|건|명|차|분기|시|분|원|%)", r"\1\2", str(it.get("reason") or ""))
            verdict[n - 1] = (it.get("relevant") is not False, reason[:80])  # '4 월' -> '4월'
    for i, r in enumerate(head):
        if i in verdict and verdict[i][1] and _grounded(verdict[i][1], lines[i]):
            r["why"] = "AI: " + verdict[i][1] + (f" ({r['why']})" if r.get("why") else "")
    relevant = [r for i, r in enumerate(head) if verdict.get(i, (True, ""))[0]]
    others = [r for i, r in enumerate(head) if not verdict.get(i, (True, ""))[0]]
    return relevant + others + results[top:]


def _clarify(results: list[dict]) -> str | None:
    if len(results) < 3:
        return None
    top = results[:4]
    if top[0]["score"] <= 0 or (top[0]["score"] - top[2]["score"]) / top[0]["score"] > 0.15:
        return None
    folders = list(dict.fromkeys(str(PurePosixPath(r["rel_path"]).parent) for r in top))
    folders = [f for f in folders if f not in (".", "")]
    if len(folders) >= 2:
        return f"비슷한 후보가 여러 폴더에 있습니다. {folders[0]} 쪽인가요, {folders[1]} 쪽인가요? 폴더를 정하면 좁혀집니다."
    return None
