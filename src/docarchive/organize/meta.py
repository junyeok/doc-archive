"""Per-document metadata for organizing: customer, project, document kind, year.
Rules always run (path / file name / dates); an LLM refines when available. User edits (source='user') win."""
from __future__ import annotations

import re
import sqlite3
from pathlib import PurePosixPath

from ..db import now_iso, transaction
from ..llm.client import LLMClient, LLMError

DOC_TYPES = ["제안서", "견적서", "계약서", "회의록", "보고서", "기획서", "발표자료", "지침", "규정", "매뉴얼", "공문",
             "명세서", "발주서", "검수서", "결과보고", "계획서", "요청서", "확인서", "메모", "기타"]
_TYPES_LONGEST = sorted(DOC_TYPES[:-1], key=len, reverse=True)  # 결과보고 before 보고서
_TYPE_HINTS = [(r"발표", "발표자료"), (r"결과\s?보고", "결과보고"), (r"사양서|스펙", "명세서"),
               (r"(?<![a-z])po(?![a-z])", "발주서"), (r"안내", "공문"), (r"절차", "지침"), (r"가이드", "매뉴얼"),
               (r"회의", "회의록")]
# customer-like folder names; 그룹/시스템 are left out (common department names: 개발그룹, 경영시스템)
_CUSTOMER_SUFFIX = re.compile(r"^(?:\(주\)|㈜)?[가-힣A-Za-z][가-힣A-Za-z0-9]{0,11}(?:식품|상사|전자|건설|산업|물산|제약|"
                              r"화학|은행|증권|보험|통신|제철|중공업|자동차|유통|물류|엔지니어링|테크|솔루션|코리아|"
                              r"공사|공단|병원|대학교?|재단|협회|㈜|\(주\))$")
NULLISH = {"없음", "-", "알 수 없음", "알수없음", "unknown", "n/a", "na", "none", "null", "미상", "해당 없음", "해당없음",
           "기타", "모름"}
_SKIP_DIRS = {"_신규", "분류대기", "확인필요", "자료", "문서", "기타", "공통", "임시", "백업", "old", "new"}


def doc_digest(conn: sqlite3.Connection, doc_id: str, max_chars: int = 1200) -> dict:
    """What the organizer looks at: names, path, dates and the start of the text."""
    row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if row is None:
        raise KeyError(doc_id)
    secs = conn.execute("SELECT heading, text FROM sections WHERE doc_id=? ORDER BY ord LIMIT 12", (doc_id,)).fetchall()
    text, n = [], 0
    for s in secs:
        part = ((s["heading"] or "") + "\n" + re.sub(r"\s+", " ", s["text"] or "")).strip()
        if part:
            text.append(part[: max_chars - n])
            n += len(text[-1])
        if n >= max_chars:
            break
    return {"doc_id": doc_id, "name": PurePosixPath(row["rel_path"]).name, "rel_path": row["rel_path"],
            "root": row["root"], "title": row["title"], "author": row["author"],
            "date": (row["modified"] or row["created"] or "")[:10], "ext": row["ext"], "text": "\n".join(text)}


def digest_from_result(name: str, rel_hint: str, result) -> dict:
    """Same shape for a file still in the inbox (no doc_id yet)."""
    text, n = [], 0
    for s in result.sections[:12]:
        part = ((s.heading or "") + "\n" + re.sub(r"\s+", " ", s.md or "")).strip()
        if part:
            text.append(part[: 1200 - n])
            n += len(text[-1])
        if n >= 1200:
            break
    return {"doc_id": None, "name": name, "rel_path": rel_hint, "root": None, "title": result.title,
            "author": result.author, "date": (result.modified or result.created or "")[:10],
            "ext": PurePosixPath(name).suffix.lower(), "text": "\n".join(text)}


KNOWN_CONF = 0.8  # a customer counts as known only when someone was this sure (a folder-name guess is 0.7)


def _customer_conf(m: dict) -> float | None:
    if not m.get("customer"):
        return None
    if m.get("source") == "user":
        return 1.0
    v = (m.get("field_conf") or {}).get("customer")
    return float(v) if isinstance(v, (int, float)) else None


def known_names(conn: sqlite3.Connection) -> dict:
    """Customers the archive is sure of: chosen by the user, confirmed by a folder the user picked, matched as an
    already known name, or given by the AI with confidence. A name guessed only from a folder is asked about first."""
    cust = [r[0] for r in conn.execute(
        "SELECT customer FROM meta WHERE customer IS NOT NULL AND customer<>'' AND (source='user' OR customer_conf>=? "
        "OR (customer_conf IS NULL AND source='llm')) GROUP BY customer ORDER BY COUNT(*) DESC LIMIT 60",
        (KNOWN_CONF,))]
    proj = [r[0] for r in conn.execute("SELECT project FROM meta WHERE project IS NOT NULL AND project<>'' "
                                       "GROUP BY project ORDER BY COUNT(*) DESC LIMIT 60")]
    return {"customers": cust, "projects": proj}


def _find_type(text: str) -> str | None:
    if not text:
        return None
    t = next((x for x in _TYPES_LONGEST if x in text), None)
    if t:
        return t
    low = text.lower()
    return next((v for pat, v in _TYPE_HINTS if re.search(pat, low)), None)


def _has_name(hay: str, name: str) -> bool:
    """Known customer in the text; short names need a word boundary ('대상' must not hit '대상자')."""
    if len(name) >= 3:
        return name in hay
    return re.search(rf"(?<![가-힣A-Za-z0-9]){re.escape(name)}(?![가-힣A-Za-z0-9])", hay) is not None


def rule_meta(d: dict, known: dict | None = None) -> dict:
    known = known or {"customers": [], "projects": []}
    stem = PurePosixPath(d["name"]).stem
    folders = list(reversed(PurePosixPath(d["rel_path"]).parts[:-1]))  # nearest folder first
    # file name, then title, then the nearest folders: the most specific source wins
    fc: dict[str, float] = {}  # how sure each field is, by where it came from
    doc_type = _find_type(stem)
    if doc_type:
        fc["doc_type"] = 0.9
    else:
        doc_type = _find_type(d.get("title") or "")
        if doc_type:
            fc["doc_type"] = 0.8
        else:
            doc_type = next((t for f in folders if (t := _find_type(f))), None)
            if doc_type:
                fc["doc_type"] = 0.6
    hay = f"{d['rel_path']} {d.get('title') or ''}"
    customer = next((c for c in sorted(known["customers"], key=len, reverse=True) if c and _has_name(hay, c)), None)
    if customer:
        fc["customer"] = 0.85
    if customer is None:
        for part in folders:
            if part.lower() not in _SKIP_DIRS and _CUSTOMER_SUFFIX.match(part):
                customer, fc["customer"] = part, 0.7  # a new name from a folder: asked once, known afterwards
                break
    if customer is None:
        m = re.search(r"((?:\(주\)|㈜)?[가-힣A-Za-z][가-힣A-Za-z0-9]{0,9}(?:식품|상사|전자|건설|물산|제약|화학))", stem)
        if m:
            customer, fc["customer"] = m.group(1), 0.6
    project = next((p for p in known["projects"] if p and p in hay), None)
    # a year in the name ('2025_납품', not the code 'A-2031'), else the document's date
    from datetime import date as _date
    y = None
    for m in re.finditer(r"(?<![A-Za-z0-9])(?:([A-Za-z]+)-)?(20\d{2})(?!\d)", stem):
        if (m.group(1) and len(m.group(1)) == 1) or int(m.group(2)) > _date.today().year + 1:
            continue  # 'A-2031' is a part number, not a year
        y = re.match(r"(.*)", m.group(2))
        break
    y = y or re.search(r"(?<!\d)(20\d{2})(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)", stem)  # 20241005
    if y:
        fc["year"] = 0.9
    else:
        y = re.search(r"(20\d{2})", d.get("date") or "")
        if y:
            fc["year"] = 0.8
    if project:
        fc["project"] = 0.8
    score = 0.3 + 0.2 * bool(customer) + 0.2 * bool(doc_type)
    return {"customer": customer, "project": project, "doc_type": doc_type, "year": y.group(1) if y else None,
            "confidence": round(score, 2), "source": "rules", "field_conf": fc}


META_SCHEMA = {
    "type": "object",
    "properties": {
        "customer": {"type": ["string", "null"]},
        "project": {"type": ["string", "null"]},
        "doc_type": {"type": "string", "enum": DOC_TYPES},
        "confidence": {"type": "number"},
    },
    "required": ["customer", "project", "doc_type", "confidence"],
}
META_SYSTEM = (
    "문서 하나의 정보를 보고 분류용 메타데이터를 JSON으로 낸다.\n"
    "- customer: 문서가 다루는 바깥 상대(거래처·고객·기관·회사) 이름. 없거나 내부 문서면 null.\n"
    "- project: 문서가 속한 일·과제·프로젝트 이름. 알 수 없으면 null.\n"
    "- doc_type: 목록 중 하나. confidence: 0~1, 근거가 약하면 낮게.\n"
    "이미 쓰는 이름 목록에 같은 대상이 있으면 그 표기를 그대로 쓴다. 문서에 없는 정보를 지어내지 않는다. JSON만 출력."
)


def _digest_text(d: dict) -> str:
    return (f"파일: {d['rel_path']}\n제목: {d.get('title') or '-'}\n작성자: {d.get('author') or '-'}\n"
            f"날짜: {d.get('date') or '-'}\n본문 앞부분:\n{d['text'][:1200]}")


def llm_meta(llm: LLMClient, d: dict, known: dict, base: dict) -> dict:
    user = (f"이미 쓰는 거래처·기관 이름: {', '.join(known['customers'][:30]) or '-'}\n"
            f"이미 쓰는 프로젝트: {', '.join(known['projects'][:30]) or '-'}\n\n" + _digest_text(d))
    return merge_llm_meta(llm.chat_json(META_SYSTEM, user, META_SCHEMA, max_tokens=200), base)


def merge_llm_meta(out: dict, base: dict) -> dict:
    """The AI's reading on top of the rules' guess, with how sure each field is."""
    def s(v, n=40):
        if not isinstance(v, str) or v.strip().casefold() in NULLISH:
            return None  # "없음" / "-" are answers meaning "nothing", not names
        return v.strip()[:n] or None

    from .placer import score
    raw = out.get("info_confidence", out.get("confidence", 0.5))
    conf = score(raw) if raw is not None else 0.5  # true, "NaN", 7 count as 0, not 100%
    dt = out.get("doc_type") if out.get("doc_type") in DOC_TYPES else base["doc_type"]
    bfc = base.get("field_conf", {})
    cust = s(out.get("customer"))
    proj = s(out.get("project"), 60)
    fc = {"year": bfc.get("year", 0.0)}
    if cust:
        fc["customer"] = conf
    elif base["customer"]:  # the model saw no customer: the rule's guess alone is not enough to move a file
        fc["customer"] = min(bfc.get("customer", 0.0), 0.5)
    if proj:
        fc["project"] = conf
    if out.get("doc_type") in DOC_TYPES:
        fc["doc_type"] = conf
    elif dt:
        fc["doc_type"] = min(bfc.get("doc_type", 0.0), 0.5)
    return {"customer": cust or base["customer"], "project": proj, "doc_type": dt, "year": base["year"],
            "confidence": round(conf, 2), "source": "llm", "field_conf": fc,
            # a subject is always kept once the AI has read the document ('기타' when it named none), so the reading
            # is not repeated; '기타' is never made into a folder
            # a reading that was not asked for a subject (filling customer/project only) leaves the subject alone
            "topic": s(out.get("topic"), 20) or ("기타" if "topic" in out else None),
            "summary": s(out.get("summary"), 100)}


def infer_meta(llm: LLMClient | None, d: dict, known: dict) -> tuple[dict, bool]:
    """(metadata, llm_failed). llm_failed: an LLM was configured but did not answer usefully."""
    base = rule_meta(d, known)
    if llm is not None and llm.enabled:
        try:
            return llm_meta(llm, d, known, base), False
        except LLMError:
            return base, True
    return base, False


def save_meta(conn: sqlite3.Connection, doc_id: str, m: dict, *, keep_user: bool = True) -> None:
    if keep_user:
        cur = conn.execute("SELECT source FROM meta WHERE doc_id=?", (doc_id,)).fetchone()
        if cur is not None and cur["source"] == "user" and m.get("source") != "user":
            return
    old = conn.execute("SELECT topic, summary FROM meta WHERE doc_id=?", (doc_id,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO meta(doc_id, customer, project, doc_type, year, confidence, source, updated_at, "
                 "customer_conf, topic, summary) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (doc_id, m.get("customer"), m.get("project"), m.get("doc_type"), m.get("year"), m.get("confidence"),
                  m.get("source"), now_iso(), _customer_conf(m),
                  m.get("topic") or (old["topic"] if old else None),        # a later rules-only pass keeps the AI's
                  m.get("summary") or (old["summary"] if old else None)))   # reading instead of erasing it


def extract_all(conn: sqlite3.Connection, llm: LLMClient | None, *, only_missing: bool = True, limit: int | None = None,
                progress=None, stop=None, lock=None) -> dict:
    """Fill the meta table. LLM calls run without holding `lock`; each save is its own short transaction.
    A failed LLM call never replaces an existing value and is not saved (the next run tries again); five failures
    in a row stop the job (the AI server is probably down)."""
    import contextlib
    lock = lock or contextlib.nullcontext()
    with lock:
        # years can come straight from the document date (TXT and others get the file time at indexing)
        conn.execute("UPDATE meta SET year = (SELECT substr(coalesce(d.modified, d.created), 1, 4) FROM documents d "
                     "WHERE d.doc_id = meta.doc_id) WHERE year IS NULL AND (source IS NULL OR source <> 'user')")
        q = ("SELECT d.doc_id FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id "
             "WHERE d.status IN ('ok','warning') AND d.ext IN ('.docx','.doc','.pptx','.ppt','.txt','.pdf')" + (" AND (m.doc_id IS NULL OR m.source='fallback')" if only_missing else
                                                     " AND (m.source IS NULL OR m.source<>'user')"))
        ids = [r[0] for r in conn.execute(q + (f" LIMIT {int(limit)}" if limit else ""))]
        known = known_names(conn)
    done = failed = streak = 0
    for i, doc_id in enumerate(ids, 1):
        if stop is not None and stop.is_set():
            break
        with lock:
            try:
                d = doc_digest(conn, doc_id)
            except KeyError:
                continue
        m, llm_failed = infer_meta(llm, d, known)
        if llm_failed:
            failed += 1
            streak += 1
            if streak >= 5:
                raise LLMError(f"AI 서버가 응답하지 않아 멈췄습니다(완료 {done}, 실패 {failed})")
            continue
        streak = 0
        with lock, transaction(conn):
            save_meta(conn, doc_id, m)
        c = _customer_conf(m)
        if m.get("customer") and m["customer"] not in known["customers"] and c is not None and c >= KNOWN_CONF:
            known["customers"].append(m["customer"])
        if m.get("project") and m["project"] not in known["projects"]:
            known["projects"].append(m["project"])
        done += 1
        if progress:
            progress(i, len(ids), d["name"])
    return {"done": done, "failed": failed}
