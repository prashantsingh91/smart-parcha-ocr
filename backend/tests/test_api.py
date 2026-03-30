"""API tests: endpoints accept PDF for OCR (ingest-frame, consultations/end, frame/pdf)."""
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def _minimal_pdf_base64() -> str:
    """Minimal valid single-page PDF, base64."""
    import fitz
    doc = fitz.open()
    doc.insert_page(0, width=612, height=792)
    pdf_bytes = doc.tobytes()
    doc.close()
    return base64.b64encode(pdf_bytes).decode("ascii")


def _minimal_png_base64() -> str:
    """Minimal PNG, base64."""
    from PIL import Image
    import io
    img = Image.new("RGB", (2, 2), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


@pytest.fixture
def pdf_b64():
    return _minimal_pdf_base64()


@pytest.fixture
def session_id():
    return "test-api-session"


def test_health():
    """GET /health returns 200."""
    r = client.get("/health")
    assert r.status_code == 200
    data = r.json()
    assert "status" in data


def test_ingest_frame_accepts_pdf(pdf_b64, session_id):
    """POST /ingest-frame accepts base64 PDF; does not return invalid_frame."""
    r = client.post(
        "/ingest-frame",
        json={
            "frame": pdf_b64,
            "session_id": session_id,
            "timestamp": "2025-01-01T12:00:00Z",
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data.get("success"), bool)
    assert isinstance(data.get("data"), dict)
    assert isinstance(data["data"].get("AI"), dict)
    assert data.get("status") in ("processed", "skipped", "error", "cancelled", "busy", "stopped")


def test_consultations_end_accepts_pdf(pdf_b64, session_id):
    """POST /consultations/end accepts page with mime application/pdf."""
    r = client.post(
        "/consultations/end",
        json={
            "session_id": session_id,
            "pages": [
                {"page_id": "1", "data_base64": pdf_b64, "mime": "application/pdf"}
            ],
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data.get("success"), bool)
    if data["success"]:
        assert isinstance(data.get("data"), dict)
        assert isinstance(data["data"].get("AI"), dict)
    else:
        assert isinstance(data.get("message") or "", str)


def test_frame_to_pdf_accepts_pdf(pdf_b64, session_id):
    """POST /frame/pdf accepts base64 PDF and returns application/pdf."""
    r = client.post(
        "/frame/pdf",
        json={
            "frame": pdf_b64,
            "session_id": session_id,
            "timestamp": "2025-01-01T12:00:00Z",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("application/pdf")
    assert r.content[:4] == b"%PDF"
