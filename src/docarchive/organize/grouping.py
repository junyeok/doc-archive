"""Folders from gathered subjects. A document the AI could not file (no existing 분류 folder shares its subject) keeps
its subject in `meta.topic` and waits: the note next to its original, an inbox file in 분류대기. Once enough waiting
documents share a subject (MIN_GROUP), a folder is made and they are filed together. The AI reads the list of subjects
with their counts, not every document, so this works for tens of thousands of documents; it merges words meaning the
same work ('행사 준비', '행사 계획') and names the folders. Without the AI, identical subjects are counted."""
from __future__ import annotations

import re
import sqlite3
import uuid
from collections import defaultdict

from ..config import Config
from ..db import log_event, under
from ..paths import READABLE_SQL
from ..llm.client import LLMClient, LLMError
from .classes import class_folders, clean_class, folder_contents, set_class
from .fs import same_folder

MIN_GROUP = 4  # the functions' default; the program passes organize.min_group (default 2)
NO_SUBJECT = {"기타", "-", "없음", "미상", "알수없음"}  # read, but nothing to gather by

# The subjects are numbered and the answer gives numbers: short to write (a small GPU writes ~10 tokens a second)
# and nothing to misspell. A model that writes the subject words instead is still understood (_match).
GROUP_SCHEMA = {
    "type": "object",
    "properties": {"folders": {"type": "array", "items": {
        "type": "object",
        "properties": {"folder": {"type": "string"}, "ids": {"type": "array", "items": {"type": "integer"}}},
        "required": ["folder", "ids"]}}},
    "required": ["folders"],
}
def group_system(min_group: int = MIN_GROUP) -> str:
    """The grouping instructions for a folder-size floor of `min_group` documents (organize.min_group)."""
    if min_group <= 1:
        size = ("- 문서가 하나뿐인 주제도 폴더가 될 수 있다. 그래도 이름이 달라도 목적이 같은 주제는 한 묶음으로"
                " 합친다. 예를 들어 같은 일을 준비하는 서류들, 같은 연구·과제의 계획·실적·논문·자료.\n"
                "- 목적이 다른 주제를 억지로 합치지 않는다.\n")
    else:
        size = (f"- 묶음 하나에 든 문서 수를 더해 {min_group}개 이상이어야 폴더가 생긴다. 그러니 이름이 달라도 목적이"
                " 같은 주제는 한 묶음으로 합친다. 예를 들어 같은 일을 준비하는 서류들, 같은 연구·과제의"
                " 계획·실적·논문·자료.\n"
                "- 목적이 다른 주제를 억지로 합치지 않는다. 합칠 곳이 없는 주제는 적지 않는다(그 문서들은 기다린다).\n")
    return ("아직 분류 폴더에 들어가지 않은 문서들의 주제 목록을 보고, 목적이 같은 주제끼리 묶어 폴더 이름을 붙인다."
            " 목록의 줄은 '번호. 주제 (문서 수) — 그 주제 문서 하나의 요약'이다.\n" + size +
            "- '개인', '기타', '자료', '업무'처럼 아무 문서나 넣을 수 있는 이름의 묶음은 만들지 않는다.\n"
            "- 기존 분류 폴더와 목적이 같은 주제는 문서 수와 상관없이 그 폴더 경로를 folder에 그대로 쓴다.\n"
            "- folder: 폴더 이름으로 쓸 짧은 한국어(2~8자). ids: 묶은 주제의 번호.\n"
            "- 사람이 준 지침이 있으면 따른다. JSON만 출력.")


GROUP_SYSTEM = group_system(MIN_GROUP)


# Names that fit anything: a folder by such a name is a heap of unrelated documents, not a subject
GENERIC = {"개인", "기타", "자료", "업무", "일반", "문서", "서류", "파일", "잡동사니", "참고", "참고자료", "미분류", "공통",
           "생활", "일상", "정보", "개인자료", "개인업무", "개인생활", "개인사항", "기타자료", "기타문서", "자료파일",
           "업무자료", "문서자료", "공공정보", "잡무", "각종서류", "기타서류"}
VERIFY_SCHEMA = {"type": "object", "properties": {"out": {"type": "array", "items": {"type": "integer"}}},
                 "required": ["out"]}
VERIFY_SYSTEM = (
    "폴더 하나에 함께 넣으려는 주제 목록이다. 각 주제가 이 폴더에 같이 있어도 자연스러운지 본다.\n"
    "- 같은 일이나 같은 목적을 위한 문서면 맞다. 폴더 이름과 낱말이 달라도 된다.\n"
    "- 그 일과 상관없는 주제의 번호만 out에 적는다. 모두 맞으면 빈 목록. JSON만 출력."
)


def _generic(folder: str) -> bool:
    """A name that fits anything, at any level ('개인/회의' too)."""
    from pathlib import PurePosixPath
    heap = {_key(g) for g in GENERIC}
    return any(_key(x) in heap for x in PurePosixPath(folder).parts)


def _verify(llm, folder: str, lines: list[str]) -> set[int]:
    """Numbers (1-based) of the subjects that do not belong in `folder`, by a second, narrower question: a model
    that groups well still makes a heap now and then. All of them when the AI does not answer (asked again later)."""
    user = f"폴더: {folder}\n주제:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(lines, 1))
    every = set(range(1, len(lines) + 1))
    try:
        out = llm.chat_json(VERIFY_SYSTEM, user, VERIFY_SCHEMA, max_tokens=120, timeout=300)
    except LLMError:
        return every
    got = out.get("out") if isinstance(out, dict) else None
    if not isinstance(got, list):
        return every  # no usable answer: nothing is filed on it
    return {i for i in got if isinstance(i, int) and not isinstance(i, bool)}


JOIN_CHECKS = 20  # documents judged one by one per gathering round for joining existing folders (an AI call each)


def _join(cfg: Config, conn: sqlite3.Connection, llm, doc_id: str, lock) -> str | None:
    """Where the filing judgement puts a waiting document now (folders exist that did not when it was read)."""
    from ..ingest.pipeline import result_from_db
    from .placer import place
    with lock:
        row = conn.execute("SELECT * FROM documents WHERE doc_id=? AND status IN ('ok','warning')", (doc_id,)).fetchone()
        if row is None or row["class_dir"]:
            return None
        result = result_from_db(conn, row)
    p = place(cfg, conn, llm, cfg.root(row["root"]).path / row["rel_path"], result)  # the AI reads without the lock
    return p.rel_dir if p.rel_dir and (p.meta or {}).get("source") != "fallback" else None


def _as_list(v) -> list:
    return v if isinstance(v, list) else []


def _key(t: str) -> str:
    return re.sub(r"\s+", "", t).casefold()


def _match(t: str, keys) -> str | None:
    """The subject a model meant: it may echo the whole list line ('지원서 (2): 요약...') instead of the word."""
    k = _key(t)
    if k in keys:
        return k
    head = _key(re.split(r"\s*[(:：]", str(t), maxsplit=1)[0])
    if head in keys:
        return head
    pref = [x for x in keys if k.startswith(x)]
    return max(pref, key=len) if pref else None


def _pick(t, top: list, by: dict) -> str | None:
    """A subject from the answer: its number in the list (1-based), or its words."""
    if isinstance(t, bool):
        return None
    if isinstance(t, int) or (isinstance(t, str) and t.strip().isdigit()):
        i = int(t)
        return top[i - 1][0] if 1 <= i <= len(top) else None
    return _match(str(t), by) if isinstance(t, str) else None


def waiting_subjects(conn: sqlite3.Connection, target: str | None = None) -> dict[str, list[str]]:
    """subject key -> doc_ids of documents read by the AI but not filed yet."""
    by: dict[str, list[str]] = defaultdict(list)
    for doc_id, topic in conn.execute(
            "SELECT d.doc_id, m.topic FROM documents d JOIN meta m ON m.doc_id=d.doc_id WHERE d.class_dir IS NULL "
            "AND m.topic IS NOT NULL AND m.topic<>'' AND d.status IN ('ok','warning') "
            "AND COALESCE(d.class_source, '')<>'undo' "  # put back by the user: stays until they file it
            # only documents whose text was read: a subject guessed from a file name is not a subject (the files of a
            # dropped folder still move with it, _with_units)
            f"AND {READABLE_SQL}"):
        if _key(topic) not in NO_SUBJECT:
            by[_key(topic)].append(doc_id)
    return by


def _with_units(cfg: Config, conn: sqlite3.Connection, plan: list[tuple[str, list[str]]]) -> dict:
    """folder -> [(doc_id, 분류 folder)]. A folder dropped into the inbox (waiting as 분류대기/<name>/...) moves as one:
    to where most of its files' subjects go, keeping its name and inner folders, the other files included."""
    from pathlib import PurePosixPath
    target = cfg.inbox_target_root
    where = {d: f for f, ids in plan for d in ids}
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    units: dict[str, list] = defaultdict(list)
    for doc_id, folder in where.items():
        row = conn.execute("SELECT root, rel_path FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        parts = PurePosixPath(row["rel_path"]).parts if row else ()
        if row and row["root"] == target and len(parts) >= 3 and parts[0] == "분류대기":
            units[parts[1]].append(folder)
        elif row:
            out[folder].append((doc_id, folder))
    for unit, votes in units.items():
        folder = max(set(votes), key=votes.count)
        for row in conn.execute("SELECT doc_id, rel_path FROM documents WHERE root=? AND rel_path LIKE ? ESCAPE '\\' "
                                "AND status IN ('ok','warning') AND class_dir IS NULL",
                                (target, under(f"분류대기/{unit}"))):
            if PurePosixPath(row["rel_path"]).parts[:2] != ("분류대기", unit):
                continue  # LIKE ignores ASCII case: 'a_1' is another folder
            inner = PurePosixPath(row["rel_path"]).parts[1:-1]  # the unit's name and its inner folders
            out[folder].append((row["doc_id"], "/".join((folder,) + inner)))
    return out


def group_subjects(cfg: Config, conn: sqlite3.Connection, llm: LLMClient | None, lock=None,
                   min_group: int = MIN_GROUP, offset: int = 0) -> dict:
    """Make folders for subjects with enough waiting documents and file them. {'folders', 'filed', 'ai_failed'}"""
    import contextlib
    lock = lock or contextlib.nullcontext()
    with lock:
        by = waiting_subjects(conn, cfg.inbox_target_root)
        label = {_key(t): t for (t,) in conn.execute(
            "SELECT DISTINCT m.topic FROM meta m JOIN documents d ON d.doc_id=m.doc_id "
            "WHERE d.class_dir IS NULL AND m.topic IS NOT NULL")}
        existing = class_folders(cfg, conn)
        samples = folder_contents(conn, existing)
        from .placer import guidance
        rules = guidance(conn)
    if not by or (sum(len(v) for v in by.values()) < min_group and not rules and not existing):
        return {"folders": 0, "filed": 0, "ai_failed": False}
    groups: list[tuple[str, list[str]]] = []  # (folder, subject keys)
    ai_failed = False
    gist: dict[str, str] = {}
    if llm is not None and llm.enabled:
        ranked = sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        # 60 subjects and 40 folders a round: the list has to fit the AI's context with room for the answer
        start = offset % len(ranked) if len(ranked) > 60 else 0  # many subjects: each round looks at the next 60
        top = (ranked[start:] + ranked[:start])[:60]
        with lock:
            gist = {k: (conn.execute("SELECT summary FROM meta WHERE doc_id=?", (v[0],)).fetchone() or [""])[0] or ""
                    for k, v in top}
        user = ("기존 분류 폴더:\n" + ("\n".join(f"- {f} (안의 문서: {', '.join(samples.get(f) or []) or '없음'})"
                                        for f in existing[:40]) or "- (아직 없음)") +
                "\n\n주제 목록:\n" + "\n".join(f"{i}. {label.get(k, k)} ({len(v)}개) — {gist[k][:30]}"
                                              for i, (k, v) in enumerate(top, 1)) +
                "\n\n사람이 준 지침:\n" + ("\n".join(f"- {g}" for g in rules) or "- (없음)"))
        try:
            # a long answer (every subject): on a small GPU at ~10 words/s it takes minutes; nobody waits on it
            out = llm.chat_json(group_system(min_group), user, GROUP_SCHEMA, max_tokens=900, timeout=300)
        except LLMError:
            out, ai_failed = None, True
        used: set[str] = set()
        found = (out or {}).get("folders") if isinstance(out, dict) else None
        for g in found if isinstance(found, list) else []:
            if not isinstance(g, dict) or not isinstance(g.get("folder"), str):
                continue
            folder = clean_class(cfg, g.get("folder"))
            if not folder or _generic(folder):
                continue
            keys: list[str] = []
            for t in [*_as_list(g.get("ids")), *_as_list(g.get("topics"))]:
                k = _pick(t, top, by)
                if k is not None and k not in used:
                    used.add(k)
                    keys.append(k)
            if keys:
                groups.append((folder, keys))
    else:  # no AI: the same subject word on enough documents
        for k in by:
            folder = clean_class(cfg, label.get(k, ""))
            if folder and not _generic(folder):
                groups.append((folder, [k]))

    def exists(f):
        return any(same_folder(f, e) for e in existing)

    def plan_of(gs):
        return [(f, [d for k in ks for d in by[k]]) for f, ks in gs if ks]
    plan = plan_of(groups)
    with lock:
        moves = _with_units(cfg, conn, plan)
    from .placer import named_in
    if llm is not None and llm.enabled and not ai_failed:  # check each folder about to get files
        checked, joined, budget = [], defaultdict(list), JOIN_CHECKS
        for f, ks in groups:
            if exists(f):
                # into a folder that exists: each document is judged on its own, as a newly read one would be (the
                # grouping answer alone let a lecture note into a broad '연구')
                for d in [d for k in ks for d in by[k]][:budget]:
                    budget -= 1
                    target = _join(cfg, conn, llm, d, lock)
                    if target:
                        joined[target].append(d)
                continue
            if (len(moves.get(f, [])) >= min_group or named_in(f, rules)) and len(ks) > 1:
                bad = _verify(llm, f, [f"{label.get(k, k)} ({len(by[k])}개) — {gist.get(k, '')[:40]}" for k in ks])
                ks = [k for i, k in enumerate(ks, 1) if i not in bad]
            checked.append((f, ks))
        plan = plan_of(checked) + list(joined.items())
        with lock:
            moves = _with_units(cfg, conn, plan)
    # a new folder is made for MIN_GROUP documents of its subjects (the other files of a dropped folder come along but
    # do not count: one document with three photos is not four of a subject); an existing folder takes any number
    meant: dict[str, set] = defaultdict(set)  # documents whose subjects were put under that folder
    for f, ids in plan:
        meant[f].update(ids)
    subject_docs = {f: sum(1 for d, _ in items if d in meant[f]) for f, items in moves.items()}
    moves = {f: items for f, items in moves.items()
             if subject_docs.get(f, 0) >= min_group or exists(f) or named_in(f, rules)}
    plan = [(f, ids) for f, ids in plan if f in moves]
    filed = 0
    for folder, items in moves.items():
        batch = "group-" + uuid.uuid4().hex[:10]
        for doc_id, target in items:
            with lock:
                cur = conn.execute("SELECT class_dir, sha256 FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
                if cur is None or cur["class_dir"]:
                    continue  # filed meanwhile (by hand, a rule, the AI)
                from .placer import refused_for
                if any(same_folder(folder, f) or same_folder(target, f) for f in refused_for(conn, doc_id, cur["sha256"])):
                    continue  # the user took it out of that folder
                try:
                    set_class(cfg, conn, doc_id, target, source="group", batch=batch,
                              reason=f"같은 주제 {len(items)}개를 모음")
                except (OSError, KeyError):
                    continue  # in use: the next round
                filed += 1
    if plan:
        with lock:
            log_event(conn, "grouped", detail={"folders": [f for f, _ in plan], "filed": filed})
            # dropped folders that moved as a whole are no longer waiting: their 분류 대기 entries close
            for r in conn.execute("SELECT id, path, payload FROM review WHERE kind='classify' AND resolved=0 "
                                  "AND payload LIKE '%\"folder\": true%'").fetchall():
                import os
                from ..paths import long_path
                t = cfg.root(cfg.inbox_target_root).path
                if r["path"] and os.path.isdir(long_path(t)) and not os.path.exists(long_path(r["path"])):
                    conn.execute("UPDATE review SET resolved=1 WHERE id=?", (r["id"],))
    return {"folders": len(plan), "filed": filed, "ai_failed": ai_failed}
