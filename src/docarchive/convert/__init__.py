"""Converter registry. convert_file() runs the converter in a child process (timeout, crash isolation)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from ..config import Config, Policy
from .model import ConvertError, ConvertResult, Section

__all__ = ["ConvertError", "ConvertResult", "Section", "convert_file", "convert_in_process", "name_only"]

KIND = {  # what people call a file type (searchable: "엑셀", "한글", "사진" find these by name)
    **dict.fromkeys(["xlsx", "xls", "xlsm", "csv"], "엑셀 표"), **dict.fromkeys(["hwp", "hwpx"], "한글 문서"),
    **dict.fromkeys(["jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "heic", "webp"], "그림 사진"),
    **dict.fromkeys(["zip", "7z", "rar", "alz", "egg", "tar", "gz"], "압축 파일"),
    **dict.fromkeys(["mp4", "avi", "mov", "wmv", "mkv"], "동영상"), **dict.fromkeys(["mp3", "wav", "m4a"], "녹음 소리"),
    **dict.fromkeys(["dwg", "dxf", "step", "stp", "igs", "stl"], "도면 CAD"), "msg": "메일", "eml": "메일",
}


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def name_only(path: Path, why: str | None = None) -> ConvertResult:
    """A file whose text we do not read: the note carries its name, kind and size, so it is found by name."""
    ext = path.suffix.lower().lstrip(".")
    try:
        size = _size(os.path.getsize(path))
    except OSError:
        size = ""
    kind = KIND.get(ext, "")
    line = " · ".join(x for x in [f"{kind} ({ext.upper()})" if kind else (ext.upper() + " 파일" if ext else "파일"), size] if x)
    body = line + "\n\n내용은 읽지 않고 이름으로만 찾습니다. [원본 열기]로 여세요."
    return ConvertResult(converter="name", sections=[Section(md=body)], title=path.stem,
                         warnings=[why] if why else [])


def convert_in_process(path: Path, policy: Policy, *, ocr: str = "none", soffice: str | None = None,
                       timeout: float = 180.0) -> ConvertResult:
    ext = path.suffix.lower()
    if ext == ".docx":
        from .docx_conv import convert_docx
        return convert_docx(path, policy)
    if ext == ".pptx":
        from .pptx_conv import convert_pptx
        return convert_pptx(path, policy)
    if ext == ".txt":
        from .txt_conv import convert_txt
        return convert_txt(path, policy)
    if ext == ".pdf":
        from .pdf_conv import convert_pdf
        return convert_pdf(path, policy, ocr)
    if ext in (".doc", ".ppt"):
        from .legacy_conv import convert_legacy
        return convert_legacy(path, policy, soffice, timeout)
    raise ConvertError(f"지원하지 않는 형식: {ext}")


DRM_NOTE = "암호화(DRM)된 문서로 보임"  # marks such documents (counted on the screen, never listed one by one)
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def protected(path: Path) -> str | None:
    """Why a document cannot be read, judged from its first bytes: company DRM wraps the file in its own
    container (Word still opens it on a PC with the DRM agent; this program never decrypts). None: looks normal."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except PermissionError:
        return "읽기가 막힌 파일(DRM 등)"
    except OSError:
        return None
    if not head:
        return None
    ext = path.suffix.lower()
    if ext in (".docx", ".pptx"):
        if head.startswith(b"PK"):
            return None
        return "암호가 걸린 문서" if head.startswith(_OLE) else DRM_NOTE
    if ext in (".doc", ".ppt"):
        return None if head.startswith(_OLE) else DRM_NOTE
    if ext == ".pdf":
        return None if b"%PDF" in head[:1024] else DRM_NOTE
    if ext == ".txt":
        if head.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
            return None  # a text with a byte-order mark (UTF-16 has NUL bytes by nature)
        odd = sum(1 for b in head if b < 9 or 13 < b < 32)
        return DRM_NOTE if b"\x00" in head or odd > len(head) * 0.1 else None
    return None


def convert_file(path: Path, cfg: Config) -> ConvertResult:
    from ..paths import is_document
    if not is_document(path):
        return name_only(path)
    why = protected(path)
    if why:
        raise ConvertError(why)
    if not cfg.convert_isolated:
        return convert_in_process(path, cfg.policy, ocr=cfg.ocr, soffice=cfg.soffice, timeout=cfg.convert_timeout)
    fd, out = tempfile.mkstemp(prefix="docarchive-conv-", suffix=".json")
    os.close(fd)
    job = {"path": str(path), "policy": asdict(cfg.policy), "ocr": cfg.ocr, "soffice": cfg.soffice,
           "timeout": cfg.convert_timeout, "out": out}
    try:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "docarchive.convert.worker"],
                input=json.dumps(job).encode("utf-8"),
                capture_output=True,
                timeout=cfg.convert_timeout + 30,
            )
        except subprocess.TimeoutExpired as e:
            raise ConvertError(f"변환 시간 초과({cfg.convert_timeout:.0f}초)") from e
        data = json.loads(Path(out).read_text(encoding="utf-8") or "{}") if os.path.getsize(out) else {}
        if proc.returncode != 0 or not data:
            tail = proc.stderr.decode("utf-8", "ignore")[-400:]
            raise ConvertError(f"변환기 비정상 종료(code {proc.returncode}): {tail}")
        if "error" in data:
            raise ConvertError(data["error"])
        return ConvertResult.from_dict(data["result"])
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
