"""Legacy .doc/.ppt: convert with LibreOffice headless into a temp dir, then use the modern converter."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from ..config import Policy
from .model import ConvertError, ConvertResult


def libreoffice_convert(path: Path, target_ext: str, soffice: str | None, timeout: float) -> Path:
    exe = soffice or shutil.which("soffice") or shutil.which("libreoffice")
    if not exe or not Path(exe).exists() and not shutil.which(exe):
        raise ConvertError("구형 형식(.doc/.ppt)은 LibreOffice가 필요함(설정 soffice 경로 확인)")
    out_dir = Path(tempfile.mkdtemp(prefix="docarchive-lo-"))
    profile = Path(tempfile.mkdtemp(prefix="docarchive-lo-profile-"))
    try:
        cmd = [
            exe,
            f"-env:UserInstallation={profile.as_uri()}",  # isolated profile: no shared lock, no macros config
            "--headless", "--norestore", "--nolockcheck",
            "--convert-to", target_ext, "--outdir", str(out_dir), str(path),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        out = out_dir / (path.stem + "." + target_ext)
        if proc.returncode != 0 or not out.exists():
            raise ConvertError(f"LibreOffice 변환 실패(code {proc.returncode}): {proc.stderr.decode(errors='ignore')[-300:]}")
        return out
    except subprocess.TimeoutExpired as e:
        raise ConvertError("LibreOffice 변환 시간 초과") from e
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def convert_legacy(path: Path, policy: Policy, soffice: str | None, timeout: float) -> ConvertResult:
    from .docx_conv import convert_docx
    from .pptx_conv import convert_pptx

    ext = path.suffix.lower()
    target = {".doc": "docx", ".ppt": "pptx"}[ext]
    out = libreoffice_convert(path, target, soffice, timeout)
    try:
        res = convert_docx(out, policy) if target == "docx" else convert_pptx(out, policy)
    finally:
        shutil.rmtree(out.parent, ignore_errors=True)
    res.converter = f"{ext[1:]}->libreoffice->{target}"
    return res
