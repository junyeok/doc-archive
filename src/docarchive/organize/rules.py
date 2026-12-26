"""Organizing rules: the user writes a sentence, the LLM turns it into JSON, the user previews and approves.

Rule set JSON:
{"roots": ["문서함"],                     # optional: which roots the plan may touch (default: all)
 "rules": [{"name": "고객사별 제안서",
            "when": {"customer": "*", "doc_type": ["제안서", "견적서"], "path_contains": "영업", "ext": ["pptx"]},
            "target": "영업/{customer}/{year}"}]}
First matching rule wins. A placeholder that is empty for a document makes the rule not apply to it.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import PurePosixPath

from ..db import now_iso
from ..llm.client import LLMClient
from ..paths import safe_name
from .meta import DOC_TYPES

FIELDS = ("customer", "project", "doc_type", "year")
PLACEHOLDER = re.compile(r"\{(customer|project|doc_type|year|folder)\}")


class RuleError(ValueError):
    pass


def _str_list(v, what: str) -> list[str] | str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        if any(not x.strip() for x in v):
            raise RuleError(f"{what}: 빈 값이 들어 있습니다")
        return [x.strip() for x in v] or None
    raise RuleError(f"{what}: 문자열이나 문자열 목록이어야 합니다")


def validate(obj, root_names: list[str] | None = None) -> dict:
    """Normalize and check a rule set; RuleError with a Korean message on anything unsafe or malformed.
    A condition that is present but empty ("" or []) is an error (dropping it would widen the rule to every
    document); a rule without any condition must say "all": true."""
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except json.JSONDecodeError as e:
            raise RuleError(f"JSON 형식 오류: {e}") from e
    if not isinstance(obj, dict) or not isinstance(obj.get("rules"), list) or not obj["rules"]:
        raise RuleError("rules 목록이 비어 있습니다")
    roots = obj.get("roots")
    if roots is not None and not (isinstance(roots, list) and roots and all(isinstance(r, str) for r in roots)):
        raise RuleError("roots는 비어 있지 않은 문서함 이름 목록이어야 합니다")
    if roots and root_names is not None:
        unknown_roots = [r for r in roots if r not in root_names]
        if unknown_roots:
            raise RuleError(f"없는 문서함: {', '.join(unknown_roots)} (있는 것: {', '.join(root_names)})")
    out = {"roots": roots or None, "rules": []}
    for i, r in enumerate(obj["rules"], 1):
        if not isinstance(r, dict):
            raise RuleError(f"{i}번 규칙 형식 오류")
        when = r.get("when") or {}
        if not isinstance(when, dict):
            raise RuleError(f"{i}번 규칙: when은 객체여야 합니다")
        unknown = set(when) - set(FIELDS) - {"path_contains", "ext"}
        if unknown:
            raise RuleError(f"{i}번 규칙: 모르는 조건 {', '.join(sorted(unknown))}")
        for k, v in when.items():
            if v is not None and (v == "" or v == [] or (isinstance(v, str) and not v.strip())):
                raise RuleError(f"{i}번 규칙: '{k}' 조건이 비어 있습니다(쓰지 않을 조건은 빼 주세요)")
        w = {k: _str_list(when.get(k), f"{i}번 규칙 {k}") for k in (*FIELDS, "path_contains", "ext")}
        if isinstance(w["doc_type"], (str, list)):
            for t in ([w["doc_type"]] if isinstance(w["doc_type"], str) else w["doc_type"]):
                if t != "*" and t not in DOC_TYPES:
                    raise RuleError(f"{i}번 규칙: 문서 종류 '{t}'는 목록에 없습니다({', '.join(DOC_TYPES)})")
        if w["ext"]:
            w["ext"] = ["." + e.lower().lstrip(".") for e in ([w["ext"]] if isinstance(w["ext"], str) else w["ext"])]
        target = r.get("target")
        if not isinstance(target, str) or not target.strip():
            raise RuleError(f"{i}번 규칙: target(옮길 폴더)이 없습니다")
        t = target.strip().replace("\\", "/")
        if t.startswith("/") or re.match(r"^[A-Za-z]:", t) or ".." in PurePosixPath(t).parts:
            raise RuleError(f"{i}번 규칙: target은 문서함 안의 상대 경로여야 합니다")
        bad = set(re.findall(r"\{([^}]*)\}", t)) - {"customer", "project", "doc_type", "year", "folder"}
        if bad:
            raise RuleError(f"{i}번 규칙: 모르는 자리표시자 {', '.join(sorted(bad))}")
        cond = {k: v for k, v in w.items() if v}
        if not cond and r.get("all") is not True:
            raise RuleError(f"{i}번 규칙: 조건이 없습니다. 모든 문서에 적용하려면 \"all\": true 를 넣어 주세요")
        out["rules"].append({"name": str(r.get("name") or f"규칙 {i}")[:60], "when": cond,
                             "target": t.strip("/"), **({"all": True} if not cond else {})})
    names = [r["name"] for r in out["rules"]]
    if len(set(names)) != len(names):
        raise RuleError("규칙 이름이 겹칩니다(이름마다 하나씩)")
    return out


def _match_value(cond, value: str | None) -> bool:
    if cond is None:
        return True
    if cond == "*":
        return bool(value)
    vals = [cond] if isinstance(cond, str) else cond
    return bool(value) and any(c == "*" or c == value for c in vals)


def target_for(ruleset: dict, rel_path: str, ext: str, meta: dict) -> tuple[str, str] | None:
    """(target folder relative to the root, rule name) for the first rule that applies, else None."""
    for r in ruleset["rules"]:
        w = r["when"]
        if not all(_match_value(w.get(k), meta.get(k)) for k in FIELDS):
            continue
        if w.get("path_contains"):
            pcs = [w["path_contains"]] if isinstance(w["path_contains"], str) else w["path_contains"]
            if not any(p in rel_path for p in pcs):
                continue
        if w.get("ext") and ext not in w["ext"]:
            continue
        # a value is ONE folder name ('A/S 개선' -> 'A_S 개선'); only {folder} may span several levels
        values = {k: safe_name(str(v)) for k, v in meta.items() if k in FIELDS and v} | \
                 {"folder": str(PurePosixPath(rel_path).parent)}
        missing = [k for k in PLACEHOLDER.findall(r["target"]) if not values.get(k) or values.get(k) == "."]
        if missing:
            continue
        filled = PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), r["target"])
        parts = [p for p in PurePosixPath(filled).parts if p not in ("", ".", "..")]
        if parts:
            return "/".join(parts), r["name"]  # real names on disk are resolved by the caller (organize.fs)
    return None


def meta_fields(ruleset: dict, rule_name: str) -> set[str]:
    """Guessed metadata fields this rule depends on (conditions or placeholders): their confidence matters."""
    for r in ruleset["rules"]:
        if r["name"] == rule_name:
            return {k for k in FIELDS if k in r["when"]} | (set(PLACEHOLDER.findall(r["target"])) - {"folder"})
    return set()


def confirmed_fields(ruleset: dict, rule_name: str) -> set[str]:
    """Fields a user confirms by accepting this rule's folder: those written into the folder ({customer}) and those
    the rule names a specific value for. A '*' condition only says "has some customer", not which one."""
    for r in ruleset["rules"]:
        if r["name"] == rule_name:
            def wild(v) -> bool:  # '*' or a list holding '*' matches any value
                return "*" in (v if isinstance(v, list) else [v])
            named = {k for k in FIELDS if k in r["when"] and not wild(r["when"][k])}
            return named | (set(PLACEHOLDER.findall(r["target"])) - {"folder"})
    return set()


RULES_SCHEMA = {
    "type": "object",
    "properties": {
        "roots": {"type": ["array", "null"], "items": {"type": "string"}},
        "rules": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"},
            "all": {"type": "boolean"},
            "when": {"type": "object", "properties": {
                "customer": {"type": ["string", "null"]}, "project": {"type": ["string", "null"]},
                "doc_type": {"type": ["array", "null"], "items": {"type": "string", "enum": DOC_TYPES + ["*"]}},
                "path_contains": {"type": ["string", "null"]},
                "ext": {"type": ["array", "null"], "items": {"type": "string", "enum": ["docx", "pptx", "pdf", "txt",
                                                                                       "doc", "ppt"]}}}},
            "target": {"type": "string"}}, "required": ["name", "when", "target"]}},
    },
    "required": ["rules"],
}
RULES_SYSTEM = (
    "사용자가 문장으로 쓴 문서 정리 기준을 JSON 규칙으로 바꾼다.\n"
    "- 각 규칙: name(짧은 이름), when(조건), target(문서함 안 폴더 경로, '/'로 구분).\n"
    "- when 조건: customer(고객사), project(프로젝트), doc_type(문서 종류 목록), path_contains(현재 경로에 들어간 글자), "
    "ext(확장자 목록). 값이 있기만 하면 되는 조건은 \"*\". 쓰지 않는 조건은 null.\n"
    "- target 자리표시자: {customer} {project} {doc_type} {year} {folder}(현재 폴더). 고정 이름은 그대로 쓴다.\n"
    "- 조건 없이 모든 문서에 적용하는 규칙만 all=true. 특정 문서함만 대상이면 roots에 그 이름(목록 중에서), 아니면 null.\n"
    "- 구체적인 규칙을 앞에, 넓은 규칙을 뒤에 둔다. 문장에 없는 기준을 만들지 않는다. JSON만 출력."
)


def draft(llm: LLMClient, text: str, known: dict, root_names: list[str] | None = None) -> dict:
    user = (f"문서함 목록: {', '.join(root_names or []) or '-'}\n"
            f"쓰는 고객사 이름: {', '.join(known.get('customers', [])[:30]) or '-'}\n"
            f"쓰는 프로젝트 이름: {', '.join(known.get('projects', [])[:30]) or '-'}\n\n정리 기준:\n{text.strip()[:2000]}")
    base = float(getattr(getattr(llm, "cfg", None), "timeout", 30.0) or 30.0)
    out = llm.chat_json(RULES_SYSTEM, user, RULES_SCHEMA, max_tokens=800, timeout=max(base, 90.0))
    for r in out.get("rules", []) if isinstance(out.get("rules"), list) else []:
        if isinstance(r, dict) and isinstance(r.get("when"), dict):
            r["when"] = {k: v for k, v in r["when"].items() if v is not None}  # null = unused; "" / [] stay errors
    seen: dict[str, int] = {}
    for r in out.get("rules", []) if isinstance(out.get("rules"), list) else []:
        if isinstance(r, dict) and isinstance(r.get("name"), str):
            n = seen.get(r["name"], 0) + 1
            seen[r["name"]] = n
            if n > 1:
                r["name"] = f"{r['name']} ({n})"  # the model repeated a name: keep both rules
    return validate(out, root_names)


# ------------------------------------------------------------------ versions

def save(conn: sqlite3.Connection, text: str, ruleset: dict, root_names: list[str] | None = None) -> int:
    ruleset = validate(ruleset, root_names)
    cur = conn.execute("INSERT INTO rules(text, json, approved, created_at) VALUES (?,?,0,?)",
                       (text, json.dumps(ruleset, ensure_ascii=False), now_iso()))
    return cur.lastrowid


def approve(conn: sqlite3.Connection, version: int) -> None:
    """Only one version is in force: approving one withdraws the others (no older rules coming back later)."""
    if conn.execute("SELECT 1 FROM rules WHERE version=?", (version,)).fetchone() is None:
        raise KeyError(version)
    conn.execute("UPDATE rules SET approved=0 WHERE version<>?", (version,))
    conn.execute("UPDATE rules SET approved=1, approved_at=? WHERE version=?", (now_iso(), version))


def unapprove(conn: sqlite3.Connection, version: int) -> None:
    """Stop using a version (new inbox files and plan execution); history stays."""
    if conn.execute("UPDATE rules SET approved=0 WHERE version=?", (version,)).rowcount == 0:
        raise KeyError(version)


def get(conn: sqlite3.Connection, version: int) -> dict | None:
    r = conn.execute("SELECT * FROM rules WHERE version=?", (version,)).fetchone()
    return None if r is None else {"version": r["version"], "text": r["text"], "rules": json.loads(r["json"]),
                                   "approved": bool(r["approved"]), "created_at": r["created_at"],
                                   "approved_at": r["approved_at"]}


def active(conn: sqlite3.Connection) -> dict | None:
    r = conn.execute("SELECT version FROM rules WHERE approved=1 ORDER BY version DESC LIMIT 1").fetchone()
    return get(conn, r["version"]) if r else None


def history(conn: sqlite3.Connection, limit: int = 30) -> list[dict]:
    return [get(conn, r["version"]) for r in
            conn.execute("SELECT version FROM rules ORDER BY version DESC LIMIT ?", (limit,))]
