"""Where should a new inbox document go?  approved rules  >  similar documents (+LLM)  >  ask the user.

The LLM only chooses among real folders (those of similar documents or existing top folders) or proposes one new
folder; below the confidence threshold the file waits in 입력/분류대기 with the suggestion shown to the user."""
from __future__ import annotations

import os
import re
import sqlite3
from collections import Counter
from pathlib import Path, PurePosixPath

from ..config import Config
from ..ingest.inbox import Placement
from ..llm.client import LLMClient, LLMError
from ..paths import is_ignored_dir, long_path, rel_posix
from ..search import textproc as tp
from . import rules as rules_mod
from .fs import resolve_dir, same_folder, split_rel
from .meta import DOC_TYPES, digest_from_result, known_names, merge_llm_meta, rule_meta

UNSORTED = {"_신규", "분류대기", "확인필요"}
# a rule files a document under a guessed name ('영업/{customer}') only when the guess is this sure: a wrong name makes
# a wrong folder. Stricter than the AI's own threshold on purpose (a folder-name guess is 0.7 and is asked about).
RULE_SURE = 0.75


def make_placer(cfg: Config):
    """None when organizing is off: the inbox then uses its default folder (<target>/_신규/...)."""
    if not cfg.organize.enabled:
        return None
    llm = LLMClient(cfg.llm)

    def placer(cfg_: Config, conn: sqlite3.Connection, src: Path, result) -> Placement:
        return place(cfg_, conn, llm, src, result)

    return placer


def _key_terms(d: dict, n: int = 8) -> list[str]:
    words = tp.morph_tokens(f"{d.get('title') or ''} {PurePosixPath(d['name']).stem}")
    body = Counter(t for t in tp.morph_tokens_long(d["text"][:3000]) if len(t) >= 2 and not t.isdigit())
    out = list(dict.fromkeys([w for w in words if len(w) >= 2] + [w for w, _ in body.most_common(20)]))
    return out[:n]


MIN_SUPPORT = 3  # documents in one folder before the look-alike folder is worth suggesting as such


def similar_folders(cfg: Config, conn: sqlite3.Connection, d: dict, k: int) -> list[dict]:
    """분류 folders of the k most similar filed documents (any root), best first."""
    from ..search.engine import SearchEngine
    terms = _key_terms(d)
    if not terms:
        return []
    eng = SearchEngine(cfg, conn)
    res = eng.search("", limit=k * 5, filters={"include_missing": False}, extra_terms=terms, partial=True)
    score: Counter = Counter()
    support: Counter = Counter()
    examples: dict[str, list[str]] = {}
    used = 0
    for r in res["results"]:
        row = conn.execute("SELECT class_dir FROM documents WHERE doc_id=?", (r["doc_id"],)).fetchone()
        folder = row["class_dir"] if row else None
        if not folder:
            continue  # not filed yet: says nothing about where things go
        score[folder] += 1.0 / (1 + used * 0.5)
        support[folder] += 1
        examples.setdefault(folder, []).append(r["name"])
        used += 1
        if used >= k:
            break
    total = sum(score.values()) or 1.0
    return [{"folder": f, "share": round(s / total, 3), "support": support[f], "examples": examples[f][:3]}
            for f, s in score.most_common(8)]


def existing_folders(root: Path, depth: int = 2, limit: int = 60) -> list[str]:
    """Folder names breadth-first (all departments before their sub-folders), relative to root."""
    out: list[str] = []
    level = [("", root)]
    for _ in range(depth):
        nxt = []
        for rel, p in level:
            try:
                with os.scandir(long_path(p)) as it:
                    names = sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
            except OSError:
                continue
            for n in names:
                if is_ignored_dir(n) or n in UNSORTED:
                    continue
                r = f"{rel}/{n}" if rel else n
                out.append(r)
                nxt.append((r, p / n))
                if len(out) >= limit:
                    return out
        level = nxt
    return out


def clean_folder(v) -> str | None:
    """Checked relative folder (as typed or proposed); real names are resolved on disk later."""
    parts = split_rel(v) if isinstance(v, str) else None
    if not parts or parts[0] in UNSORTED:
        return None
    return "/".join(parts)[:200]


PLACE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "topic": {"type": "string"},
        "doc_type": {"type": "string", "enum": DOC_TYPES},
        "customer": {"type": ["string", "null"]},
        "project": {"type": ["string", "null"]},
        "info_confidence": {"type": "number"},
        "folder": {"type": "string"},
        "is_new": {"type": "boolean"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["summary", "topic", "doc_type", "customer", "project", "info_confidence", "folder", "is_new",
                 "confidence", "reason"],
}
PLACE_SYSTEM = (
    "문서(또는 문서 묶음 폴더)를 읽고 무엇인지 정리한 뒤, 보관함의 기존 분류 폴더 가운데 들어갈 곳을 고른다.\n"
    "- summary: 이 문서가 무엇인지 한 문장(60자 이내). 내용을 읽지 않은 파일은 이름에서 알 수 있는 것만 짧게.\n"
    "- topic: 이 문서가 속한 일의 갈래를 짧은 말(2~10자)로. 회사나 사람 이름보다 무슨 일인지를 쓰고, 같은 갈래의"
    " 문서에는 같은 말이 나오도록 넓게 잡는다.\n"
    "- doc_type: 목록 중 하나. customer: 문서가 다루는 바깥 상대(거래처·기관) 이름, 없으면 null."
    " project: 일·과제 이름, 없으면 null. info_confidence: 이 정보(종류, 상대, 일)를 문서에서 얼마나 분명히"
    " 읽었는지(0~1).\n"
    "- 사람이 준 지침이 가장 먼저다. 지침이 이 문서가 갈 폴더 이름을 정해 주면, 그 폴더가 아직 없어도 folder에 그"
    " 이름을 적고 is_new=true로 한다.\n"
    "- 그 밖에는 folder에 기존 분류 폴더 가운데 안에 든 문서들과 주제가 같은 곳의 경로를 적는다. 없으면 빈 문자열."
    " 폴더가 하나뿐이거나 이름이 조금 겹친다는 이유로 고르지 않는다.\n"
    "- 그 밖의 새 폴더는 만들지 않는다. 비슷한 문서가 여럿 모이면 프로그램이 따로 만든다. 예외: 같은 상위 폴더 안에"
    " 이름 모양이 같은 폴더들(연도, 분기 등)이 있고 이 문서가 그다음 칸이면 그 이름으로 만들고 is_new=true.\n"
    "- 사람이 고친 예시가 있으면 참고한다.\n"
    "- confidence: folder가 맞는 정도(0~1). folder가 비었으면 0.\n"
    "- reason: 한 줄(40자 이내).\n"
    "- 문서의 이름·제목·내용에 없는 사실은 쓰지 않는다. JSON만 출력."
)


CONFIRM_SCHEMA = {"type": "object", "properties": {"fits": {"type": "boolean"}, "reason": {"type": "string"}},
                  "required": ["fits", "reason"]}
CONFIRM_SYSTEM = (
    "문서 하나를 분류 폴더에 넣으려 한다. 정말 이 폴더에 들어갈 문서인지 따로 확인한다.\n"
    "- 폴더 안 문서들과 같은 일이나 같은 목적의 문서면 맞다.\n"
    "- 이 폴더 이름을 정해 준 사람의 지침이 있으면, 문서가 그 지침이 말하는 조건에 실제로 해당할 때만 맞다.\n"
    "- 폴더가 하나뿐이라서, 이름의 낱말 하나가 겹쳐서, 같은 사람이나 회사 이름이 나와서는 맞지 않다.\n"
    "- 애매하면 맞지 않다고 한다. 그 문서는 분류대기에서 기다리고 나중에 맞는 폴더가 생긴다.\n"
    "- fits: 맞으면 true. reason: 한 줄(40자 이내). JSON만 출력."
)
NAME_ONLY_WAIT = "내용을 읽지 못한 파일이라 자동으로 분류하지 않음(이름으로 찾을 수 있음)"


def _folder_docs(conn: sqlite3.Connection, folder: str, n: int = 8) -> list[str]:
    """'name — summary' of a few documents in a 분류 folder (and its sub-folders)."""
    from ..db import under
    rows = conn.execute(
        "SELECT d.rel_path, m.summary FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id "
        "WHERE (d.class_dir=? OR d.class_dir LIKE ? ESCAPE '\\') AND d.status IN ('ok','warning') "
        "ORDER BY d.updated_at DESC LIMIT ?", (folder, under(folder), n)).fetchall()
    return [f"{PurePosixPath(r[0]).stem[:40]}" + (f" — {r[1][:50]}" if r[1] else "") for r in rows]


def confirm_fit(llm: LLMClient, conn: sqlite3.Connection, d: dict, out: dict, folder: str, folders: list[str],
                rules: list[str]) -> tuple[bool | None, str]:
    """A second, narrow question before a document is filed: does it really belong in `folder`? The filing answer
    alone put every document into the only folder there was (one named by a guidance line). (None, why) when the AI
    does not answer: the document waits and is judged again."""
    docs = _folder_docs(conn, folder)
    if not docs and not any(same_folder(folder, f) for f in folders):  # a new folder: its siblings say what it is
        parent = str(PurePosixPath(folder).parent)
        for f in folders:
            if str(PurePosixPath(f).parent) == parent and _shape(PurePosixPath(f).name) == _shape(PurePosixPath(folder).name):
                docs += _folder_docs(conn, f, 3)
    named = [g for g in rules if named_in(folder, [g])]
    text = d["text"][:500] if d["text"].strip() and not d.get("name_only") else "(내용 없음)"
    user = (f"폴더: {folder}\n폴더 안 문서:\n" + ("\n".join(f"- {x}" for x in docs[:8]) or "- (아직 없음)") +
            "\n\n이 폴더 이름을 정한 지침:\n" + ("\n".join(f"- {g}" for g in named) or "- (없음)") +
            f"\n\n넣으려는 문서: {d['name']}\n제목: {d.get('title') or '-'}\n요약: {str(out.get('summary') or '-')[:120]}"
            f"\n주제: {str(out.get('topic') or '-')[:30]}\n내용 앞부분: {text}")
    try:
        ans = llm.chat_json(CONFIRM_SYSTEM, user, CONFIRM_SCHEMA, max_tokens=80)
    except LLMError:
        return None, "AI 확인 응답 없음"
    fits = ans.get("fits") if isinstance(ans, dict) else None
    why = str((ans or {}).get("reason") or "")[:60] if isinstance(ans, dict) else ""
    return (fits is True), why


def refused_for(conn: sqlite3.Connection, doc_id: str | None, sha: str | None = None) -> list[str]:
    """Folders the user took this document out of (AI와 대화 '빼줘'): the AI does not file it there again."""
    if not doc_id and not sha:
        return []
    try:
        rows = conn.execute("SELECT folder FROM refusals WHERE doc_id=? OR (? IS NOT NULL AND sha256=?) ORDER BY id",
                            (doc_id, sha, sha)).fetchall()
    except sqlite3.OperationalError:
        return []
    return list(dict.fromkeys(r[0] for r in rows))


def _doc_at(cfg: Config, conn: sqlite3.Connection, src: Path):
    """The archived document at `src` (doc_id, sha256), or None (a file still in the inbox)."""
    for r in cfg.roots:
        try:
            rel = rel_posix(r.path, src)
        except ValueError:
            continue
        if not rel.startswith(".."):
            return conn.execute("SELECT doc_id, sha256 FROM documents WHERE root=? AND rel_path=?",
                                (r.name, rel)).fetchone()
    return None


def _name_key(name: str) -> str:
    return re.sub(r"\s+|\(주\)|㈜|주식회사", "", name).casefold()


def known_spelling(name, known: list[str]):
    """The archive's spelling of a name the AI read ('A 식품' -> 'A식품'). Known names are not shown to the AI: a
    model given the list attached them to documents that never mention them."""
    if not isinstance(name, str) or not name.strip():
        return name
    k = _name_key(name)
    return next((c for c in known if _name_key(c) == k), name.strip())


def _llm_place(llm: LLMClient, d: dict, cands: list[dict], folders: dict[str, list[str]],
               examples: list, guidance: list[str], refused: list[str] | None = None) -> dict:
    lines = [f"- {c['folder']} (비슷한 문서: {', '.join(c['examples'])})" for c in cands] or ["- (없음)"]
    ex = [f"- '{e['summary']}' → {e['folder']}" for e in examples] or ["- (없음)"]
    # at most 40 folders: the prompt has to fit the AI's context with room to answer (it grows with every folder)
    shown = [f"- {f} (안의 문서: {', '.join(n) if n else '없음'})" for f, n in folders.items()][:40] or ["- (아직 없음)"]
    rules = [f"- {g}" for g in guidance] or ["- (없음)"]
    text = d["text"][:1200] if d["text"].strip() and not d.get("name_only") else "(내용을 읽지 않은 파일: 이름과 형식만 있음)"
    what = "폴더(안의 파일을 통째로 넣을 분류 폴더를 고름)" if d.get("is_folder") else "문서"
    user = (f"{what}: {d['name']}\n원래 위치: {d.get('rel_path') or '-'}\n제목: {d.get('title') or '-'}\n"
            f"파일 날짜: {d.get('date') or '-'}\n"
            f"내용: {text}\n\n후보 폴더(비슷한 문서가 있는 곳):\n" + "\n".join(lines) +
            "\n\n기존 분류 폴더:\n" + "\n".join(shown) + "\n\n사람이 준 지침:\n" + "\n".join(rules) +
            "\n\n사람이 고친 예시:\n" + "\n".join(ex) +
            ("\n\n사람이 이 문서는 아니라고 한 폴더(고르지 않는다):\n" + "\n".join(f"- {f}" for f in refused)
             if refused else ""))
    return llm.chat_json(PLACE_SYSTEM, user, PLACE_SCHEMA, max_tokens=350)


def guidance_sig(conn: sqlite3.Connection) -> tuple:
    """Changes whenever a rule is added or removed: an answer given under other rules is not applied."""
    try:
        return tuple(conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(id), 0) FROM guidance "
                                  "WHERE active=1").fetchone())
    except sqlite3.OperationalError:
        return ()


def guidance(conn: sqlite3.Connection) -> list[str]:
    """What the user told the AI about filing (from the chat or the guidance list), oldest first."""
    try:
        return [r[0] for r in conn.execute("SELECT text FROM guidance WHERE active=1 ORDER BY id LIMIT 30")]  # = chat.MAX_GUIDANCE
    except sqlite3.OperationalError:
        return []


def _shape(name: str) -> str:
    return re.sub(r"\d", "#", name)


def parallel_ok(folder: str, existing: list[str]) -> bool:
    """A new folder next to ones of the same shape ('2025' beside '2023', '2024'; '3분기' beside '1분기', '2분기')."""
    p = PurePosixPath(folder)
    parent = str(p.parent)
    sibs = [PurePosixPath(f).name for f in existing if str(PurePosixPath(f).parent) == parent and f != folder]
    shape = _shape(p.name)
    return "#" in shape and sum(1 for x in sibs if _shape(x) == shape) >= 2


def named_in(folder: str, rules: list[str]) -> bool:
    """The user's guidance names this folder ('계약서는 계약 폴더로'): it may be made for one document.
    The whole name must be there, not its tail ('개인/서류' or '서류' is not named by '인사서류 폴더')."""
    full = re.sub(r"\s+", "", folder)
    name = re.sub(r"\s+", "", PurePosixPath(folder).name)
    if len(name) < 2:
        return False
    cands = {full} if "/" in folder else {name}
    for cand in cands:
        spaced = r"\s*".join(re.escape(ch) for ch in cand)  # '인사 서류' and '인사서류' alike
        pat = re.compile(r"(?:^|[\s'\"‘“「『(\[,.])" + spaced + r"\s*['\"’”」』]?\s*폴더")
        if any(pat.search(g) for g in rules):
            return True
    return False


def score(v) -> float:
    """A confidence from the AI: a finite number in 0..1 ("0.9" too); anything else (true, "NaN", 7) counts as 0."""
    import math
    if isinstance(v, bool):
        return 0.0
    if isinstance(v, str):
        try:
            v = float(v)
        except ValueError:
            return 0.0
    if not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
        return 0.0
    return float(v)


def recent_examples(conn: sqlite3.Connection, n: int = 8) -> list:
    return [dict(r) for r in conn.execute("SELECT summary, folder FROM examples ORDER BY id DESC LIMIT ?", (n,))]


def _rel_hint(cfg: Config, src: Path) -> str:
    """Where the document is now, relative to the inbox or its root (rules and the AI read it), else its name."""
    bases = ([cfg.inbox] if cfg.inbox else []) + [r.path for r in cfg.roots]
    for b in bases:
        try:
            rel = rel_posix(b, src)
        except ValueError:
            continue
        if not rel.startswith(".."):
            return rel
    return src.name


def place(cfg: Config, conn: sqlite3.Connection, llm: LLMClient | None, src: Path, result) -> Placement:
    """Where a document (or a dropped folder) is filed: an approved rule, else an existing 분류 folder whose documents
    share its subject (or a folder parallel to its siblings, '2025' next to '2024'), else nowhere yet. Nowhere means
    the note stays next to the original (an inbox file waits in 분류대기) with its subject recorded: when enough
    documents share a subject, the grouping step makes a folder for them (organize.grouping)."""
    from .classes import class_folders, clean_class, folder_contents
    rel_hint = _rel_hint(cfg, src)
    d = digest_from_result(src.name, rel_hint, result)
    d["is_folder"] = os.path.isdir(long_path(src))
    d["name_only"] = (getattr(result, "converter", "") == "name" or "이름으로만 찾습니다" in d["text"]
                      or not d["text"].strip())
    if not d["date"]:  # TXT / metadata-less PDF: the file's own date (the index will use the same)
        from datetime import datetime
        try:
            d["date"] = datetime.fromtimestamp(os.stat(long_path(src)).st_mtime).date().isoformat()
        except OSError:
            pass
    known = known_names(conn)
    base = rule_meta(d, known)
    if d["name_only"] and not d["is_folder"]:
        # a file whose text was not read is not filed by its name: a small model sent bills and quotes into a
        # folder by name alone. It waits in 분류대기 (found by name) until the user files it; a dropped folder still
        # moves as one (its name and its files' names say what it is)
        return Placement(rel_dir=None, confidence=0.0, reason=NAME_ONLY_WAIT, project=base.get("project"), meta=base)
    threshold = cfg.organize.auto_threshold
    folders = class_folders(cfg, conn)
    cands = similar_folders(cfg, conn, d, cfg.organize.similar_docs)
    rules = guidance(conn)
    here = None if d["is_folder"] else _doc_at(cfg, conn, src)
    refused = refused_for(conn, here["doc_id"], here["sha256"]) if here else []
    cands = [c for c in cands if not any(same_folder(c["folder"], f) for f in refused)]
    out, llm_failed = None, False
    if llm is not None and llm.enabled:
        try:
            out = _llm_place(llm, d, cands, folder_contents(conn, folders), recent_examples(conn), rules, refused)
            out["customer"] = known_spelling(out.get("customer"), known.get("customers", []))
        except LLMError:
            llm_failed = True
    meta = merge_llm_meta(out, base) if out else dict(base)
    if out and not meta.get("topic"):
        meta["topic"] = "기타"  # read, but no subject given: not read again and again
    if llm_failed:
        meta["source"] = "fallback"  # guessed without the AI: judged again when it answers
    if not meta.get("year") and d["date"]:
        meta["year"] = d["date"][:4]

    # approved 정리 기준 rules are no longer consulted: the user's guidance (분류 기준) is read by the AI instead

    if out is not None:
        from .grouping import _generic, _key
        folder = clean_class(cfg, out.get("folder")) if isinstance(out.get("folder"), str) else None
        conf = score(out.get("confidence"))
        exists = bool(folder) and any(same_folder(folder, f) for f in folders)
        parallel = bool(folder) and not exists and not _generic(folder) and (
            (parallel_ok(folder, folders) and out.get("is_new") is True) or named_in(folder, rules))
        topic = meta.get("topic") or "-"
        reason = str(out.get("reason") or "")[:80] or "AI 판단"
        if folder and any(same_folder(folder, f) for f in refused):
            return Placement(rel_dir=None, confidence=0.0, reason=f"사람이 '{folder}' 폴더는 아니라고 함",
                             project=meta.get("project"), meta=meta)
        if folder and (exists or parallel) and conf >= threshold:
            fits, why = confirm_fit(llm, conn, d, out, folder, folders, rules)
            if fits:
                return Placement(rel_dir=folder, confidence=conf, reason=f"AI: {reason}", project=meta.get("project"),
                                 meta=meta)
            if fits is None:
                meta["source"] = "fallback"  # not checked: judged again when the AI answers
                return Placement(rel_dir=None, confidence=0.0, reason=f"AI가 '{folder}' 폴더를 골랐지만 확인 응답이 없음",
                                 project=meta.get("project"), meta=meta)
            # checked and refused: it waits with its subject (grouping may make its own folder), no suggestion
            return Placement(rel_dir=None, confidence=0.0, reason=f"'{folder}' 폴더와 맞지 않아 기다림: {why or reason}",
                             project=meta.get("project"), meta=meta)
        if folder and exists:  # the AI picked a folder but is not sure: that one is the suggestion
            return Placement(rel_dir=None, confidence=conf, reason=f"AI가 확신하지 못함: {reason}",
                             project=meta.get("project"), meta=meta, suggested_dir=folder)
        n = 1 + sum(1 for (t,) in conn.execute(  # the others of this subject, and this one
            "SELECT m.topic FROM meta m JOIN documents d ON d.doc_id=m.doc_id WHERE d.class_dir IS NULL "
            "AND m.topic IS NOT NULL AND d.status IN ('ok','warning') AND d.rel_path<>?", (d.get("rel_path") or "",))
            if _key(t) == _key(topic))
        need = cfg.organize.min_group
        why = ("어느 주제인지 아직 모름" if topic in ("-", "기타") else
               f"'{topic}' 주제로 곧 폴더를 만듭니다" if need <= 1 else
               f"'{topic}' 주제 문서가 {need}개 모이면 폴더를 만듭니다(지금 {n}개)")
        # no suggestion: a folder that only shares words would be one click from moving the original there
        return Placement(rel_dir=None, confidence=0.0, reason=why, project=meta.get("project"), meta=meta)
    if cands:
        top = cands[0]
        # Without a working AI the look-alike vote only suggests: shared words cannot tell a fire-safety report from
        # the vehicle reports it resembles, and a wrong silent move costs more than one click in 분류대기.
        conf = round(top["share"] * min(1.0, top["support"] / (MIN_SUPPORT + 2)), 3)
        if top["support"] < MIN_SUPPORT:
            why = "비슷한 문서가 적음"
        elif top["share"] < 0.6:
            why = "비슷한 문서가 여러 폴더에 흩어져 있음"
        else:
            why = f"비슷한 문서가 모인 폴더({top['support']}건: {', '.join(top['examples'][:2])})"
        why += " — AI 응답이 없어 확인 필요" if llm_failed else " — AI 없이 찾은 추천"
        return Placement(rel_dir=None, confidence=min(conf, threshold - 0.01), reason=why,
                         project=meta.get("project"), meta=meta, suggested_dir=top["folder"])
    return Placement(rel_dir=None, confidence=0.0,
                     reason="AI 응답이 없고 비슷한 문서도 아직 없음" if llm_failed else "비슷한 문서가 아직 없음",
                     project=meta.get("project"), meta=meta)
