"""Optional OCR engines. Only imported when configured, so the app runs without them."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path


class RapidOCREngine:
    """RapidOCR (ONNX runtime, PaddleOCR models). Korean recognition model must be configured offline."""

    def __init__(self):
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        self._ocr = RapidOCR()

    def ocr_image(self, image) -> str:
        result, _ = self._ocr(image)
        if not result:
            return ""
        # result: [ [box, text, score], ... ] -> sort top-to-bottom, left-to-right
        items = sorted(result, key=lambda r: (round(r[0][0][1] / 10), r[0][0][0]))
        return "\n".join(r[1] for r in items if r[2] >= 0.5)

    def ocr_pdf_page(self, path: Path, index: int, dpi: int = 250) -> str:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        try:
            page = pdf[index]
            bitmap = page.render(scale=dpi / 72)
            image = bitmap.to_numpy()
        finally:
            pdf.close()
        return self.ocr_image(image)


@lru_cache(maxsize=4)
def get_engine(name: str):
    if not name or name == "none":
        return None
    if name == "rapidocr":
        try:
            return RapidOCREngine()
        except Exception:
            return None
    return None
