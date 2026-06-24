"""Phase A stall-fix tests: Gemini per-call timeout + bounded OCR semaphore.

Guarantees:
  1. A hung OCR no longer freezes OTHER sessions — they get a free semaphore slot.
  2. A Gemini timeout (DeadlineExceeded) releases the per-session gate (processing),
     so the session recovers instead of staying stuck "busy" forever.
  3. The fallback chain does NOT retry on a timeout (no N x timeout stacking).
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
import ocr
from main import app
from state import get_control
from google.api_core.exceptions import DeadlineExceeded
from PIL import Image


def _png() -> str:
    buf = io.BytesIO(); Image.new("RGB", (8, 8), "white").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _body(sid):
    return {"frame": _png(), "session_id": sid, "timestamp": "2026-06-24T00:00:00Z"}


def test_hung_session_does_not_block_other_sessions(monkeypatch):
    """With the semaphore (>=2), a hung OCR on session A must NOT stall session B."""
    import threading
    release = threading.Event()

    def maybe_hang(_b64, *a):
        # Session A hangs; everyone else returns instantly.
        if getattr(maybe_hang, "first", True):
            maybe_hang.first = False
            release.wait(timeout=10)
        return {"AI": {"parse_error": "OK"}}
    maybe_hang.first = True
    monkeypatch.setattr(main, "extract_prescription_phase1", maybe_hang)

    # Ensure the semaphore allows parallelism for this test.
    main._ocr_semaphore = __import__("asyncio").Semaphore(3)

    with TestClient(app) as client:
        import threading as t
        def fire_A():
            client.post("/ingest-frame?force=1", json=_body("A"))   # will hang in OCR
        ta = t.Thread(target=fire_A, daemon=True); ta.start()
        time.sleep(0.3)  # let A acquire a slot and hang

        t0 = time.monotonic()
        rb = client.post("/ingest-frame?force=1", json=_body("B"))  # different session
        dt = time.monotonic() - t0
        release.set()  # let A finish so the test can clean up

        assert rb.status_code == 200
        assert dt < 5.0, f"session B stalled {dt:.1f}s behind A's hung call — semaphore not isolating"


def test_timeout_releases_gate_and_is_not_retried(monkeypatch):
    """A Gemini timeout must surface as an error AND release processing; fallback must not retry."""
    calls = {"n": 0}

    def timeout_once(model_name, *a, **k):
        calls["n"] += 1
        raise DeadlineExceeded("simulated gemini timeout")
    monkeypatch.setattr(ocr, "_call_gemini", timeout_once)
    main._ocr_semaphore = __import__("asyncio").Semaphore(3)

    with TestClient(app) as client:
        r = client.post("/ingest-frame?force=1", json=_body("timeout-sess"))
        # Handler catches the error and returns a body (status error), not a hang.
        assert r.status_code == 200
        assert r.json().get("status") in ("error", "processed", "cancelled")
        # Gate released: a follow-up call is admitted (processing reset to False).
        assert get_control("timeout-sess")["processing"] is False
        # Fallback chain did NOT try all 3 models on a timeout (no N x timeout stacking).
        assert calls["n"] == 1, f"expected 1 attempt on timeout, got {calls['n']}"
