"""
Request-scoped log record for the request-DB workflow.

A `ReqLog` is created at each OCR-opportunity entry point, mutated at decision
points, and `.finish()`'d once at the end. `.finish()` does NOT do I/O — the
request path enqueues; a background drainer (separate module) writes.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


_ERROR_DETAIL_MAX = 500
# Heuristic: a run of >=100 non-whitespace base64-ish chars is almost certainly a payload blob.
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{100,}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scrub_and_truncate(detail: str) -> Optional[str]:
    if not detail:
        return None
    scrubbed = _BASE64_RUN.sub(lambda m: f"<base64 chars={len(m.group(0))}>", detail)
    return scrubbed[:_ERROR_DETAIL_MAX]


_SKIP_DECISIONS = {"deduped", "settle_skipped", "blocked"}
_PROCESS_DECISIONS = {"processed", "settle_forced"}


@dataclass
class ReqLog:
    source: str = ""
    session_id: Optional[str] = None
    page_id: Optional[str] = None
    seq: Optional[int] = None
    client_ip: Optional[str] = None
    payload_bytes: int = 0
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    received_at: str = field(default_factory=_utc_now_iso)
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    decision: Optional[str] = None
    ocr_attempted: bool = False
    gemini_attempts: int = 0
    gemini_model_used: Optional[str] = None
    gemini_fallback: bool = False
    lock_wait_ms: Optional[int] = None
    result_field_count: Optional[int] = None
    result_hash: Optional[str] = None
    error_stage: Optional[str] = None
    error_type: Optional[str] = None
    error_detail: Optional[str] = None
    discarded_stale: bool = False
    completed_at: Optional[str] = None
    duration_ms: Optional[int] = None
    outcome: Optional[str] = None
    frame_saved_path: Optional[str] = None

    # mutators ---------------------------------------------------------------

    def set_decision(self, decision: str) -> None:
        self.decision = decision

    def mark_ocr_attempted(self) -> None:
        self.ocr_attempted = True

    def note_gemini_attempt(self, model: str, *, success: bool, error_type: Optional[str] = None) -> None:
        self.gemini_attempts += 1
        if success:
            if self.gemini_attempts > 1:
                self.gemini_fallback = True
            self.gemini_model_used = model
        elif error_type is not None:
            self.error_type = error_type

    def set_lock_wait_ms(self, ms: int) -> None:
        self.lock_wait_ms = ms

    def set_result(self, *, field_count: int, result_hash: str) -> None:
        self.result_field_count = field_count
        self.result_hash = result_hash

    def set_error(self, *, stage: str, type_: str, detail: str = "") -> None:
        self.error_stage = stage
        self.error_type = type_
        self.error_detail = _scrub_and_truncate(detail)

    def mark_discarded_stale(self) -> None:
        self.discarded_stale = True

    # finalize ---------------------------------------------------------------

    def finish(self) -> None:
        self.completed_at = _utc_now_iso()
        self.duration_ms = int((time.perf_counter() - self._t0) * 1000)
        self.outcome = self._compute_outcome()

    def _compute_outcome(self) -> str:
        if self.error_stage is not None:
            return "error"
        if self.discarded_stale:
            return "discarded_stale"
        if self.decision in _SKIP_DECISIONS:
            return "skipped"
        if self.decision in _PROCESS_DECISIONS:
            return "success"
        return "skipped"


def is_anomaly(r: ReqLog) -> bool:
    """Anomaly criteria (spec §5): error | gemini_fallback | discarded_stale | blocked."""
    if r.outcome == "error":
        return True
    if r.gemini_fallback:
        return True
    if r.outcome == "discarded_stale":
        return True
    if r.decision == "blocked":
        return True
    return False
