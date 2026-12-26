"""AI와 대화: the user writes one message; the AI only reads what is asked (find, answer from the documents, summarize,
a filing rule, move, how things stand) and the program does it. Saving a rule and moving documents wait for the user's button
([이 기준 저장] / [옮기기]); a move is applied only to documents still filed where they were when it was proposed."""
from __future__ import annotations

import contextlib
import re
import sqlite3
import uuid
from pathlib import PurePosixPath

from .config import Config
from .db import log_event, now_iso, under
from .llm.client import LLMClient, LLMError

MAX_GUIDANCE = 30  # rules the AI is given (organize.placer.guidance reads at most this many)
INTENTS = ["search", "ask", "summary", "overview", "guide", "move", "unfile", "status", "other"]
ROUTE_SCHEMA = {
    "type": "object",
    "properties": {"intent": {"type": "string", "enum": INTENTS}, "query": {"type": "string"},
                   "refs": {"type": "array", "items": {"type": "integer"}}, "folder": {"type": "string"},
                   "rule": {"type": "string"}, "reply": {"type": "string"}},
    "required": ["intent", "query", "refs", "folder", "rule", "reply"],
}
ROUTE_SYSTEM = (
    "문서 보관 프로그램의 대화창이다. 사용자의 말을 읽고 할 일 하나를 고른다.\n"
    "- search: 문서를 찾아 달라는 말. query에 찾을 내용.\n"
    "- ask: 문서 안에 적힌 내용을 묻는 질문(언제, 얼마, 누구, 무엇이라고 적혀 있는지, 어떻게 했는지 등)."
    " query에 그 내용이 있을 문서를 찾을 단어를 적는다. 직전에 보여 준 문서를 가리키면 refs에 그 번호.\n"
    "- summary: 문서나 폴더에 무엇이 있는지 알려 달라는 말. 직전에 보여 준 문서를 가리키면 refs에 그 번호를,"
    " 아니면 query에 문서를 찾을 말을, 폴더면 folder에 폴더 이름을 적는다.\n"
    "- overview: 보관한 문서 전체에 어떤 문서·내용이 있는지 묻는 말(특정 문서나 폴더를 가리키지 않음).\n"
    "- guide: 앞으로 분류할 때 지킬 기준을 알려 주는 말(어떤 문서는 어느 폴더로, 무엇끼리는 묶지 말라 등)."
    " rule에 그 기준을 한 문장으로 적는다.\n"
    "- move: 이미 있는 문서를 어느 폴더로 옮기라는 말. 문서는 refs나 query로, 옮길 폴더는 folder에.\n"
    "- unfile: 분류 폴더에 잘못 들어간 문서를 빼라는 말('아닌데 왜 넣었어', '넣지 마', '빼 줘', '다시 분류해')."
    " 폴더 이름이 나와도 그 폴더로 옮기라는 뜻이 아니다. 문서는 refs나 query로, 빼낼 폴더는 folder에.\n"
    "- status: 프로그램이 지금 하는 일, 분류가 얼마나 됐는지, 기다리는 문서, 쓰고 있는 AI 모델 같은 상태를 묻는 말.\n"
    "- other: 그 밖의 말. reply에 한두 문장으로 답한다. 이 프로그램에 대한 질문은 '프로그램 정보'에 적힌 사실로만"
    " 답하고, 거기 없으면 모른다고 한다.\n"
    "사용자의 말이 직전 말을 고치거나 덧붙이는 것이면('○○ 쪽 말이야', '그거 말고 ○○') 직전 말과 합쳐 할 일과"
    " 칸을 고른다.\n"
    "쓰지 않는 칸은 빈 문자열이나 빈 목록. 사실을 지어내지 않는다. JSON만 출력."
)
ANSWER_SCHEMA = {"type": "object", "properties": {"found": {"type": "boolean"}, "answer": {"type": "string"},
                                               "sources": {"type": "array", "items": {"type": "integer"}}},
                 "required": ["found", "answer", "sources"]}
ANSWER_SYSTEM = ("문서에서 뽑은 부분들을 읽고 사용자의 질문에 답한다. 뽑은 부분에 적힌 내용만 쓰고 추측하지 않는다."
                 " found: 뽑은 부분에 질문의 답이 적혀 있으면 true, 없으면 false. answer: 답 두세 문장."
                 " sources: 답의 근거가 된 부분의 번호. JSON만 출력.")
UNIT_GAP = re.compile(r"(\d) (년|월|일|개|건|명|차|분기|시|분|원|%)")  # a small model writes '2020 년 1 월'

ASK_CHARS = 2400   # passages given to the AI: with the question they fit one slot of a small GPU's context
ASK_PIECE = 800    # characters around the match, per passage
SUMMARY_SCHEMA = {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "string"}}},
                  "required": ["lines"]}
SUMMARY_SYSTEM = ("문서 내용을 읽고 핵심을 3~5줄로 정리한다. 줄마다 한 가지 사실. 문서에 없는 내용은 쓰지 않는다."
                  " JSON만 출력.")


def help_examples(folders: list[str]) -> list[str]:
    """Examples to type, with one of the user's own folders when there is one (no made-up business words)."""
    f = PurePosixPath(folders[0]).name if folders else None
    ex = ["작년에 만든 보고서 찾아줘", "1번 문서에 마감일이 언제라고 적혀 있어?", "첫 번째 문서 요약해줘", f"{f} 폴더에 뭐가 있어?" if f else None,
          "앞으로 회의록은 회의 폴더에 넣어줘", f"2번 문서를 {f} 폴더로 옮겨줘" if f else "2번 문서를 회의 폴더로 옮겨줘",
          f"{f} 폴더의 1번 문서는 잘못 들어갔어, 빼줘" if f else None, "분류 얼마나 됐어?"]
    return [x for x in ex if x]


def help_text(folders: list[str]) -> str:
    return "이렇게 말해 보세요: " + ", ".join(f'"{x}"' for x in help_examples(folders))


# 'not that folder' words: a message with them is a take-out, unless it also says where to put the documents
NEGATIVE = re.compile(r"아닌데|아니잖|아니야|아니라니까|넣지\s*마|넣지\s*말|빼\s*(줘|주|라|고|서|내)|잘못\s*(들어|넣|분류)|재분류|"
                      r"다시\s*분류")
MOVE_TO = re.compile(r"(으로|로)\s*(옮|넣|보내)")
# questions about the program itself (which AI, where the files are): the program answers from its settings, never
# the model about itself (a 4B model said "저는 AI 모델이 아닙니다", "원본 경로는 관리하지 않습니다")
MODEL_Q = re.compile(r"모델|[49]\s*[bB]\b|qwen|큐웬|퀜|무슨\s*AI|어떤\s*AI|AI\s*(종류|버전|이름)", re.I)
PATH_Q = re.compile(r"경로|위치|어디\s*(에|있|저장|야|예요|인가)")
PATH_WHAT = re.compile(r"원본|문서함|노트|입력|파일|폴더|저장|옵시디언|obsidian", re.I)
PLURAL = re.compile(r"들(을|를|은|는|이|의)?\b|들\s|모두|전부|각각|다\s*(요약|정리)")
# 'what is in the archive': the whole collection, not one document to find ('보관돼 있는 문서에 어떤 내용이 있어?')
OVERVIEW_Q = re.compile(r"(보관|저장|전체|모든|모두|가진|있는)\S*\s*(문서|자료|파일)|(문서|자료|파일)들?\S*\s*(전체|전부|모두)")
OVERVIEW_SYSTEM = ("보관된 문서 목록을 보고 어떤 문서들이 있는지 3~5줄로 알려 준다. 비슷한 문서끼리 묶어서 한 줄에 한 묶음."
                   " 목록에 있는 것만 쓰고 지어내지 않는다. JSON만 출력.")
EXT_LABEL = {"docx": "Word", "doc": "Word", "pptx": "PPT", "ppt": "PPT", "pdf": "PDF", "txt": "TXT", "xlsx": "엑셀",
             "xls": "엑셀", "xlsb": "엑셀", "xlsm": "엑셀", "csv": "엑셀", "hwp": "한글", "hwpx": "한글", "jpg": "사진",
             "jpeg": "사진", "png": "사진"}
UNIT_GAP_S = re.compile(r"(\d) (년|월|일|개|건|명|차|분기|시|분|원|%)")
EVERY = re.compile(r"전부|모두|싹\s*다|다\s*빼")


def _norm(t: str) -> str:
    return re.sub(r"[\s_\-·,.()\[\]'\"]+", "", t).casefold()


def named_docs(rows, message: str, folder: str | None = None) -> list[str]:
    """Documents whose names the message mentions ('가 보고서, 나 계획서는 …'): a name counts when the
    message holds its start (at least 6 letters of it, or all of a shorter name). rows: (doc_id, rel_path)."""
    msg = _norm(message)
    skip = _norm(PurePosixPath(folder).name) if folder else None
    out = []
    for doc_id, rel in rows:
        key = _norm(re.sub(r"\s*\(\d+\)$", "", PurePosixPath(rel).stem))
        if len(key) < 2:
            continue
        need = min(len(key), 6)
        hit = next((n for n in range(len(key), need - 1, -1) if key[:n] in msg), 0)
        if hit and key[:hit] != skip:
            out.append(doc_id)
    return out


ORDINALS = {"첫": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10}


def numbers_in(message: str) -> list[int]:
    """'2번', '3 번째', '첫 번째' -> the list numbers the user points at (read by the program, not the AI)."""
    out = [int(x) for x in re.findall(r"(\d+)\s*번", message)]
    out += [ORDINALS[w] for w in re.findall(r"(첫|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*번\s*째", message)]
    return list(dict.fromkeys(out))


def card(conn: sqlite3.Connection, doc_id: str, snippet: str | None = None) -> dict | None:
    """A document as the chat shows it: name, where its note is filed (or waits), what it is."""
    r = conn.execute("SELECT d.doc_id, d.root, d.rel_path, d.class_dir, d.status, m.summary, m.topic FROM documents d "
                     "LEFT JOIN meta m ON m.doc_id=d.doc_id WHERE d.doc_id=?", (doc_id,)).fetchone()
    if r is None:
        return None
    where = r["class_dir"] or f"분류 전 · {r['root']}/{PurePosixPath(r['rel_path']).parent}".rstrip("/.")
    return {"doc_id": r["doc_id"], "name": PurePosixPath(r["rel_path"]).name, "where": where,
            "summary": r["summary"] or "", "snippet": snippet or "", "missing": r["status"] == "missing"}


def _cards(conn, lock, ids: list[str], snippets: dict | None = None) -> list[dict]:
    with lock:
        out = [card(conn, i, (snippets or {}).get(i)) for i in ids]
    return [c for c in out if c]


def _status_text(cfg: Config, conn: sqlite3.Connection, ingest: dict | None) -> str:
    from .organize.classes import class_folders
    one = lambda q, *a: conn.execute(q, a).fetchone()[0]  # noqa: E731
    total = one("SELECT COUNT(*) FROM documents WHERE status IN ('ok','warning')")
    filed = one("SELECT COUNT(*) FROM documents WHERE status IN ('ok','warning') AND class_dir IS NOT NULL")
    from .ingest.service import READABLE  # what the background AI reads: documents with text
    unread = one("SELECT COUNT(*) FROM documents d LEFT JOIN meta m ON m.doc_id=d.doc_id WHERE d.status IN "
                 f"('ok','warning') AND {READABLE} AND d.class_dir IS NULL AND (m.topic IS NULL OR m.topic='')")
    pending = one("SELECT COUNT(*) FROM review WHERE kind='classify' AND resolved=0")
    from collections import Counter
    tops = Counter(PurePosixPath(r[0]).parts[0] for r in conn.execute(
        "SELECT class_dir FROM documents WHERE class_dir IS NOT NULL AND status IN ('ok','warning')"))
    folders = sorted({PurePosixPath(f).parts[0] for f in class_folders(cfg, conn)} | set(tops))
    top = [{"class_dir": f, "n": n} for f, n in tops.most_common(5)]
    lines = [f"보관한 문서 {total}개 가운데 {filed}개가 분류 폴더에 들어갔습니다.",
             f"AI가 아직 읽지 않은 문서 {unread}개, 비슷한 문서가 모이기를 기다리는 문서 {total - filed - unread}개"
             f"(입력에서 온 분류 대기 {pending}건 포함)입니다."]
    if folders:
        lines.append(f"분류 폴더 {len(folders)}개" + (": " + ", ".join(f"{r['class_dir']}({r['n']})" for r in top)
                                                 if top else ""))
    cl = (ingest or {}).get("classify") or {}
    if cl.get("current"):
        lines.append(f"지금 읽는 문서: {cl['current']}")
    inbox = (ingest or {}).get("inbox") or {}
    if inbox.get("current"):
        lines.append(f"입력 폴더 처리 중: {inbox['current']}")
    return "\n".join(lines)


_model_cache: dict = {}


def model_name(cfg: Config) -> str | None:
    """The model file the AI server runs: the settings, else the server's own answer (kept a minute)."""
    import time
    path = cfg.llm.model_path
    if not path:
        hit = _model_cache.get(cfg.llm.base_url)
        if hit and time.monotonic() - hit[1] < 60:
            path = hit[0]
        else:
            try:
                import httpx
                r = httpx.get(cfg.llm.base_url.rstrip("/") + "/models", timeout=3, trust_env=False)
                path = r.json()["data"][0]["id"]
            except Exception:  # noqa: BLE001 - no answer: said so
                path = None
            _model_cache[cfg.llm.base_url] = (path, time.monotonic())
    return PurePosixPath(str(path).replace("\\", "/")).stem if path else None


def model_text(cfg: Config) -> str:
    name = model_name(cfg)
    if not name:
        return "AI 서버가 모델 이름을 알려 주지 않습니다. '처리 현황'에서 AI가 켜져 있는지 확인해 주세요."
    return (f"지금 쓰는 AI 모델은 {name}입니다. 이 PC 안의 AI 서버(llama-server)에서 돌아가고, 문서 내용은 밖으로"
            " 나가지 않습니다. 모델은 설치 폴더의 change-model.ps1로 바꿉니다.")


def paths_text(cfg: Config, conn, ids: list[str]) -> str:
    """Where the originals, the inbox and the notes are (and the documents pointed at)."""
    lines = []
    for i in ids[:5]:
        row = conn.execute("SELECT root, rel_path FROM documents WHERE doc_id=?", (i,)).fetchone()
        if row:
            try:
                lines.append(f"- {PurePosixPath(row['rel_path']).name}: {cfg.root(row['root']).path / row['rel_path']}")
            except KeyError:
                pass
    if lines:
        lines.insert(0, "말씀하신 문서의 원본 위치:")
        lines.append("")
    lines.append("원본 파일이 있는 문서함:")
    for r in cfg.roots:
        what = "새 문서를 모아 두는 곳(입력 폴더에 넣은 파일이 여기로 옮겨짐)" if r.mode == "target" else \
            "기존 문서 폴더(원본은 옮기지 않고 노트만 만듦)"
        lines.append(f"- {r.name}: {r.path} — {what}")
    if cfg.inbox:
        lines.append(f"입력 폴더(새 파일을 넣는 곳): {cfg.inbox}")
    lines.append(f"노트 폴더(Obsidian으로 여는 곳): {cfg.vault}")
    return "\n".join(lines)


def _facts(cfg: Config, conn) -> str:
    total = conn.execute("SELECT COUNT(*) FROM documents WHERE status IN ('ok','warning')").fetchone()[0]
    return "\n".join([f"- 문서함 {r.name}: {r.path}" for r in cfg.roots] +
                     ([f"- 입력 폴더: {cfg.inbox}"] if cfg.inbox else []) +
                     [f"- 노트 폴더: {cfg.vault}", f"- 보관한 문서: {total}개"])


def _overview(cfg: Config, conn, lock, llm: LLMClient) -> str:
    """What the archive holds: counts by type and folder (the program), and what kinds of documents (the AI, from the
    summaries the background reading wrote; one line per folder when there are many documents)."""
    from collections import Counter, defaultdict
    with lock:
        rows = conn.execute("SELECT d.rel_path, d.ext, d.class_dir, m.topic, m.summary FROM documents d LEFT JOIN meta m "
                            "ON m.doc_id=d.doc_id WHERE d.status IN ('ok','warning') ORDER BY d.class_dir, d.rel_path").fetchall()
    if not rows:
        return "아직 보관한 문서가 없습니다. 입력 폴더에 파일을 넣거나 문서함에 문서를 두면 여기서 찾을 수 있습니다."
    kinds = Counter(EXT_LABEL.get((r["ext"] or "").lower().lstrip("."), "기타") for r in rows)
    folders = Counter(PurePosixPath(r["class_dir"]).parts[0] for r in rows if r["class_dir"])
    head = (f"보관한 문서는 {len(rows)}개입니다(" + ", ".join(f"{k} {n}" for k, n in kinds.most_common()) + ")."
            + (f"\n분류 폴더 {len(folders)}개: " + ", ".join(f"{f}({n})" for f, n in folders.most_common(8))
               + (" 외" if len(folders) > 8 else "") if folders else ""))
    if len(rows) <= 60:
        lines = [f"- {PurePosixPath(r['rel_path']).name}: {(r['summary'] or r['topic'] or '')[:80]}" for r in rows]
    else:  # many: each folder with a few of its documents, then the unfiled subjects
        by = defaultdict(list)
        for r in rows:
            by[PurePosixPath(r["class_dir"]).parts[0] if r["class_dir"] else "(분류 전)"].append(r)
        lines = [f"- {f} ({len(v)}개): " + "; ".join((x["topic"] or PurePosixPath(x["rel_path"]).stem)[:30] for x in v[:4])
                 for f, v in sorted(by.items(), key=lambda kv: -len(kv[1]))[:40]]
    text, used = [], 0
    for ln in lines:
        if used + len(ln) > 3000:
            break
        text.append(ln)
        used += len(ln)
    try:
        out = llm.chat_json(OVERVIEW_SYSTEM, "문서 목록:\n" + "\n".join(text), SUMMARY_SCHEMA, max_tokens=400)
        got = out.get("lines") if isinstance(out, dict) else None
        body = [UNIT_GAP_S.sub(r"\1\2", str(x).strip()).lstrip("-• ") for x in (got if isinstance(got, list) else [])
                if str(x).strip()][:6]
    except LLMError:
        body = []
    return head + ("\n\n" + "\n".join(f"- {x}" for x in body) if body else "")


def _find(engine, lock, query: str, n: int) -> list[str]:
    if not query.strip():
        return []
    with lock:
        res = engine.search(query, limit=n)
    seen, out = set(), []
    for r in res.get("results") or []:
        if r["doc_id"] not in seen:
            seen.add(r["doc_id"])
            out.append(r["doc_id"])
    return out[:n]


def _piece(text: str, words: list[str], size: int = ASK_PIECE) -> str:
    """The part of a section around the first word of the question it contains (the start when none)."""
    low = text.lower()
    at = min([i for i in (low.find(w.lower()) for w in words if len(w) >= 2) if i >= 0], default=0)
    start = max(0, at - size // 3)
    return ("…" if start else "") + text[start:start + size].strip() + ("…" if start + size < len(text) else "")


def _passages(conn, lock, engine, query: str, refs: list[str]) -> list[dict]:
    """Up to ASK_CHARS of the sections that match the question: the documents pointed at, else the best search hits."""
    words = [w for w in re.split(r"\s+", query) if w]
    with lock:
        if refs:
            secs = [conn.execute("SELECT sec_id FROM sections WHERE doc_id=? ORDER BY ord", (d,)).fetchall() for d in refs]
            # the sections of a pointed-at document that share the most words with the question
            picked = []
            for d, rows in zip(refs, secs):
                scored = []
                for (sid,) in rows:
                    t = (conn.execute("SELECT text FROM sections WHERE sec_id=?", (sid,)).fetchone() or [""])[0] or ""
                    scored.append((sum(t.lower().count(w.lower()) for w in words), sid))
                picked += [(d, sid) for _, sid in sorted(scored, key=lambda x: -x[0])[:2]]
        else:
            res = engine.search(query, limit=4, partial=True) if query.strip() else {"results": []}
            picked = [(r["doc_id"], h["sec_id"]) for r in res.get("results") or [] for h in (r.get("hits") or [])[:2]]
        out, used = [], 0
        for doc_id, sid in picked:
            row = conn.execute("SELECT s.text, d.rel_path FROM sections s JOIN documents d ON d.doc_id=s.doc_id "
                               "WHERE s.sec_id=?", (sid,)).fetchone()
            if row is None or not (row["text"] or "").strip() or "이름으로만 찾습니다" in row["text"][:200]:
                continue
            piece = _piece(row["text"], words, min(ASK_PIECE, ASK_CHARS - used))
            if len(piece) < 40 and out:
                break
            out.append({"doc_id": doc_id, "name": PurePosixPath(row["rel_path"]).name, "text": piece})
            used += len(piece)
            if used >= ASK_CHARS - 40:
                break
    return out


def _answer(conn, lock, engine, llm: LLMClient, question: str, query: str, refs: list[str]) -> dict:
    """Read the matching parts of the documents and answer from them, with the documents the answer came from."""
    parts = _passages(conn, lock, engine, query or question, refs)
    if not parts:
        return {"intent": "ask", "docs": [], "proposal": None,
                "reply": "질문에 맞는 문서를 찾지 못했습니다. 문서에 있을 만한 단어를 넣어 다시 물어보세요."}
    user = "\n\n".join(f"[{i}] {p['name']}\n{p['text']}" for i, p in enumerate(parts, 1)) + f"\n\n질문: {question}"
    try:
        out = llm.chat_json(ANSWER_SYSTEM, user, ANSWER_SCHEMA, max_tokens=400)
    except LLMError as e:
        return {"intent": "ask", "docs": _cards(conn, lock, list(dict.fromkeys(p["doc_id"] for p in parts))),
                "proposal": None, "reply": f"AI가 답하지 않습니다({e}). 찾은 문서를 직접 열어 보세요."}
    out = out if isinstance(out, dict) else {}
    answer = UNIT_GAP.sub(r"\1\2", str(out.get("answer") or "").strip())
    src = [i for i in (out.get("sources") or []) if isinstance(i, int) and not isinstance(i, bool) and 1 <= i <= len(parts)]
    found = bool(answer) and out.get("found") is not False  # the AI says whether the parts hold the answer
    ids = list(dict.fromkeys(parts[i - 1]["doc_id"] for i in src)) if found and src else []
    ids = ids or list(dict.fromkeys(p["doc_id"] for p in parts))
    if not found:
        return {"intent": "ask", "docs": _cards(conn, lock, ids), "proposal": None,
                "reply": "찾은 문서에서는 답을 찾지 못했습니다. 아래 문서를 직접 열어 보거나 다른 말로 물어보세요."}
    names = list(dict.fromkeys(parts[i - 1]["name"] for i in src))
    return {"intent": "ask", "docs": _cards(conn, lock, ids), "proposal": None,
            "reply": answer + ("\n근거: " + ", ".join(names) if names else "\n(아래 문서에서 찾은 내용입니다)")}


def _summarize(cfg: Config, conn, lock, llm: LLMClient, doc_id: str) -> str:
    from .ingest.pipeline import result_from_db
    with lock:
        row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        res = result_from_db(conn, row) if row else None
    if res is None:
        return "문서를 찾지 못했습니다."
    name = PurePosixPath(row["rel_path"]).name
    text = "\n".join(s.md for s in res.sections)[:4000]
    if "이름으로만 찾습니다" in text[:400] or not text.strip():
        return f"{name}은(는) 내용을 읽지 않고 이름으로만 보관한 파일이라 요약할 수 없습니다."
    out = llm.chat_json(SUMMARY_SYSTEM, f"문서: {name}\n\n{text}", SUMMARY_SCHEMA, max_tokens=400)
    got = out.get("lines") if isinstance(out, dict) else None
    lines = [UNIT_GAP_S.sub(r"\1\2", str(x).strip()) for x in (got if isinstance(got, list) else []) if str(x).strip()][:6]
    return f"{name}\n" + "\n".join(f"- {x.lstrip('-• ').strip()}" for x in lines) if lines else "요약하지 못했습니다."


def handle(cfg: Config, conn: sqlite3.Connection, engine, llm: LLMClient | None, message: str,
           shown: list[str] | None = None, lock=None, ingest: dict | None = None, prev: str | None = None) -> dict:
    """One message -> {'intent', 'reply', 'docs', 'proposal'}. shown: doc ids the previous answer listed (1, 2, ...)."""
    from .organize.classes import class_folders, clean_class
    from .organize.fs import same_folder
    lock = lock or contextlib.nullcontext()
    message, shown = message.strip()[:500], [str(x) for x in (shown or [])][:20]
    if llm is None or not llm.enabled:
        ids = _find(engine, lock, message, 8)
        return {"intent": "search", "docs": _cards(conn, lock, ids), "proposal": None,
                "reply": "AI가 꺼져 있어 적은 말 그대로 찾았습니다." + ("" if ids else " 찾은 문서가 없습니다.")}
    with lock:
        folders = class_folders(cfg, conn)
        before = [card(conn, i) for i in shown]
        facts = _facts(cfg, conn)
    ctx = "\n".join(f"{i}. {c['name']} — {c['summary'][:40]}" for i, c in enumerate(before, 1) if c) or "(없음)"
    user = (f"프로그램 정보:\n{facts}\n\n직전에 보여 준 문서:\n{ctx}\n\n"
            f"분류 폴더: {', '.join(folders[:60]) or '(아직 없음)'}\n\n직전 사용자 말: {(prev or '').strip()[:300] or '(없음)'}\n\n"
            f"사용자: {message}")
    try:
        r = llm.chat_json(ROUTE_SYSTEM, user, ROUTE_SCHEMA, max_tokens=250)
    except LLMError as e:
        return {"intent": "error", "docs": [], "proposal": None, "reply": f"AI가 답하지 않습니다({e}). 잠시 뒤 다시 해 보세요."}
    r = r if isinstance(r, dict) else {}
    intent = r.get("intent") if r.get("intent") in INTENTS else "other"
    if intent == "move" and NEGATIVE.search(message) and not MOVE_TO.search(message):
        intent = "unfile"  # 'X가 아닌데 왜 넣어, 재분류해' is not 'put it into X' (a small model read it so)
    text_of = lambda k: r.get(k).strip() if isinstance(r.get(k), str) else ""  # noqa: E731  (a model may send a number)
    query, folder_in = text_of("query"), text_of("folder")
    raw_refs = r.get("refs") if isinstance(r.get("refs"), list) else []
    nums = numbers_in(message)
    if nums and intent in ("summary", "ask", "move", "unfile"):
        bad = [n for n in nums if not 1 <= n <= len(shown)]
        if bad:
            return {"intent": intent, "docs": _cards(conn, lock, shown), "proposal": None,
                    "reply": f"{bad[0]}번 문서가 목록에 없습니다." + (f" 바로 앞에 보여 드린 문서는 {len(shown)}개입니다."
                                                              if shown else " 먼저 문서를 찾아 주세요.")}
        refs = [shown[n - 1] for n in nums]
    else:
        refs = [shown[i - 1] for i in raw_refs if isinstance(i, int) and not isinstance(i, bool) and 1 <= i <= len(shown)]

    if intent == "search":
        from .search.clue import clue_search
        res = clue_search(engine, llm, query or message, limit=8, lock=lock, rerank=False)  # cards: no re-ranking wait
        hits = res.get("results") or []
        docs = _cards(conn, lock, [h["doc_id"] for h in hits], {h["doc_id"]: h.get("snippet") for h in hits})
        return {"intent": intent, "docs": docs, "proposal": None,
                "reply": f"{len(docs)}건 찾았습니다." if docs else "찾은 문서가 없습니다. 다른 말로 물어보세요."}

    if intent == "ask":
        return _answer(conn, lock, engine, llm, message, query, refs)

    def folder_named(strict: bool = True):
        f = next((x for x in folders if folder_in and same_folder(x, folder_in)), None)
        if f is None:  # a small model may leave folder empty: the name in the message decides
            pat = r"\s*폴더" if strict else ""
            named = [x for x in folders if re.search(re.escape(PurePosixPath(x).name) + pat, message)]
            f = max(named, key=len) if named else None
        return f

    if intent == "overview" or (intent == "summary" and not refs and not nums and OVERVIEW_Q.search(message)
                                and not (folder_in or "폴더" in message)):
        return {"intent": "overview", "docs": [], "proposal": None, "reply": _overview(cfg, conn, lock, llm)}

    if intent == "summary":
        f = folder_named() if folder_in or "폴더" in message else None
        if f and (not refs or PurePosixPath(f).name in message) and not nums:
            with lock:
                ids = [x[0] for x in conn.execute(
                    "SELECT doc_id FROM documents WHERE (class_dir=? OR class_dir LIKE ? ESCAPE '\\') AND status IN ('ok','warning')"
                    " ORDER BY rel_path LIMIT 30", (f, under(f)))]
                n = conn.execute("SELECT COUNT(*) FROM documents WHERE (class_dir=? OR class_dir LIKE ? ESCAPE '\\') AND status "
                                 "IN ('ok','warning')", (f, under(f))).fetchone()[0]
            return {"intent": intent, "docs": _cards(conn, lock, ids), "proposal": None,
                    "reply": f"'{f}' 폴더에 문서 {n}개가 있습니다." + (" 앞의 30개를 보여 드립니다." if n > 30 else "")}
        many = 3 if PLURAL.search(message) or len(refs) > 1 else 1  # '분기실적들 요약': each of them, up to 3
        ids = refs[:many] or _find(engine, lock, query or message, many)
        if not ids:
            return {"intent": intent, "docs": [], "proposal": None, "reply": "요약할 문서를 찾지 못했습니다. 문서 이름을 적어 주세요."}
        parts = []
        for i in ids:
            try:
                parts.append(_summarize(cfg, conn, lock, llm, i))
            except LLMError as e:
                parts.append(f"AI가 답하지 않습니다({e}).")
        text = "\n\n".join(parts)
        return {"intent": intent, "docs": _cards(conn, lock, ids), "proposal": None, "reply": text}

    if intent == "guide":
        rule = (text_of("rule") or message)[:200]
        return {"intent": intent, "docs": [], "proposal": {"kind": "guide", "text": rule},
                "reply": f"이 기준을 저장할까요?\n\"{rule}\"\n저장하면 분류 대기 문서를 이 기준으로 다시 판단하고 비슷한 문서를"
                         " 묶을 때도 따릅니다. 이미 분류된 문서는 옮기지 않습니다. 잘못 들어간 문서는 \"…는 빼줘\"라고"
                         " 말하면 빼서 다시 분류합니다."}

    if intent == "move":
        folder = clean_class(cfg, folder_in) if folder_in else None
        cands = refs or _find(engine, lock, query, 3)
        docs = _cards(conn, lock, cands)
        if not docs:
            return {"intent": intent, "docs": [], "proposal": None, "reply": "옮길 문서를 찾지 못했습니다. 문서 이름을 적어 주세요."}
        if not folder:
            return {"intent": intent, "docs": docs, "proposal": None,
                    "reply": "어느 폴더로 옮길까요? 폴더 이름을 적어 주세요." if not folder_in else
                    f"'{folder_in}'은(는) 폴더 이름으로 쓸 수 없습니다. 다른 이름을 적어 주세요."}
        pick = docs if refs else docs[:1]
        new = not any(same_folder(folder, x) for x in folders)
        more = "" if refs or len(docs) == 1 else " 다른 문서라면 아래 번호로 말씀해 주세요(예: \"2번을 옮겨줘\")."
        with lock:  # where each document is now: applied only if still there (not re-filed or replaced meanwhile)
            was = {c["doc_id"]: _where_now(conn, c["doc_id"]) for c in pick}
        return {"intent": intent, "docs": docs, "proposal": {"kind": "move", "doc_ids": [c["doc_id"] for c in pick],
                                                             "folder": folder, "new": new, "was": was},
                "reply": f"'{folder}'{' (새 폴더)' if new else ''}로 옮길까요?\n" +
                         "\n".join(f"- {c['name']} (지금: {c['where']})" for c in pick) +
                         "\n옮기면 앞으로 비슷한 문서를 분류할 때 예시로 씁니다." + more}

    if intent == "unfile":
        f = folder_named(strict=False)
        in_f = ("SELECT doc_id, rel_path FROM documents WHERE (class_dir=? OR class_dir LIKE ? ESCAPE '\\') "
                "AND status IN ('ok','warning') ORDER BY rel_path")
        with lock:
            if refs:
                ids = [i for i in refs if (_where_now(conn, i) or [None])[0]]
            else:
                rows = (conn.execute(in_f + " LIMIT 3000", (f, under(f))).fetchall() if f else
                        conn.execute("SELECT doc_id, rel_path FROM documents WHERE class_dir IS NOT NULL AND status IN "
                                     "('ok','warning') LIMIT 3000").fetchall())
                ids = named_docs(rows, message, f)[:20]
                if not ids and f and EVERY.search(message):
                    ids = [r[0] for r in rows][:30]
        if not ids and not refs and not f and query:
            found = _find(engine, lock, query, 8)
            with lock:
                ids = [i for i in found if (_where_now(conn, i) or [None])[0]][:5]
        if not ids:
            if f:
                with lock:
                    listed = [r[0] for r in conn.execute(in_f + " LIMIT 30", (f, under(f)))]
                return {"intent": intent, "docs": _cards(conn, lock, listed), "proposal": None,
                        "reply": f"'{f}' 폴더에 있는 문서입니다. 뺄 문서를 번호로 알려 주세요(예: \"1번 3번 빼줘\")."
                                 " 전부 빼려면 \"전부 빼줘\"라고 하세요."}
            return {"intent": intent, "docs": [], "proposal": None,
                    "reply": "어느 폴더의 어떤 문서를 뺄까요? 문서 이름이나 폴더 이름을 적어 주세요."
                             " 아직 분류 대기 중인 문서는 뺄 필요가 없습니다."}
        docs = _cards(conn, lock, ids)
        with lock:
            was = {c["doc_id"]: _where_now(conn, c["doc_id"]) for c in docs}
        return {"intent": intent, "docs": docs, "proposal": {"kind": "unfile", "doc_ids": [c["doc_id"] for c in docs],
                                                             "was": was},
                "reply": "이 문서를 지금 폴더에서 빼서 다시 분류할까요?\n" +
                         "\n".join(f"- {c['name']} (지금: {c['where']})" for c in docs) +
                         "\n뺀 문서는 AI가 같은 폴더에 다시 넣지 않습니다."}

    if intent in ("status", "other") and MODEL_Q.search(message):
        return {"intent": "status", "docs": [], "proposal": None, "reply": model_text(cfg)}
    if intent in ("status", "other") and PATH_Q.search(message) and PATH_WHAT.search(message):
        ids = refs or [shown[n - 1] for n in nums if 1 <= n <= len(shown)]  # '1번 원본은 어디 있어?'
        with lock:
            text = paths_text(cfg, conn, ids)
        return {"intent": "status", "docs": _cards(conn, lock, ids) if ids else [], "proposal": None, "reply": text}
    if intent == "status":
        with lock:
            return {"intent": intent, "docs": [], "proposal": None, "reply": _status_text(cfg, conn, ingest)}

    reply = text_of("reply")[:400]
    # no list of example sentences under the answer (the user did not want it)
    return {"intent": "other", "docs": [], "proposal": None,
            "reply": reply or "무엇을 할지 알아듣지 못했습니다. 찾을 문서나 궁금한 내용을 적어 주세요."}


def apply(cfg: Config, conn: sqlite3.Connection, proposal: dict, lock=None, ingestor=None) -> dict:
    """Do what the user confirmed: save a filing rule, or move documents (their notes; an inbox-side original too)."""
    from .organize.classes import clean_class, set_class
    lock = lock or contextlib.nullcontext()
    kind = proposal.get("kind")
    if kind == "guide":
        text = str(proposal.get("text") or "").strip()[:200]
        if not text:
            raise ValueError("저장할 기준이 비었습니다")
        with lock:
            n = conn.execute("SELECT COUNT(*) FROM guidance WHERE active=1").fetchone()[0]
            if n >= MAX_GUIDANCE:  # the AI reads this many; one more would be listed but never followed
                raise ValueError(f"분류 기준은 {MAX_GUIDANCE}개까지 둘 수 있습니다. 안 쓰는 기준을 지우고 다시 저장하세요")
            conn.execute("INSERT INTO guidance(ts, text, active) VALUES (?,?,1)", (now_iso(), text))
            log_event(conn, "guidance_added", detail={"text": text})
        if ingestor is not None:
            ingestor.rejudge_soon()
        return {"reply": "기준을 저장했습니다. 분류 대기 문서를 곧 다시 판단합니다. 이미 분류된 문서는 \"…를 … 폴더로"
                         " 옮겨줘\"라고 말하면 옮깁니다. 저장한 기준은 분류·정리 탭의 '분류 기준'에서 지울 수 있습니다."}
    if kind == "move":
        folder = clean_class(cfg, proposal.get("folder"))
        ids = [str(x) for x in proposal.get("doc_ids") or [] if isinstance(x, str)][:20]
        if not folder or not ids:
            raise ValueError("옮길 문서나 폴더가 없습니다")
        was = proposal.get("was") if isinstance(proposal.get("was"), dict) else {}
        batch, done, failed, changed = "user-" + uuid.uuid4().hex[:10], [], [], []
        for doc_id in ids:
            with lock:
                now = _where_now(conn, doc_id)
                if now is None or (doc_id in was and was[doc_id] != now):
                    changed.append(doc_id)  # filed, moved, replaced or already moved by this proposal meanwhile
                    continue
                try:
                    set_class(cfg, conn, doc_id, folder, source="user", batch=batch, reason="대화로 옮김")
                except (OSError, KeyError) as e:
                    failed.append(f"{doc_id[:8]}: {e}")
                    continue
                row = conn.execute("SELECT d.rel_path, m.topic, m.doc_type FROM documents d LEFT JOIN meta m ON "
                                   "m.doc_id=d.doc_id WHERE d.doc_id=?", (doc_id,)).fetchone()
                summary = " · ".join(x for x in [PurePosixPath(row["rel_path"]).stem, row["topic"], row["doc_type"]] if x)
                conn.execute("INSERT INTO examples(ts, summary, folder, doc_id) VALUES (?,?,?,?)",
                             (now_iso(), summary[:120], folder, doc_id))
                done.append(PurePosixPath(row["rel_path"]).name)
        if ingestor is not None and done:
            ingestor.rejudge_soon()
        msg = f"'{folder}'로 옮겼습니다: {', '.join(done)}." if done else "옮기지 못했습니다."
        if changed:
            msg += f" 제안한 뒤에 분류나 파일이 바뀐 문서 {len(changed)}개는 건너뛰었습니다(다시 말씀해 주세요)."
        if failed:
            msg += " 사용 중이라 못 옮긴 문서가 있습니다(파일을 닫고 다시 해 보세요)."
        return {"reply": msg + (" 분류 기록에서 되돌릴 수 있습니다." if done else ""), "batch": batch if done else None,
                "moved": len(done), "skipped": len(changed), "failed": len(failed)}
    if kind == "unfile":
        ids = [str(x) for x in proposal.get("doc_ids") or [] if isinstance(x, str)][:30]
        if not ids:
            raise ValueError("뺄 문서가 없습니다")
        was = proposal.get("was") if isinstance(proposal.get("was"), dict) else {}
        batch, done, failed, changed = "user-" + uuid.uuid4().hex[:10], [], [], []
        for doc_id in ids:
            with lock:
                now = _where_now(conn, doc_id)
                if now is None or not now[0] or (doc_id in was and was[doc_id] != now):
                    changed.append(doc_id)
                    continue
                old = now[0]
                sha = conn.execute("SELECT sha256 FROM documents WHERE doc_id=?", (doc_id,)).fetchone()[0]
                try:
                    set_class(cfg, conn, doc_id, None, source="user", batch=batch, reason="대화로 뺌")
                except (OSError, KeyError) as e:
                    failed.append(f"{doc_id[:8]}: {e}")
                    continue
                conn.execute("INSERT INTO refusals(ts, doc_id, sha256, folder) VALUES (?,?,?,?)",
                             (now_iso(), doc_id, sha, old))
                row = conn.execute("SELECT root, rel_path FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
                parts = PurePosixPath(row["rel_path"]).parts
                if row["root"] == cfg.inbox_target_root and parts[:1] == ("분류대기",) and not conn.execute(
                        "SELECT 1 FROM review WHERE doc_id=? AND kind='classify' AND resolved=0", (doc_id,)).fetchone():
                    from .db import add_review  # back in 분류대기: judged again (not into the folder it left)
                    add_review(conn, "classify", path=str(cfg.root(row["root"]).path / row["rel_path"]), doc_id=doc_id,
                               reason=f"'{old}' 폴더에서 뺌: 다시 판단",
                               payload={"suggestion": None, "project": None, "confidence": 0.0, "meta": {},
                                        "confirms": []})
                done.append(PurePosixPath(row["rel_path"]).name)
                log_event(conn, "unfiled_by_chat", detail={"doc_id": doc_id, "from": old})
        if ingestor is not None and done:
            ingestor.rejudge_soon()
        msg = (f"뺐습니다: {', '.join(done)}. 다시 분류하되 원래 있던 폴더에는 넣지 않습니다." if done else "빼지 못했습니다.")
        if changed:
            msg += f" 제안한 뒤에 분류나 파일이 바뀐 문서 {len(changed)}개는 건너뛰었습니다(다시 말씀해 주세요)."
        if failed:
            msg += " 사용 중이라 못 뺀 문서가 있습니다(파일을 닫고 다시 해 보세요)."
        return {"reply": msg + (" 분류 기록에서 되돌릴 수 있습니다." if done else ""), "batch": batch if done else None,
                "moved": len(done), "skipped": len(changed), "failed": len(failed)}
    raise ValueError("알 수 없는 요청")


def _where_now(conn: sqlite3.Connection, doc_id: str) -> list | None:
    """[class folder, original path, file revision] of a document; None when it is gone."""
    r = conn.execute("SELECT class_dir, rel_path, revision FROM documents WHERE doc_id=? AND status IN ('ok','warning')",
                     (doc_id,)).fetchone()
    return None if r is None else [r["class_dir"], r["rel_path"], r["revision"]]


def guidance_list(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, ts, text FROM guidance WHERE active=1 ORDER BY id")]


def guidance_off(conn: sqlite3.Connection, gid: int) -> bool:
    cur = conn.execute("UPDATE guidance SET active=0 WHERE id=? AND active=1", (gid,))
    if cur.rowcount:
        log_event(conn, "guidance_removed", detail={"id": gid})
    return bool(cur.rowcount)
