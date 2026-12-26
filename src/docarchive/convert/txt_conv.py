"""TXT -> one section; strict encoding detection (BOM, UTF-8, CP949)."""
from __future__ import annotations

from pathlib import Path

from ..config import Policy
from ..paths import long_path
from .model import ConvertError, ConvertResult, Section, escape_md

MAX_BYTES = 50 * 1024 * 1024


def decode_text(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp949"), "cp949"
    except UnicodeDecodeError as e:
        raise ConvertError(f"인코딩을 판별할 수 없음(UTF-8/CP949 아님): {e}") from e


def convert_txt(path: Path, policy: Policy) -> ConvertResult:
    with open(long_path(path), "rb") as f:
        data = f.read(MAX_BYTES + 1)
    res = ConvertResult(converter="txt")
    if len(data) > MAX_BYTES:
        data = data[:MAX_BYTES]
        res.warnings.append("50MB를 넘는 부분은 잘림")
    text, enc = decode_text(data)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    res.encoding = enc  # type: ignore[attr-defined]  (informational, not serialized)
    res.sections.append(Section(md=escape_md(text).strip()))
    if not text.strip():
        res.warnings.append("빈 파일")
    return res
