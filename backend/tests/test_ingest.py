"""Unit tests for ingest module: normalize_frame_to_pdf_bytes accepts image and PDF."""
import base64
import io

import pytest
from PIL import Image

# Import from parent package (run from backend: pytest tests/)
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import normalize_frame_to_pdf_bytes, normalize_frame_to_base64_pdf


def _minimal_png_base64() -> str:
    """Return base64 of a minimal valid PNG (small image)."""
    img = Image.new("RGB", (10, 10), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _minimal_pdf_base64() -> str:
    """Return base64 of a minimal valid single-page PDF (PyMuPDF can open it)."""
    import fitz
    doc = fitz.open()
    doc.insert_page(0, width=612, height=792)
    pdf_bytes = doc.tobytes()
    doc.close()
    return base64.b64encode(pdf_bytes).decode("ascii")


def test_normalize_frame_to_pdf_bytes_accepts_image():
    """API accepts base64 image; returns single-page PDF bytes."""
    b64 = _minimal_png_base64()
    result = normalize_frame_to_pdf_bytes(b64)
    assert isinstance(result, bytes)
    assert result[:4] == b"%PDF"


def test_normalize_frame_to_pdf_bytes_accepts_pdf():
    """API accepts base64 PDF; returns normalized single-page PDF bytes."""
    b64 = _minimal_pdf_base64()
    result = normalize_frame_to_pdf_bytes(b64)
    assert isinstance(result, bytes)
    assert result[:4] == b"%PDF"


def test_normalize_frame_to_base64_pdf_roundtrip():
    """Base64 PDF in -> base64 PDF out (string)."""
    b64 = _minimal_pdf_base64()
    out = normalize_frame_to_base64_pdf(b64)
    assert isinstance(out, str)
    decoded = base64.b64decode(out)
    assert decoded[:4] == b"%PDF"
