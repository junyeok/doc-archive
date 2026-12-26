"""Keyword search: glossary expansion -> morph / bigram / code FTS queries -> RRF fusion -> per-document results.

Filters are applied inside the FTS queries (so a huge document cannot crowd others out of the candidate list) and
every list keeps at most PER_DOC sections per document. AND is decided per document: a document matches when every
word appears somewhere in it (not necessarily in the same section)."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from rapidfuzz import fuzz, process

from ..config import Config
from . import textproc as tp
from .index import ensure_index_version, ensure_schema, glossary_backup, load_glossary_words, restore_glossary

RRF_K = 60
W_MORPH, W_BIGRAM, W_CODE, W_PHRASE = 1.0, 0.8, 2.0, 3.0
W_ALLWORDS = 1.0          # OR fallback: bonus for documents that contain every word
BM25_WEIGHTS = "1.0, 0.6, 2.0, 3.0, 1.5"  # morph, bigram, codes, head_morph, head_bigram
PER_DOC = 3               # sections kept per document in each ranked list
CAND_DOCS = 300           # documents kept per ranked list
SEC_SCAN = 6000           # sections read per ranked FTS query (after filters)



@dataclass
class Query:
    raw: str
    terms: list[str] = field(default_factory=list)      # plain words
    phrases: list[str] = field(default_factory=list)    # "quoted"
    excluded: list[str] = field(default_factory=list)   # -word
    excluded_phrases: list[str] = field(default_factory=list)  # -"phrase" (exact characters)
    expansions: dict[str, list[str]] = field(default_factory=dict)  # term -> synonyms
    n_typed: int | None = None  # terms typed by the user; the rest come from clue chips (never glued together)


def parse_query(q: str) -> Query:
    q = tp.nfc(q).strip()
    out = Query(raw=q)
    for m in re.finditer(r'(-?)"([^"]*)"|(\S+)', q):
        if m.group(2) is not None:
            ph = m.group(2).strip()
            if not tp.compact(ph):  # nothing searchable inside the quotes ("·"): ignore
                continue
            (out.excluded_phrases if m.group(1) else out.phrases).append(ph)
            continue
        w = m.group(3)
        if w.startswith("-"):
            ex = w[1:].strip(",.;:!?·")
            if tp.compact(ex):
                out.excluded.append(ex)
        elif tp.compact(w):
            out.terms.append(w)
    return out


def _quote(tok: str) -> str:
    return '"' + tok.replace('"', '""') + '"'


def _merge_short_words(words: list[str], n_typed: int | None = None) -> list[str]:
    """'출장 비' -> ['출장비']: a 1-char typed word has no bigram, glue it to its neighbour (typed words only)."""
    n_typed = len(words) if n_typed is None else n_typed
    out: list[str] = [tp.compact(w) for w in words[n_typed:] if tp.compact(w)]
    tail, out = out, []
    for w in words[:n_typed]:
        c = tp.compact(w)
        if not c:
            continue
        if len(c) == 1 and out:
            out[-1] += c
        elif out and len(tp.compact(out[-1])) == 1:
            out[-1] += c
        else:
            out.append(c)
    return out + tail


def norm_path(s: str | None) -> str:
    """Folder/path comparison form: NFC, casefolded, '/' separators, no leading/trailing slash."""
    return tp.nfc(s or "").replace("\\", "/").strip().strip("/").casefold()


def is_strong_code(c: str) -> bool:
    """Codes that deserve the exact-match bonus: letter+digit ids, legal articles, full dates. Not bare numbers."""
    return bool((re.search(r"[a-z]", c) and re.search(r"\d", c)) or c.startswith("제")
                or re.fullmatch(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}", c))


class SearchEngine:
    def __init__(self, cfg: Config, conn: sqlite3.Connection):
        self.cfg = cfg
        self.conn = conn
        ensure_schema(conn)
        conn.create_function("da_norm", 1, lambda s: norm_path(s) if s is not None else None, deterministic=True)
        restore_glossary(cfg, conn)
        ensure_index_version(conn)
        load_glossary_words(conn)

    # ------------------------------------------------------------------ glossary
    def _glossary(self) -> tuple[dict[str, int], dict[int, list[str]]]:
        cmap: dict[str, int] = {}
        groups: dict[int, list[str]] = {}
        for r in self.conn.execute("SELECT group_id, term FROM glossary ORDER BY group_id, id"):
            groups.setdefault(r[0], []).append(r[1])
            c = tp.compact(r[1])
            if c:
                cmap.setdefault(c, r[0])
        return cmap, groups

    def synonyms(self, term: str) -> list[str]:
        cmap, groups = self._glossary()
        c = tp.compact(term)
        g = cmap.get(c)
        return [] if g is None else [t for t in groups[g] if tp.compact(t) != c]

    def _apply_glossary(self, q: Query, extra: dict[str, list[str]], n_typed: int | None = None) -> None:
        """Join consecutive typed words that form a glossary term ('Purchase Order') and attach synonyms.
        Words beyond n_typed (clue chips) are never joined: each chip stays its own term."""
        cmap, groups = self._glossary()
        terms, i, out = q.terms, 0, []
        n_typed = len(terms) if n_typed is None else n_typed
        while i < len(terms):
            if i >= n_typed:
                out.append(terms[i])
                i += 1
                continue
            hit = None
            for n in range(min(4, n_typed - i), 1, -1):
                if tp.compact("".join(terms[i:i + n])) in cmap:
                    hit = n
                    break
            if hit:
                out.append(" ".join(terms[i:i + hit]))
                i += hit
            else:
                out.append(terms[i])
                i += 1
        q.terms = out
        for t in q.terms:
            g = cmap.get(tp.compact(t))
            syn = [s for s in groups[g] if tp.compact(s) != tp.compact(t)] if g is not None else []
            syn += [a for a in extra.get(t, []) if tp.compact(a) != tp.compact(t)]
            if syn:
                q.expansions[t] = list(dict.fromkeys(syn))

    def glossary_groups(self) -> list[list[str]]:
        return list(self._glossary()[1].values())

    def set_glossary(self, groups: list[list[str]]) -> None:
        from ..db import transaction
        with transaction(self.conn):  # all or nothing: a failure keeps the old glossary
            self.conn.execute("DELETE FROM glossary")
            for gid, terms in enumerate(groups, 1):
                for t in dict.fromkeys(tp.nfc(x).strip() for x in terms if x and x.strip()):
                    self.conn.execute("INSERT OR IGNORE INTO glossary(group_id, term) VALUES (?,?)", (gid, t))
        glossary_backup(self.cfg, self.glossary_groups())  # the user typed this: keep a copy outside the DB
        load_glossary_words(self.conn)

    # ------------------------------------------------------------------ SQL pieces
    def _filter_sql(self, f: dict) -> tuple[str, list]:
        clauses, args = [], []
        if f.get("exts"):
            exts = sorted({e.lower() if e.startswith(".") else "." + e.lower() for e in f["exts"]})
            clauses.append(f"documents.ext IN ({','.join('?' * len(exts))})")
            args += exts
        if f.get("root"):
            clauses.append("documents.root = ?")
            args.append(f["root"])
        if f.get("folder"):
            pre = norm_path(f["folder"]) + "/"
            clauses.append("substr(da_norm(documents.rel_path), 1, ?) = ?")
            args += [len(pre), pre]
        for a in _as_list(f.get("author")):
            clauses.append("instr(da_norm(coalesce(documents.author, '')), ?) > 0")
            args.append(norm_path(a))
        date = "substr(coalesce(documents.modified, documents.created, ''), 1, 10)"
        if f.get("date_from"):
            clauses.append(f"{date} <> '' AND {date} >= ?")
            args.append(f["date_from"])
        if f.get("date_to"):
            clauses.append(f"{date} <> '' AND {date} <= ?")
            args.append(f["date_to"])
        if not f.get("include_missing", True):
            clauses.append("documents.status <> 'missing'")
        return "".join(f" AND ({c})" for c in clauses), args

    def _rows(self, match: str, fsql: tuple[str, list], *, ranked: bool, limit: int):
        if not match:
            return []
        where, args = fsql
        order = f" ORDER BY bm25(fts, {BM25_WEIGHTS})" if ranked else ""
        try:
            return self.conn.execute(
                "SELECT fts.rowid, fts_map.doc_id FROM fts JOIN fts_map ON fts_map.rowid = fts.rowid "
                f"JOIN documents ON documents.doc_id = fts_map.doc_id WHERE fts MATCH ?{where}{order} LIMIT ?",
                [match, *args, limit]).fetchall()
        except sqlite3.OperationalError:
            return []

    def _ranked(self, match: str, fsql) -> list[tuple[int, str]]:
        """Best sections, at most PER_DOC per document (chosen in SQL, so a few huge documents cannot use up the
        cap) and CAND_DOCS documents."""
        if not match:
            return []
        where, args = fsql
        try:
            # bm25() may not sit inside a window function: score in the innermost query, rank one level up
            rows = self.conn.execute(
                "SELECT rid, doc FROM (SELECT rid, doc, sc, row_number() OVER (PARTITION BY doc ORDER BY sc) AS rn "
                f"FROM (SELECT fts.rowid AS rid, fts_map.doc_id AS doc, bm25(fts, {BM25_WEIGHTS}) AS sc "
                "FROM fts JOIN fts_map ON fts_map.rowid = fts.rowid "
                f"JOIN documents ON documents.doc_id = fts_map.doc_id WHERE fts MATCH ?{where})) "
                "WHERE rn <= ? ORDER BY sc LIMIT ?", [match, *args, PER_DOC, CAND_DOCS * PER_DOC]).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(r[0], r[1]) for r in rows]

    def _restricted(self, fsql, docs: set[str] | None, table: str = "da_allow"):
        """Filter SQL plus 'document must be one of these' via a temp table (any size, applied before LIMIT)."""
        if docs is None:
            return fsql
        self.conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table}(doc_id TEXT PRIMARY KEY)")
        self.conn.execute(f"DELETE FROM temp.{table}")
        self.conn.executemany(f"INSERT OR IGNORE INTO temp.{table}(doc_id) VALUES (?)", [(d,) for d in docs])
        where, args = fsql
        return where + f" AND fts_map.doc_id IN (SELECT doc_id FROM temp.{table})", args

    def _docs(self, match: str, fsql) -> set[str]:
        """Every document with a match (distinct ids, no section cap: a common word must not hide documents)."""
        if not match:
            return set()
        where, args = fsql
        try:
            return {r[0] for r in self.conn.execute(
                "SELECT DISTINCT fts_map.doc_id FROM fts JOIN fts_map ON fts_map.rowid = fts.rowid "
                f"JOIN documents ON documents.doc_id = fts_map.doc_id WHERE fts MATCH ?{where}", [match, *args])}
        except sqlite3.OperationalError:
            return set()

    # ------------------------------------------------------------------ match expressions
    def _variants(self, term: str, q: Query) -> list[str]:
        return [term] + q.expansions.get(term, [])

    @staticmethod
    def _morph_expr(text: str) -> str:
        toks = tp.morph_tokens(text)
        return "(" + " AND ".join(_quote(x) for x in toks) + ")" if toks else ""

    @staticmethod
    def _bigram_expr(text: str) -> str:
        bg = tp.bigrams(text)
        if not bg:
            return ""
        return _quote(bg[0]) if len(bg) == 1 else _quote(" ".join(bg))  # consecutive bigrams = substring

    def _and_units(self, q: Query) -> list[list[list[str]]]:
        """Units that must all appear in a document for AND. Each unit is a list of alternatives, each alternative a
        list of match expressions that must all hit the document. Words with nothing searchable ('및', '새') are left
        out first; a one-letter word is glued to its neighbour ('출장 비' -> '출장비'), and the glued unit also
        accepts its words separately, each with its synonyms ('PO 건' -> 'po건' or ('PO'|'발주서') + '건')."""
        n = q.n_typed if q.n_typed is not None else len(q.terms)
        typed = [t for t in q.terms[:n] if self._term_match(t, q)]
        chips = q.terms[n:]
        units: list[list[list[str]]] = []
        groups: list[list[str]] = []
        for t in typed:  # same grouping as _merge_short_words
            c = tp.compact(t)
            if groups and (len(c) == 1 or len(tp.compact("".join(groups[-1]))) == 1):
                groups[-1].append(t)
            else:
                groups.append([t])
        for g in groups:
            if len(g) == 1:
                units.append([[self._term_match(g[0], q)]])
            else:
                glued = self._term_match("".join(tp.compact(x) for x in g), q)
                parts = [self._term_match(x, q) for x in g]
                units.append([alt for alt in ([glued] if glued else [], parts) if alt])
        for t in chips:
            expr = self._term_match(t, q)
            if expr:
                units.append([[expr]])
        return units

    def _unit_docs(self, unit: list[list[str]], fsql) -> set[str]:
        out: set[str] = set()
        for alt in unit:
            docs = None
            for expr in alt:
                d = self._docs(expr, fsql)
                docs = d if docs is None else docs & d
                if not docs:
                    break
            out |= docs or set()
        return out

    def _term_match(self, term: str, q: Query) -> str:
        """One word anywhere: morphemes or (spacing-insensitive) characters, any synonym."""
        vs = self._variants(term, q)
        m = [x for x in map(self._morph_expr, vs) if x]
        b = [self._bigram_expr(v) for v in vs if len(tp.compact(v)) >= 2]
        parts = []
        if m:
            parts.append("{morph head_morph} : (" + " OR ".join(m) + ")")
        if b:
            parts.append("{bigram head_bigram} : (" + " OR ".join(b) + ")")
        return " OR ".join(f"({p})" for p in parts)

    def _morph_match(self, q: Query, op: str) -> str:
        groups = []
        for t in q.terms:
            alts = [x for x in map(self._morph_expr, self._variants(t, q)) if x]
            if alts:
                groups.append("(" + " OR ".join(alts) + ")")
        return "{morph head_morph} : (" + f" {op} ".join(groups) + ")" if groups else ""

    def _bigram_match(self, q: Query, op: str) -> str:
        groups = []
        for w in _merge_short_words(q.terms, q.n_typed):
            vs = [w] + [s for t in q.terms if tp.compact(t) == w for s in q.expansions.get(t, [])]
            alts = [x for x in map(self._bigram_expr, vs) if x]
            if alts:
                groups.append("(" + " OR ".join(alts) + ")")
        return "{bigram head_bigram} : (" + f" {op} ".join(groups) + ")" if groups else ""

    @staticmethod
    def _code_match(codes: list[str]) -> str:
        return "{codes} : (" + " OR ".join(_quote(c) for c in dict.fromkeys(codes)) + ")" if codes else ""

    def _phrase_one(self, ph: str) -> str:
        if len(tp.compact(ph)) >= 2:
            return "{bigram head_bigram} : " + self._bigram_expr(ph)
        m = self._morph_expr(ph)  # one character: only a whole morpheme can match ("표")
        return "{morph head_morph} : " + m if m else ""

    def _verified(self, word: str, docs: set[str]) -> set[str]:
        """The character index ignores spaces ('이미 승인' contains '미승인' there). Keep only documents whose real text,
        file name or title has the word as written: spaces kept, latin words as whole words ('ERP' not 'Enterprise')."""
        if not docs:
            return set()
        w = tp.nfc(word).strip().lower()
        pat = re.compile(r"\s+".join(re.escape(x) for x in w.split()))
        if re.fullmatch(r"[a-z0-9\s]+", w):
            pat = re.compile(r"(?<![a-z0-9])" + pat.pattern + r"(?![a-z0-9])")
        first = w.split()[0]
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS da_ex(doc_id TEXT PRIMARY KEY)")
        self.conn.execute("DELETE FROM temp.da_ex")
        self.conn.executemany("INSERT OR IGNORE INTO temp.da_ex(doc_id) VALUES (?)", [(d,) for d in docs])
        rows = self.conn.execute(
            "SELECT d.doc_id, d.rel_path, d.title, s.heading, s.text FROM documents d JOIN sections s ON s.doc_id=d.doc_id "
            "WHERE d.doc_id IN (SELECT doc_id FROM temp.da_ex) AND (instr(lower(s.text), ?) > 0 OR "
            "instr(lower(d.rel_path), ?) > 0 OR instr(lower(coalesce(d.title, '')), ?) > 0 OR "
            "instr(lower(coalesce(s.heading, '')), ?) > 0)", (first, first, first, first)).fetchall()
        out = set()
        for r in rows:
            if r["doc_id"] in out:
                continue
            hay = " ".join(tp.nfc(x or "").lower() for x in (r["rel_path"], r["title"], r["heading"], r["text"]))
            if pat.search(hay):
                out.add(r["doc_id"])
        return out

    def _excluded_docs(self, q: Query, fsql) -> set[str]:
        out: set[str] = set()
        for w in q.excluded_phrases:  # -"구매 지침": these exact characters
            expr = self._phrase_one(w)
            if expr:
                out |= self._verified(w, self._docs(expr, ("", [])))
        for w in q.excluded:
            codes = [c for c in tp.codes(w, tails=False) if is_strong_code(c)]
            toks = tp.morph_tokens(w)
            parts = []
            if codes:  # '-A-017B' is that code, not 'A-017 B동'
                parts.append(self._code_match(codes))
            elif len(tp.compact(w)) >= 3:  # '-미승인', '-최종본', '-3분기': these characters, prefix/suffix included
                out |= self._verified(w, self._docs(self._phrase_one(w), ("", [])))
                continue
            elif toks:  # short words as whole morphemes: '-초안' must not hit '기초 안전', '-PO' not 'export'
                parts.append("{morph head_morph} : " + _quote(" ".join(toks)))
            else:
                parts.append(self._phrase_one(w))
            expr = " OR ".join(f"({x})" for x in parts if x)
            if expr:
                out |= self._docs(expr, ("", []))  # exclusion ignores filters: it only removes
        return out

    # ------------------------------------------------------------------ main entry
    def search(self, raw: str, *, limit: int = 20, filters: dict | None = None, boosts: dict | None = None,
               extra_terms: list[str] | None = None, extra_expansions: dict[str, list[str]] | None = None,
               partial: bool = False, must_terms: list[str] | None = None) -> dict:
        """extra_terms / extra_expansions: whole terms and per-term alternatives from clue search.
        partial: also list documents with only some of the words (clue search: words are guesses).
        must_terms: words (with their alternatives) every result must contain somewhere (pinned keyword chips)."""
        q = parse_query(raw)
        n_typed = len(q.terms)
        if extra_terms:
            q.terms += [t for t in (tp.nfc(x).strip() for x in extra_terms) if tp.compact(t) and t not in q.terms]
        extra = {tp.nfc(k): [tp.nfc(a) for a in v if a and a.strip()] for k, v in (extra_expansions or {}).items()}
        self._apply_glossary(q, extra, n_typed)
        q.n_typed = min(n_typed, len(q.terms))
        if not q.terms and not q.phrases:
            return {"query": raw, "results": [], "total": 0, "suggestions": [], "expanded": {}}
        f = normalize_filters(filters or {}, self.cfg.roots)
        fsql = self._filter_sql(f)

        excluded = self._excluded_docs(q, fsql) if (q.excluded or q.excluded_phrases) else set()
        required: set[str] | None = None
        for t in must_terms or []:
            t = tp.nfc(t).strip()
            if t not in q.terms:
                q.terms.append(t)
                if t in extra:
                    q.expansions[t] = [a for a in extra[t] if tp.compact(a) != tp.compact(t)]
            d = self._docs(self._term_match(t, q), fsql)
            required = d if required is None else required & d
        units = self._and_units(q)
        unit_docs = [self._unit_docs(u, fsql) for u in units]
        q.phrases = [ph for ph in q.phrases if self._phrase_one(ph)]  # '"수"' (a stop word) constrains nothing
        for ph in q.phrases:
            d = self._docs(self._phrase_one(ph), fsql)
            required = d if required is None else required & d
        all_words = set.intersection(*unit_docs) if unit_docs else set(required or ())
        if required is not None:
            all_words &= required
        all_words -= excluded

        multi = len(q.terms) > 1
        # partial (clue search): words are guesses -> optional whenever something else can carry the result
        or_mode = (partial and (multi or bool(q.phrases))) or (multi and len(all_words) < min(limit, 5))
        restrict = (required - excluded if required is not None else None) if or_mode else all_words
        if restrict is not None and not restrict:
            return {"query": raw, "expanded": q.expansions, "results": [], "total": 0,
                    "suggestions": self.suggest(q)}
        rsql = self._restricted(fsql, restrict)  # limits applied after the restriction, never before
        lists: list[tuple[float, list[tuple[int, str]]]] = [
            (W_MORPH, self._ranked(self._morph_match(q, "AND"), rsql)),
            (W_BIGRAM, self._ranked(self._bigram_match(q, "AND"), rsql)),
        ]
        if multi:  # sections with only some of the words (words spread over sections, or OR fallback)
            lists += [(W_MORPH * 0.5, self._ranked(self._morph_match(q, "OR"), rsql)),
                      (W_BIGRAM * 0.5, self._ranked(self._bigram_match(q, "OR"), rsql))]
        if or_mode and all_words and len(all_words) < CAND_DOCS * 10:
            asql = self._restricted(rsql, all_words, "da_all")
            lists += [(W_MORPH * 0.5, self._ranked(self._morph_match(q, "OR"), asql)),
                      (W_BIGRAM * 0.5, self._ranked(self._bigram_match(q, "OR"), asql))]
        codes = [c for t in q.terms + q.phrases for c in tp.codes(t, tails=False)]
        lists.append((W_CODE, self._ranked(self._code_match(codes), rsql)))
        if q.phrases:
            pm = " AND ".join(f"({x})" for x in map(self._phrase_one, q.phrases) if x)
            lists.append((W_PHRASE, self._ranked(pm, rsql)))

        allowed = None if or_mode else all_words  # AND: only documents containing every word (and phrase)
        scores: dict[int, float] = {}
        sec_doc: dict[int, str] = {}
        for w, rows in lists:
            for rank, (rid, doc) in enumerate(rows):
                if doc in excluded or (required is not None and doc not in required):
                    continue
                if allowed is not None and doc not in allowed:
                    continue
                scores[rid] = scores.get(rid, 0.0) + w / (RRF_K + rank)
                sec_doc[rid] = doc
        if or_mode:  # documents that have every word, even across sections, go first
            for rid, doc in sec_doc.items():
                if doc in all_words:
                    scores[rid] += W_ALLWORDS / RRF_K

        # exact bonus only for real codes (A-017, 제12조, 2025-10-14) in documents where the other words match too
        strong = [c for c in codes if is_strong_code(c)]
        exact: set[int] = set()
        if strong:
            others = list(unit_docs)  # every word unit must be in the document, and every code (below)
            for c in dict.fromkeys(strong):  # 'A-017 B-220': both codes, not just one
                others.append(self._docs(self._code_match([c]), fsql))
            ok_docs = set.intersection(*others) if others else None
            for rid, doc in self._ranked(self._code_match(strong), rsql):
                if rid in scores and (ok_docs is None or doc in ok_docs):
                    exact.add(rid)

        results = self._group_by_doc(scores, exact, q, f, boosts or {})
        return {
            "query": raw,
            "expanded": q.expansions,
            "results": results[:limit],
            "total": len(results),
            "suggestions": self.suggest(q) if len(results) < 3 else [],
        }

    def browse(self, *, limit: int = 20, filters: dict | None = None, boosts: dict | None = None,
               soft_only: bool = False) -> dict:
        """No words, only conditions ('작년 가을 PPT'): documents passing the filters, best-matching soft
        conditions first, newest first. soft_only: keep only documents matching at least one soft condition."""
        f = normalize_filters(filters or {}, self.cfg.roots)
        where, args = self._filter_sql(f)
        b = boosts or {}
        score, sargs = [], []  # same weights as _boost, computed in SQL so the cap keeps the best fits
        if b.get("exts"):
            exts = sorted({e.lower() if e.startswith(".") else "." + e.lower() for e in b["exts"]})
            score.append(f"(documents.ext IN ({','.join('?' * len(exts))})) * 0.01")
            sargs += exts
        date = "substr(coalesce(documents.modified, documents.created, ''), 1, 10)"
        if b.get("date_from") and b.get("date_to"):
            score.append(f"({date} <> '' AND {date} BETWEEN ? AND ?) * 0.015")
            sargs += [b["date_from"], b["date_to"]]
        if b.get("author"):
            score.append("(instr(da_norm(coalesce(documents.author, '')), ?) > 0) * 0.015")
            sargs.append(norm_path(b["author"]))
        sexpr = " + ".join(score) or "0"
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM (SELECT ({sexpr}) AS soft FROM documents WHERE documents.status <> 'failed'{where} "
            "AND EXISTS (SELECT 1 FROM sections s WHERE s.doc_id = documents.doc_id))"
            f"{' WHERE soft > 0' if soft_only else ''}", [*sargs, *args]).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT * FROM (SELECT documents.*, ({sexpr}) AS soft, "
            "(SELECT sec_id FROM sections s WHERE s.doc_id = documents.doc_id ORDER BY ord LIMIT 1) AS first_sec "
            f"FROM documents WHERE documents.status <> 'failed'{where}) "
            f"WHERE first_sec IS NOT NULL{' AND soft > 0' if soft_only else ''} "
            f"ORDER BY soft DESC, coalesce(modified, created, '') DESC LIMIT ?",
            [*sargs, *args, max(limit, 50)]).fetchall()
        rows = [r for r in rows if _passes(r, f)]
        n = len(rows) or 1
        scores = {r["first_sec"]: _boost(r, b) + 1e-6 * (n - i) / n for i, r in enumerate(rows)}  # keep the order
        results = self._group_by_doc(scores, set(), Query(raw=""), f, {})
        return {"query": "", "expanded": {}, "results": results[:limit], "total": total, "suggestions": []}

    # ------------------------------------------------------------------ results
    def _group_by_doc(self, scores: dict[int, float], exact_codes: set[int], q: Query, filters: dict,
                      boosts: dict) -> list[dict]:
        if not scores:
            return []
        ids = list(scores)
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += self.conn.execute(
                f"SELECT s.sec_id, s.doc_id, s.heading, s.anchor, s.loc, s.text, d.* FROM sections s "
                f"JOIN documents d ON d.doc_id=s.doc_id WHERE s.sec_id IN ({','.join('?' * len(chunk))})",
                chunk).fetchall()
        docs: dict[str, dict] = {}
        for r in rows:
            if not _passes(r, filters):
                continue
            sc = scores[r["sec_id"]] + (1.0 if r["sec_id"] in exact_codes else 0.0) + _boost(r, boosts)
            d = docs.get(r["doc_id"])
            hit = {"sec_id": r["sec_id"], "heading": r["heading"], "anchor": r["anchor"],
                   "loc": json.loads(r["loc"] or "{}"), "score": sc}
            if d is None:
                docs[r["doc_id"]] = d = {
                    "doc_id": r["doc_id"], "root": r["root"], "rel_path": r["rel_path"],
                    "name": PurePosixPath(r["rel_path"]).name, "ext": r["ext"], "title": r["title"],
                    "author": r["author"], "created": r["created"], "modified": r["modified"],
                    "status": r["status"], "note_path": r["note_path"], "class_dir": r["class_dir"],
                    "score": 0.0, "hits": [],
                    "match": "exact" if r["sec_id"] in exact_codes else "keyword", "_text": {}}
            d["hits"].append(hit)
            d["_text"][r["sec_id"]] = r["text"]
            if r["sec_id"] in exact_codes:
                d["match"] = "exact"
        out = []
        for d in docs.values():
            d["hits"].sort(key=lambda h: -h["score"])
            # document score: best section + small bonus for more matching sections
            d["score"] = d["hits"][0]["score"] + 0.1 * sum(h["score"] for h in d["hits"][1:4])
            best = d["hits"][0]
            d["snippet"] = make_snippet(d["_text"][best["sec_id"]], q)
            d["anchor"], d["loc"], d["heading"] = best["anchor"], best["loc"], best["heading"]
            d["hits"] = [{k: v for k, v in h.items() if k != "score"} for h in d["hits"][:3]]
            del d["_text"]
            out.append(d)
        out.sort(key=lambda d: -d["score"])
        for d in out:
            d["score"] = round(d["score"], 5)
        return out

    # ------------------------------------------------------------------ typo suggestions (never auto-applied)
    def suggest(self, q: Query) -> list[str]:
        """Whole corrected queries: only the unknown word is replaced ('본부장 결제' -> '본부장 결재')."""
        vocab = self._vocab()
        if not vocab["set"]:
            return []
        out = []
        for t in q.terms:
            low = tp.nfc(t).lower()
            if re.search(r"\d", low):
                continue
            toks = tp.morph_tokens(low)
            if low in vocab["set"] or (toks and all(x in vocab["set"] for x in toks)):
                continue
            for cand, score, _ in process.extract(tp.jamo(low), vocab["jamo"], scorer=fuzz.ratio, limit=3):
                word = vocab["map"][cand]
                if word != low and score >= 70 and abs(len(word) - len(low)) <= 1:
                    fixed = re.sub(rf"(?<!\S){re.escape(t)}(?!\S)", lambda _m: word, q.raw, count=1)
                    out.append(fixed if fixed != q.raw else word)
        return list(dict.fromkeys(out))[:5]

    def _vocab(self):
        gen = self.conn.execute("SELECT v FROM kv WHERE k='index_gen'").fetchone()
        key = (gen[0] if gen else None, self.conn.execute("SELECT COUNT(*), MAX(id) FROM glossary").fetchone()[:])
        cached = getattr(self, "_vocab_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        try:
            self.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_vocab_col USING fts5vocab(fts, 'col')")
            words = [r[0] for r in self.conn.execute(
                "SELECT term, SUM(doc) n FROM fts_vocab_col WHERE col IN ('morph', 'head_morph') "
                "AND length(term) BETWEEN 2 AND 12 GROUP BY term ORDER BY n DESC LIMIT 50000")]
        except sqlite3.OperationalError:
            words = []
        words += [r[0].lower() for r in self.conn.execute("SELECT term FROM glossary")]
        words = [w for w in dict.fromkeys(words) if re.search(r"[가-힣a-z]", w)]
        v = {"set": set(words), "jamo": [tp.jamo(w) for w in words]}
        v["map"] = dict(zip(v["jamo"], words))
        self._vocab_cache = (key, v)
        return v


def _as_list(v) -> list[str]:
    if not v:
        return []
    return [x for x in (v if isinstance(v, list) else [v]) if x]


def normalize_filters(f: dict, roots) -> dict:
    """Folder typed as in Explorer ('영업\\A식품' or 'D:\\문서함\\영업'), with the root name in front ('문서함/영업'),
    any case, with or without quotes. roots: Root objects or names."""
    f = dict(f)
    folder = norm_path((f.get("folder") or "").strip().strip('"').strip("'"))
    root_names = [getattr(r, "name", r) for r in roots]
    absolute = False
    for r in roots:
        rp = norm_path(str(getattr(r, "path", "")))
        if rp and (folder == rp or folder.startswith(rp + "/")):
            if not f.get("root") or f["root"] == r.name:
                f["root"], folder = r.name, folder[len(rp):].strip("/")
                absolute = True  # what is left is already inside the root: no root-name prefix to strip
            break
    if folder and not absolute:
        first, _, rest = folder.partition("/")
        match = next((r for r in root_names if r.casefold() == first), None)
        if match and (not f.get("root") or f["root"] == match):
            f["root"] = match
            folder = rest
    f["folder"] = folder or None
    return f


def _passes(r, f: dict) -> bool:
    if f.get("exts") and r["ext"] not in {e.lower() if e.startswith(".") else "." + e.lower() for e in f["exts"]}:
        return False
    if f.get("root") and r["root"] != f["root"]:
        return False
    if f.get("folder") and not norm_path(r["rel_path"]).startswith(norm_path(f["folder"]) + "/"):
        return False
    if any(norm_path(a) not in norm_path(r["author"] or "") for a in _as_list(f.get("author"))):
        return False
    date = (r["modified"] or r["created"] or "")[:10]
    if f.get("date_from") and (not date or date < f["date_from"]):
        return False
    if f.get("date_to") and (not date or date > f["date_to"]):
        return False
    if not f.get("include_missing", True) and r["status"] == "missing":
        return False
    return True


def _boost(r, b: dict) -> float:
    """Soft preferences from clue search: never removes a result, only re-orders."""
    s = 0.0
    if b.get("exts") and r["ext"] in {e if e.startswith(".") else "." + e for e in b["exts"]}:
        s += 0.01
    if b.get("author") and norm_path(b["author"]) in norm_path(r["author"] or ""):
        s += 0.015
    date = (r["modified"] or r["created"] or "")[:10]
    if b.get("date_from") and b.get("date_to") and date and b["date_from"] <= date <= b["date_to"]:
        s += 0.015
    for t in b.get("folder_terms", []):
        if t and norm_path(t) in norm_path(r["rel_path"]):
            s += 0.008
    return s


def make_snippet(text: str, q: Query, width: int = 90) -> str:
    """Plain-text snippet around the first match; matches wrapped in <<...>> for the UI to highlight."""
    flat = re.sub(r"\s+", " ", re.sub(r"[|#*>\\]", " ", text or "")).strip()
    if not flat:
        return ""
    needles = []
    for t in q.terms + q.phrases + [s for v in q.expansions.values() for s in v]:
        needles.append(t)
        needles.extend(tp.morph_tokens(t))
    needles = sorted({n for n in needles if len(n) >= 1}, key=len, reverse=True)
    low = flat.lower()
    pos = -1
    for n in needles:
        pos = low.find(n.lower())
        if pos >= 0:
            break
    start = max(0, pos - width // 2) if pos >= 0 else 0
    snip = flat[start:start + width + 40]
    marks = [n for n in needles if len(n) >= 2]
    if marks:  # single pass, longest first -> no nested markers
        snip = re.sub("|".join(re.escape(n) for n in marks), lambda m: f"<<{m.group(0)}>>", snip, flags=re.I)
    return ("…" if start > 0 else "") + snip + ("…" if start + width + 40 < len(flat) else "")
