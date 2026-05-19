"""Unit tests for the C stability/settle debounce gate (should_ocr_on_settle).

The gate decides WHEN to OCR a live frame: only once the page has perceptually
settled (unchanged for `stability` consecutive frames after a change), with a
`max_wait` liveness force so a continuously-writing doctor still gets updates.
It never changes the bytes sent to Gemini -> provably accuracy-neutral.
"""
import sys
from pathlib import Path

import numpy as np
import imagehash

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import (
    should_ocr_on_settle,
    reset_settle_state,
    frame_hash_from_pdf_b64,
)


def _hash(bits: str) -> imagehash.ImageHash:
    """Build an ImageHash from a string of 0/1 (length must be a perfect square-ish; we use 16)."""
    arr = np.array([c == "1" for c in bits], dtype=bool).reshape(4, 4)
    return imagehash.ImageHash(arr)


H_A = _hash("0000000000000000")  # baseline
H_A2 = _hash("0000000000000001")  # distance 1 from H_A (within threshold)
H_B = _hash("1111111111110000")  # distance 12 from H_A (a real change)


def test_first_frame_never_triggers():
    """No baseline to compare against -> cannot be 'settled' yet."""
    reset_settle_state("s1")
    got = should_ocr_on_settle("s1", H_A, now=0.0, threshold=4, stability=2, max_wait=99)
    assert got is False


def test_change_then_settle_triggers_once():
    """Doctor writes (a change), then pauses for `stability` frames -> one OCR."""
    reset_settle_state("s2")
    kw = dict(threshold=4, stability=2, max_wait=99)
    assert should_ocr_on_settle("s2", H_A, now=0.0, **kw) is False   # baseline
    assert should_ocr_on_settle("s2", H_B, now=1.0, **kw) is False   # change (writing)
    assert should_ocr_on_settle("s2", H_B, now=2.0, **kw) is False   # stable #1
    assert should_ocr_on_settle("s2", H_B, now=3.0, **kw) is True    # stable #2 -> settled
    assert should_ocr_on_settle("s2", H_B, now=4.0, **kw) is False   # still settled, no re-OCR


def test_continuous_writing_forced_by_max_wait():
    """Doctor never pauses (every frame changes) -> force one OCR after max_wait."""
    reset_settle_state("s3")
    kw = dict(threshold=4, stability=3, max_wait=5.0)
    hashes = [H_A, H_B, H_A, H_B, H_A, H_B, H_A]  # alternating: always > threshold
    assert should_ocr_on_settle("s3", hashes[0], now=0.0, **kw) is False  # baseline @ t0
    # frames keep changing; none settle. No force until now - last_trigger >= 5.0
    assert should_ocr_on_settle("s3", hashes[1], now=2.0, **kw) is False
    assert should_ocr_on_settle("s3", hashes[2], now=4.0, **kw) is False
    assert should_ocr_on_settle("s3", hashes[3], now=5.0, **kw) is True   # forced @ t5
    # clock resets at forced trigger; no immediate re-force
    assert should_ocr_on_settle("s3", hashes[4], now=6.0, **kw) is False
    assert should_ocr_on_settle("s3", hashes[5], now=10.0, **kw) is True  # forced again @ t10


def test_max_wait_does_not_force_when_nothing_changed():
    """Settled page with no new ink must not be re-OCR'd just because time passed."""
    reset_settle_state("s4")
    kw = dict(threshold=4, stability=2, max_wait=5.0)
    assert should_ocr_on_settle("s4", H_A, now=0.0, **kw) is False   # baseline
    # never any change vs baseline; long time passes
    assert should_ocr_on_settle("s4", H_A2, now=20.0, **kw) is False
    assert should_ocr_on_settle("s4", H_A, now=40.0, **kw) is False


def _pdf_b64_with_box(x: int) -> str:
    """A white-page PDF with a small black box at offset x (varies the image)."""
    import base64, io
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (200, 200), "white")
    ImageDraw.Draw(img).rectangle([x, 40, x + 30, 70], fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_frame_hash_identical_for_identical_pdf_and_differs_for_different():
    """Same page -> distance 0; clearly different page -> distance > 0."""
    a = frame_hash_from_pdf_b64(_pdf_b64_with_box(10))
    a_again = frame_hash_from_pdf_b64(_pdf_b64_with_box(10))
    b = frame_hash_from_pdf_b64(_pdf_b64_with_box(140))
    assert (a - a_again) == 0
    assert (a - b) > 0


def test_reset_clears_state():
    """reset_settle_state drops the session so the next frame is a fresh baseline."""
    reset_settle_state("s5")
    kw = dict(threshold=4, stability=1, max_wait=99)
    should_ocr_on_settle("s5", H_A, now=0.0, **kw)
    should_ocr_on_settle("s5", H_B, now=1.0, **kw)
    reset_settle_state("s5")
    # fresh baseline -> first call after reset never triggers
    assert should_ocr_on_settle("s5", H_B, now=2.0, **kw) is False
