"""Child-process entry point: read job JSON on stdin, write result JSON to job['out']."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ..config import Policy
from . import convert_in_process
from .model import ConvertError


def main() -> int:
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    out = Path(job["out"])
    try:
        res = convert_in_process(Path(job["path"]), Policy(**job["policy"]), ocr=job.get("ocr", "none"),
                                 soffice=job.get("soffice"), timeout=float(job.get("timeout", 180)))
        out.write_text(json.dumps({"result": res.to_dict()}, ensure_ascii=False), encoding="utf-8")
    except ConvertError as e:
        out.write_text(json.dumps({"error": str(e)}, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # unexpected converter bug: report, don't crash the app
        out.write_text(json.dumps({"error": f"변환 중 오류: {type(e).__name__}: {e}"}, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
