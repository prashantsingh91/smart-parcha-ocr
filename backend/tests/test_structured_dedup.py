"""Unit tests for the structured-loop perceptual (dHash) dedup.

The structured loop fires OCR on a timer. Its guard must be PERCEPTUAL, not a
byte hash: live camera frames differ byte-for-byte every frame (sensor noise),
so the old SHA-256 dedup never matched and the loop re-OCR'd unchanged pages on
every tick. structured_perceptually_changed gates on dHash distance instead.
"""
import sys
from pathlib import Path

import numpy as np
import imagehash

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest import structured_perceptually_changed


def _hash(bits: str) -> imagehash.ImageHash:
    arr = np.array([c == "1" for c in bits], dtype=bool).reshape(4, 4)
    return imagehash.ImageHash(arr)


H_A = _hash("0000000000000000")   # baseline
H_A_NOISE = _hash("0000000000000001")  # distance 1 from H_A (camera noise)
H_B = _hash("1111111111110000")   # distance 12 from H_A (a real change)


def test_no_previous_extraction_triggers():
    """First frame of a session has nothing to compare against -> must OCR."""
    assert structured_perceptually_changed(None, H_A, threshold=4) is True


def test_identical_page_is_deduped():
    """Same page re-sent (distance 0) -> no OCR. This is the core bug fix."""
    assert structured_perceptually_changed(H_A, H_A, threshold=4) is False


def test_sensor_noise_within_threshold_is_deduped():
    """Tiny dHash drift from camera noise must NOT count as a change."""
    assert structured_perceptually_changed(H_A, H_A_NOISE, threshold=4) is False


def test_real_change_triggers():
    """A meaningful content change (distance > threshold) -> OCR."""
    assert structured_perceptually_changed(H_A, H_B, threshold=4) is True
