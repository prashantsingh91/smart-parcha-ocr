"""Tests for the /ingest-frame decouple fix (nowait=1) + leaky-gate fix.

nowait=1 must return 202 'processing' WITHOUT waiting for OCR; the result must
then be readable via GET /state/json. Default (sync) behavior must be unchanged.
OCR is mocked (no real Gemini) and made slow so the async path is provable.
"""
import base64
import io
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main
from main import app

SENTINEL = "NOWAIT-TEST-DONE"
OCR_SECONDS = 1.5


@pytest.fixture(autouse=True)
def mock_slow_ocr(monkeypatch):
    def slow(_b64, *a):
        time.sleep(OCR_SECONDS)
        return {"AI": {"parse_error": SENTINEL}}
    monkeypatch.setattr(main, "extract_prescription_phase1", slow)
    monkeypatch.setattr(main, "extract_prescription_phase2", slow)


def _png() -> str:
    img = Image.new("RGB", (8, 8), "white")
    buf = io.BytesIO(); img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


from PIL import Image  # noqa: E402  (after path insert)


def test_nowait_returns_202_immediately_without_blocking():
    """nowait=1 must return 202 'processing' in well under the OCR time."""
    with TestClient(app) as client:
        t0 = time.monotonic()
        r = client.post("/ingest-frame?force=1&nowait=1",
                        json={"frame": _png(), "session_id": "nowait-fast", "timestamp": "2026-06-24T00:00:00Z"})
        dt = time.monotonic() - t0
        assert r.status_code == 202, r.text
        assert r.json().get("status") == "processing"
        assert dt < OCR_SECONDS, f"nowait blocked for {dt:.2f}s — it should return immediately"


def test_nowait_result_lands_via_state_json():
    """After the background OCR finishes, GET /state/json exposes the result."""
    with TestClient(app) as client:
        client.post("/ingest-frame?force=1&nowait=1",
                    json={"frame": _png(), "session_id": "nowait-poll", "timestamp": "2026-06-24T00:00:00Z"})
        deadline = time.monotonic() + OCR_SECONDS + 3
        landed = False
        while time.monotonic() < deadline:
            data = client.get("/state/json?session_id=nowait-poll").json()
            if data.get("data", {}).get("AI", {}).get("parse_error") == SENTINEL:
                landed = True
                break
            time.sleep(0.1)
        assert landed, "background OCR result never appeared in /state/json"


def test_sync_default_still_returns_data_inline():
    """Default (no nowait) keeps legacy synchronous behavior: 200 with fields."""
    with TestClient(app) as client:
        r = client.post("/ingest-frame?force=1",
                        json={"frame": _png(), "session_id": "sync-legacy", "timestamp": "2026-06-24T00:00:00Z"})
        assert r.status_code == 200
        body = r.json()
        assert body.get("status") == "processed"
        assert body["data"]["AI"]["parse_error"] == SENTINEL
