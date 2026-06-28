"""Unit tests for ReqLog state machine + anomaly classifier (no I/O)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reqlog import ReqLog, is_anomaly


def test_successful_processed_request_outcome_and_not_anomaly():
    """A processed request that produced a result -> outcome='success', not anomalous."""
    r = ReqLog(source="http:/ingest-frame", session_id="OP123", client_ip="1.2.3.4",
               payload_bytes=12345)
    r.set_decision("processed")
    r.mark_ocr_attempted()
    r.note_gemini_attempt("gemini-2.5-flash", success=True)
    r.set_result(field_count=12, result_hash="abc")
    r.finish()
    assert r.outcome == "success"
    assert r.error_stage is None
    assert r.duration_ms is not None and r.duration_ms >= 0
    assert is_anomaly(r) is False


def test_deduped_request_outcome_skipped_and_not_anomaly():
    """Gate said deduped -> Gemini never called -> outcome='skipped'."""
    r = ReqLog(source="http:/ingest-frame", session_id="s1")
    r.set_decision("deduped")
    r.finish()
    assert r.outcome == "skipped"
    assert is_anomaly(r) is False


def test_blocked_request_is_skipped_outcome_but_IS_anomaly():
    """begin_ocr_job denied -> outcome='skipped' but is_anomaly=True (debug-worthy)."""
    r = ReqLog(source="ws:/ws/live:frame", session_id="s1")
    r.set_decision("blocked")
    r.finish()
    assert r.outcome == "skipped"
    assert is_anomaly(r) is True


def test_error_outcome_when_error_stage_set():
    """Any error_stage set -> outcome='error' and is_anomaly=True."""
    r = ReqLog(source="http:/ingest-frame", session_id="s1")
    r.set_decision("processed")
    r.set_error(stage="gemini", type_="429", detail="quota")
    r.finish()
    assert r.outcome == "error"
    assert r.error_stage == "gemini"
    assert r.error_type == "429"
    assert is_anomaly(r) is True


def test_discarded_stale_outcome_and_anomaly():
    """Revision moved before result could apply -> discarded_stale, anomaly."""
    r = ReqLog(source="ws:/ws/live:frame", session_id="s1")
    r.set_decision("processed")
    r.mark_discarded_stale()
    r.finish()
    assert r.outcome == "discarded_stale"
    assert is_anomaly(r) is True


def test_gemini_fallback_detected_when_2nd_model_wins():
    """First model failed, second succeeded -> gemini_fallback=True, model_used=second."""
    r = ReqLog(source="http:/ingest-frame", session_id="s1")
    r.set_decision("processed")
    r.mark_ocr_attempted()
    r.note_gemini_attempt("gemini-2.5-flash", success=False, error_type="504")
    r.note_gemini_attempt("gemini-2.5-flash-lite", success=True)
    r.set_result(field_count=10, result_hash="h")
    r.finish()
    assert r.gemini_attempts == 2
    assert r.gemini_fallback is True
    assert r.gemini_model_used == "gemini-2.5-flash-lite"
    assert r.outcome == "success"
    assert is_anomaly(r) is True  # fallback IS an anomaly per spec


def test_no_fallback_when_first_model_succeeds():
    """First model wins -> not a fallback, not anomalous."""
    r = ReqLog(source="http:/ingest-frame", session_id="s1")
    r.set_decision("processed")
    r.mark_ocr_attempted()
    r.note_gemini_attempt("gemini-2.5-flash", success=True)
    r.set_result(field_count=10, result_hash="h")
    r.finish()
    assert r.gemini_fallback is False
    assert r.gemini_model_used == "gemini-2.5-flash"
    assert is_anomaly(r) is False


def test_error_detail_truncated_to_500_chars_and_base64_scrubbed():
    """Long error_detail is capped; long base64 substrings are redacted."""
    r = ReqLog(source="http:/ingest-frame", session_id="s1")
    # Realistic long error message: spaces + punctuation so it ISN'T matched
    # by the base64-run scrubber. Should hit pure truncation @500.
    long_msg = ("Expecting value: line 1 column 1 (char 0). Raw response was: "
                "this is some text with spaces ") * 30
    assert len(long_msg) > 500
    r.set_error(stage="parse", type_="JSONDecodeError", detail=long_msg)
    assert len(r.error_detail) == 500

    r2 = ReqLog(source="http:/ingest-frame", session_id="s1")
    b64ish = "x" * 200  # 200-char run looks like a big base64 blob
    r2.set_error(stage="gemini", type_="500", detail=f"prefix {b64ish} suffix")
    assert "<base64" in r2.error_detail or len(b64ish) > len(r2.error_detail)
