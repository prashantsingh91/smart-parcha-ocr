"""
Save decoded ingest frames as PNG (max 50 files, manifest ring — Option B).
Logs a line to smartparcha.requests with capture id, source (http/https/ws/wss), session, filename.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from ingest import _b64decode, _is_pdf, _pdf_bytes_to_pil_rgb

logger = logging.getLogger(__name__)
CAPTURE_DIR = Path(__file__).resolve().parent / "captured_frames"
MANIFEST_PATH = CAPTURE_DIR / "manifest.json"
MAX_CAPTURES = 50

_manifest_lock = asyncio.Lock()


def _sanitize_session(session_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)[:96]


def _pil_from_frame_b64(frame_b64: str) -> Image.Image:
    raw = _b64decode(frame_b64)
    if _is_pdf(raw):
        return _pdf_bytes_to_pil_rgb(raw)
    return Image.open(io.BytesIO(raw)).convert("RGB")


def _record_frame_capture_sync(frame_b64: str, session_id: str, source: str) -> None:
    """
    Append one PNG + manifest entry; drop oldest manifest entries (and files) when at cap.
    source: http | https | ws | wss (or other scheme string).
    """
    try:
        img = _pil_from_frame_b64(frame_b64)
    except Exception:
        logger.warning("frame_capture: decode failed for session=%s", session_id, exc_info=True)
        return

    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc)
    capture_id = ts.strftime("%Y%m%dT%H%M%S_") + f"{ts.microsecond // 1000:03d}Z_{uuid.uuid4().hex[:8]}"
    safe_sess = _sanitize_session(session_id)
    filename = f"{capture_id}_{safe_sess}.png"
    path = CAPTURE_DIR / filename

    entries: list[dict[str, Any]] = []
    if MANIFEST_PATH.exists():
        try:
            raw = MANIFEST_PATH.read_text(encoding="utf-8")
            data = json.loads(raw)
            entries = data.get("entries", [])
            if not isinstance(entries, list):
                entries = []
        except Exception:
            entries = []

    while len(entries) >= MAX_CAPTURES:
        old = entries.pop(0)
        old_name = old.get("filename") if isinstance(old, dict) else None
        if isinstance(old_name, str) and old_name:
            old_path = CAPTURE_DIR / old_name
            if old_path.is_file():
                try:
                    old_path.unlink()
                except OSError as e:
                    logger.warning("frame_capture: could not remove %s: %s", old_path, e)

    try:
        img.save(path, format="PNG", optimize=True)
    except Exception:
        logger.exception("frame_capture: save failed %s", path)
        return

    entry = {
        "id": capture_id,
        "filename": filename,
        "session_id": session_id,
        "source": source,
        "created": ts.isoformat(),
    }
    entries.append(entry)
    try:
        MANIFEST_PATH.write_text(
            json.dumps({"entries": entries}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        logger.exception("frame_capture: manifest write failed")

    reqlog = logging.getLogger("smartparcha.requests")
    reqlog.info(
        "frame_capture | id=%s | source=%s | session=%s | file=%s",
        capture_id,
        source,
        session_id,
        filename,
    )


async def record_frame_capture_async(frame_b64: str, session_id: str, source: str) -> None:
    async with _manifest_lock:
        await asyncio.to_thread(_record_frame_capture_sync, frame_b64, session_id, source)
