"""Small helpers used by main.py to populate and emit ReqLog records."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any, Optional

from reqlog import ReqLog, is_anomaly

_STATUS_3DIGIT = re.compile(r"\b([45]\d{2})\b")


def _count_populated(state: dict[str, Any]) -> int:
    """Non-PHI summary: number of AI/visitpad fields that have any content."""
    if not isinstance(state, dict):
        return 0
    n = 0
    ai = state.get("AI") if isinstance(state.get("AI"), dict) else {}
    for v in ai.values():
        if isinstance(v, str) and v.strip():
            n += 1
    visitpad = state.get("visitpad") if isinstance(state.get("visitpad"), dict) else {}
    presc = visitpad.get("prescription") if isinstance(visitpad.get("prescription"), dict) else {}
    for v in presc.values():
        if isinstance(v, list) and v:
            n += 1
        elif isinstance(v, str) and v.strip():
            n += 1
    return n


def _hash_extraction(extraction: Any) -> str:
    try:
        s = json.dumps(extraction, sort_keys=True, ensure_ascii=False)
    except Exception:
        s = str(extraction)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _classify_gemini_error(e: BaseException) -> str:
    """Best-effort short error_type: pull an HTTP status if present, else exception class."""
    msg = str(e)
    m = _STATUS_3DIGIT.search(msg)
    if m:
        return m.group(1)
    return type(e).__name__


def _emit_req_log(r: ReqLog, *, raw_frame_b64: Optional[str] = None) -> None:
    """Finish the row and enqueue. Decode the raw frame only on anomaly."""
    # Import locally to avoid a circular import at module load.
    from reqlog_lifespan import get_store

    r.finish()
    store = get_store()
    if store is None:
        return
    frame_bytes: Optional[bytes] = None
    if raw_frame_b64 and is_anomaly(r):
        try:
            frame_bytes = base64.b64decode(raw_frame_b64)
        except Exception:
            frame_bytes = None
    store.enqueue(r, frame_bytes=frame_bytes)
