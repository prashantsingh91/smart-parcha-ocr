"""dHash comparison and stability buffer. Decides when to trigger OCR.

This module normalizes incoming frames to a single-page PDF for downstream OCR.
"""
import base64
import hashlib
import io
from typing import Any

import imagehash
from PIL import Image

from config import get_settings


# Per-session state: last 2 hashes and consecutive "changed" count
_sessions: dict[str, dict[str, Any]] = {}

# HTTP POST /ingest-frame only: last two SHA-256 digests of normalized PDF base64.
_http_ingest_last_two: dict[str, list[str]] = {}


def _b64decode(payload: str) -> bytes:
    return base64.b64decode(payload)


def _is_pdf(data: bytes) -> bool:
    return data[:4] == b"%PDF"


def _pdf_bytes_to_pil_rgb(pdf_bytes: bytes) -> Image.Image:
    """
    Render the first page of a PDF to a PIL RGB image.

    Uses PyMuPDF (fitz) because Pillow cannot reliably render PDFs without
    external system dependencies.
    """
    try:
        import fitz  # type: ignore
    except Exception as e:  # pragma: no cover
        raise RuntimeError(
            "PDF input requires PyMuPDF. Install it with: pip install PyMuPDF"
        ) from e

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if doc.page_count < 1:
            raise ValueError("PDF has no pages.")
        page = doc.load_page(0)
        # Scale for better OCR quality; tradeoff is CPU/time.
        mat = fitz.Matrix(2, 2)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        mode = "RGB"
        img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
        return img
    finally:
        doc.close()


def _pil_rgb_to_pdf_bytes(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.convert("RGB").save(out, format="PDF")
    return out.getvalue()


def normalize_frame_to_pdf_bytes(base64_payload: str) -> bytes:
    """
    Accept base64-encoded image (PNG/JPEG/etc) or base64-encoded PDF.
    Returns a normalized SINGLE-PAGE PDF (page 1 only).
    """
    raw = _b64decode(base64_payload)
    if _is_pdf(raw):
        # Normalize to a single page by re-rendering page 1 and re-encoding as PDF.
        img = _pdf_bytes_to_pil_rgb(raw)
        return _pil_rgb_to_pdf_bytes(img)
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    return _pil_rgb_to_pdf_bytes(img)


def normalize_frame_to_base64_pdf(base64_payload: str) -> str:
    return base64.b64encode(normalize_frame_to_pdf_bytes(base64_payload)).decode("ascii")


def pdf_b64_to_pil_for_hash(base64_pdf: str) -> Image.Image:
    pdf_bytes = _b64decode(base64_pdf)
    return _pdf_bytes_to_pil_rgb(pdf_bytes)


def get_frame_hash(png_bytes: bytes) -> imagehash.ImageHash:
    img = Image.open(io.BytesIO(png_bytes)).convert("L")
    return imagehash.dhash(img)


def get_frame_hash_from_pil(img: Image.Image) -> imagehash.ImageHash:
    return imagehash.dhash(img.convert("L"))


def frame_hash_from_pdf_b64(base64_pdf: str) -> imagehash.ImageHash:
    """Perceptual (dHash) of a normalized base64 PDF's first page, for the settle gate."""
    return get_frame_hash_from_pil(pdf_b64_to_pil_for_hash(base64_pdf))


def should_trigger_ocr(session_id: str, base64_png: str) -> bool:
    """
    Returns True if we should run OCR on this frame:
    - dHash differs from BOTH of the last 2 frames by more than threshold (change detected)
    - We have seen stability_frames consecutive "changed" frames (stroke finished)
    """
    settings = get_settings()
    threshold = settings.dhash_threshold
    stability = settings.stability_frames

    if session_id not in _sessions:
        _sessions[session_id] = {
            "last_hashes": [],
            "changed_count": 0,
        }

    buf = _sessions[session_id]
    # NOTE: "frame" is now base64 PDF; render first page in-memory for hashing.
    current_img = pdf_b64_to_pil_for_hash(base64_png)
    current_hash = get_frame_hash_from_pil(current_img)

    if len(buf["last_hashes"]) < 2:
        buf["last_hashes"].append(current_hash)
        buf["changed_count"] = 0
        return False

    last1 = buf["last_hashes"][-1]
    last2 = buf["last_hashes"][-2]
    dist1 = last1 - current_hash
    dist2 = last2 - current_hash

    if dist1 <= threshold and dist2 <= threshold:
        # No significant change vs both previous frames — reset stability count
        buf["changed_count"] = 0
        buf["last_hashes"] = [last1, current_hash]
        return False

    # Change detected
    buf["changed_count"] += 1
    buf["last_hashes"] = [last1, current_hash]

    if buf["changed_count"] >= stability:
        buf["changed_count"] = 0
        return True
    return False


# ---------------------------------------------------------------------------
# C: stability/settle debounce gate.
#
# Decides WHEN to OCR a live frame. OCR fires only once the page has
# perceptually settled (dHash unchanged for `stability` consecutive frames
# after a real change), with a `max_wait` liveness force so a doctor who never
# pauses still gets periodic updates. This changes which/when frame is sent,
# never the bytes Gemini receives for a given call -> accuracy-neutral.
# ---------------------------------------------------------------------------

_settle_state: dict[str, dict[str, Any]] = {}


def reset_settle_state(session_id: str) -> None:
    _settle_state.pop(session_id, None)


def should_ocr_on_settle(
    session_id: str,
    frame_hash: imagehash.ImageHash,
    *,
    now: float,
    threshold: int,
    stability: int,
    max_wait: float,
) -> bool:
    """Return True iff this frame should be OCR'd.

    `frame_hash` is the perceptual (dHash) hash of the current frame. `now` is a
    monotonic-ish timestamp (seconds). The gate is a pure decision over
    per-session state; the caller computes the hash so this stays unit-testable.
    """
    st = _settle_state.get(session_id)
    if st is None:
        # First frame: establish baseline, start the liveness clock, never fire.
        _settle_state[session_id] = {
            "prev_hash": frame_hash,
            "stable": 0,
            "last_trigger": now,
            "dirty": False,
        }
        return False

    dist = frame_hash - st["prev_hash"]
    st["prev_hash"] = frame_hash

    if dist > threshold:
        # Page is still changing (doctor writing): not settled.
        st["stable"] = 0
        st["dirty"] = True
    elif st["dirty"]:
        # Unchanged vs previous frame, and there is unsent change to capture.
        st["stable"] += 1
        if st["stable"] >= stability:
            st["stable"] = 0
            st["dirty"] = False
            st["last_trigger"] = now
            return True

    # Liveness: continuous writing would never settle; force after max_wait,
    # but only if there is actually new content since the last OCR.
    if st["dirty"] and (now - st["last_trigger"]) >= max_wait:
        st["stable"] = 0
        st["dirty"] = False
        st["last_trigger"] = now
        return True

    return False


def structured_perceptually_changed(
    prev_hash: "imagehash.ImageHash | None",
    curr_hash: "imagehash.ImageHash",
    threshold: int,
) -> bool:
    """Decide whether the structured loop should OCR this frame.

    Returns True (changed -> OCR) when there is no previous extraction to
    compare against, or the current frame's dHash differs from the last-OCR'd
    frame by MORE than `threshold`. This is the perceptual replacement for the
    old exact SHA-256 dedup, which never matched on live camera frames (sensor
    noise differs byte-for-byte every frame) and so re-OCR'd unchanged pages on
    every timer tick.
    """
    if prev_hash is None:
        return True
    return (prev_hash - curr_hash) > threshold


def get_session_metadata(session_id: str) -> dict[str, Any]:
    return _sessions.get(session_id, {"last_hashes": [], "changed_count": 0})


def reset_session_metadata(session_id: str) -> dict[str, Any]:
    _sessions.pop(session_id, None)
    return get_session_metadata(session_id)


def reset_http_ingest_metadata(session_id: str) -> None:
    """Clear rolling frame history used by POST /ingest-frame skip logic."""
    _http_ingest_last_two.pop(session_id, None)


# WebSocket SHA-256 dedup — same algorithm as HTTP ingest
_ws_ingest_last_two: dict[str, list[str]] = {}


def should_process_ws_ingest(session_id: str, raw_base64: str) -> bool:
    """
    For WebSocket live frames: run OCR unless the current frame is byte-identical
    to *both* of the last two submissions (SHA-256).

    Same logic as should_process_http_ingest but uses a separate per-session buffer
    so the two paths don't interfere with each other.
    """
    cur_sha = hashlib.sha256(raw_base64.encode("ascii")).hexdigest()
    buf = _ws_ingest_last_two.setdefault(session_id, [])

    if len(buf) < 2:
        buf.append(cur_sha)
        return True

    last2, last1 = buf[-2], buf[-1]
    if cur_sha == last2 == last1:
        buf[:] = [last1, cur_sha]
        return False

    buf[:] = [last1, cur_sha]
    return True


def reset_ws_ingest_metadata(session_id: str) -> None:
    """Clear rolling frame history used by WebSocket skip logic."""
    _ws_ingest_last_two.pop(session_id, None)


def should_process_http_ingest(session_id: str, raw_base64: str) -> bool:
    """
    For HTTP POST /ingest-frame when force=0 only: run OCR unless the current
    frame is byte-identical to *both* of the last two submissions.

    We hash the raw incoming base64 (before PDF normalization) because identical
    canvases already produce byte-identical PNGs — no need for the expensive
    normalize step.  This lets us skip early and avoid wasted CPU.

    Do not call when force=1 — that path must bypass this logic and leave
    _http_ingest_last_two unchanged.
    """
    cur_sha = hashlib.sha256(raw_base64.encode("ascii")).hexdigest()
    buf = _http_ingest_last_two.setdefault(session_id, [])

    if len(buf) < 2:
        buf.append(cur_sha)
        return True

    last2, last1 = buf[-2], buf[-1]
    if cur_sha == last2 == last1:
        buf[:] = [last1, cur_sha]
        return False

    buf[:] = [last1, cur_sha]
    return True
