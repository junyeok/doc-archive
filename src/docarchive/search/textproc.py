"""Korean text -> search tokens. Three views of the same text:

morph  : Kiwi morphemes (nouns, stems, foreign words, numbers) -> handles 조사/어미 (예산을 -> 예산)
bigram : character 2-grams with spaces removed -> handles 띄어쓰기 (출장 비 == 출장비) and unknown words
codes  : exact codes kept whole (A-017, 제12조의2, 2025-10-14) -> no false matches on 'A 017'
"""
from __future__ import annotations

import re
import threading
import unicodedata
from functools import lru_cache

_KEEP_TAGS = {"NNG", "NNP", "NR", "SL", "SH", "SN", "XR", "VV", "VA", "MAG", "NNB"}
_STOP = {"것", "수", "등", "및", "때", "중"}
_CODE_RE = re.compile(
    r"제\s?\d+\s?조(?:의\s?\d+)?"            # 제12조, 제12조의2
    r"|[A-Za-z]{1,10}(?:[-_.]?[A-Za-z]{1,4})?[-_.]?\d+[A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*"  # A-017, A-017B, SM-G991N, v2.1
    r"|\d{2,4}[-./]\d{1,2}(?:[-./]\d{1,2})?"  # dates 2025-10-14, 25.10
    r"|\d[\d,]{2,}"                           # 1,200 / 2000000
)
_WORD_RE = re.compile(r"[0-9A-Za-z가-힣\u3131-\u318e]+")

_kiwi = None
_kiwi_lock = threading.RLock()


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def kiwi():
    global _kiwi
    if _kiwi is None:
        with _kiwi_lock:
            if _kiwi is None:
                from kiwipiepy import Kiwi
                _kiwi = Kiwi()
    return _kiwi


def add_user_words(words: list[str]) -> None:
    """Register glossary terms so Kiwi keeps them whole (e.g. 핵심성과지표)."""
    k = kiwi()
    for w in words:
        w = nfc(w).strip()
        if w and " " not in w and re.fullmatch(r"[가-힣A-Za-z0-9]+", w):
            try:
                k.add_user_word(w, "NNP", 0)
            except Exception:
                pass
    morph_tokens.cache_clear()


@lru_cache(maxsize=4096)
def morph_tokens(text: str) -> tuple[str, ...]:
    text = nfc(text)
    if not text.strip():
        return ()
    out = []
    with _kiwi_lock:  # Kiwi object is not documented as thread-safe
        toks = kiwi().tokenize(text)
    for t in toks:
        if t.tag in _KEEP_TAGS:
            f = t.form.lower()
            if f and f not in _STOP:
                out.append(f)
    return tuple(out)


def morph_tokens_long(text: str) -> list[str]:
    """Tokenize large bodies in pieces (keeps memory bounded, avoids the lru cache)."""
    out: list[str] = []
    for i in range(0, len(text), 20000):
        out.extend(morph_tokens.__wrapped__(text[i:i + 20000]))
    return out


def compact(text: str) -> str:
    """Lowercase, NFC, only letters/digits (spaces and punctuation removed)."""
    return "".join(_WORD_RE.findall(nfc(text).lower()))


def bigrams(text: str) -> list[str]:
    c = compact(text)
    if len(c) == 1:
        return [c]
    return [c[i:i + 2] for i in range(len(c) - 1)]


def bigrams_per_word(text: str) -> list[list[str]]:
    """Bigrams of each whitespace-separated query word (for AND-within-word matching)."""
    res = []
    for w in nfc(text).split():
        c = compact(w)
        if not c:
            continue
        res.append([c] if len(c) == 1 else [c[i:i + 2] for i in range(len(c) - 1)])
    return res


def normalize_code(s: str) -> str:
    return re.sub(r"\s+", "", nfc(s)).lower().replace(",", "")


_TAIL_CODE = re.compile(r"(?<=[-_.])[a-z]{1,10}[-_.]?\d+[a-z0-9]*(?:[-_.][a-z0-9]+)*$")


def codes(text: str, tails: bool = True) -> list[str]:
    """tails=True (indexing): 'bom_a-017' also yields 'a-017' so a search for A-017 finds it exactly.
    Queries use tails=False: searching 'BOM_A-017' must not turn into 'A-017' and pull in 'ECN-A-017'."""
    out = []
    for m in _CODE_RE.finditer(nfc(text)):
        c = normalize_code(m.group(0))
        out.append(c)
        t = _TAIL_CODE.search(c) if tails else None
        if t and t.group(0) != c:
            out.append(t.group(0))
    return out


# --- Hangul jamo decomposition for typo distance (결제 vs 결재 = 1 jamo) ---
_CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_JONG = " ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"


def jamo(s: str) -> str:
    out = []
    for ch in nfc(s):
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            out.append(_CHO[code // 588])
            out.append(_JUNG[(code % 588) // 28])
            j = _JONG[code % 28]
            if j != " ":
                out.append(j)
        else:
            out.append(ch.lower())
    return "".join(out)
