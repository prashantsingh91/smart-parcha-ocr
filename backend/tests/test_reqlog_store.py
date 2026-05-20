"""Unit tests for RequestLogStore: SQLite drainer + frame writer (off the request path)."""
import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reqlog import ReqLog
from reqlog_store import RequestLogStore


def _row_for(db_path, request_id):
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            "SELECT request_id, source, session_id, outcome, decision, gemini_attempts, "
            "       gemini_fallback, gemini_model_used, error_stage, error_type, "
            "       result_field_count, result_hash, frame_saved_path "
            "FROM request_log WHERE request_id=?",
            (request_id,),
        )
        return cur.fetchone()
    finally:
        con.close()


def test_enqueue_then_stop_persists_row(tmp_path):
    """A finished ReqLog enqueued before stop() must end up in SQLite."""
    db = tmp_path / "r.db"
    store = RequestLogStore(db_path=str(db), frame_dir=str(tmp_path / "frames"))

    async def run():
        await store.start()
        r = ReqLog(source="http:/ingest-frame", session_id="OP1")
        r.set_decision("processed")
        r.mark_ocr_attempted()
        r.note_gemini_attempt("gemini-2.5-flash", success=True)
        r.set_result(field_count=7, result_hash="hh")
        r.finish()
        store.enqueue(r)
        await store.stop(deadline_s=2.0)
        return r.request_id

    rid = asyncio.run(run())
    row = _row_for(str(db), rid)
    assert row is not None
    request_id, source, sid, outcome, decision, attempts, fallback, model, _es, _et, fc, rh, fsp = row
    assert source == "http:/ingest-frame"
    assert sid == "OP1"
    assert outcome == "success"
    assert decision == "processed"
    assert attempts == 1
    assert fallback == 0
    assert model == "gemini-2.5-flash"
    assert fc == 7
    assert rh == "hh"
    assert fsp is None  # non-anomalous -> no frame saved


def _anomalous_reqlog(session="OP1"):
    r = ReqLog(source="http:/ingest-frame", session_id=session)
    r.set_decision("processed")
    r.mark_ocr_attempted()
    r.set_error(stage="gemini", type_="429", detail="quota")
    r.finish()
    return r


def test_anomaly_with_pdf_bytes_saves_pdf_file(tmp_path):
    db = tmp_path / "r.db"
    frames = tmp_path / "frames"
    store = RequestLogStore(db_path=str(db), frame_dir=str(frames))
    pdf_magic = b"%PDF-1.4 dummy content"

    async def run():
        await store.start()
        r = _anomalous_reqlog()
        store.enqueue(r, frame_bytes=pdf_magic)
        await store.stop()
        return r.request_id

    rid = asyncio.run(run())
    expected = frames / f"{rid}.pdf"
    assert expected.is_file()
    assert expected.read_bytes() == pdf_magic
    row = _row_for(str(db), rid)
    assert row[-1] == str(expected)  # frame_saved_path column


def test_non_anomaly_with_frame_bytes_does_not_save_file(tmp_path):
    """Belt-and-suspenders: even if frame bytes are passed, a non-anomalous request must not persist them."""
    db = tmp_path / "r.db"
    frames = tmp_path / "frames"
    store = RequestLogStore(db_path=str(db), frame_dir=str(frames))

    async def run():
        await store.start()
        r = ReqLog(source="http:/ingest-frame", session_id="OP1")
        r.set_decision("processed")
        r.mark_ocr_attempted()
        r.note_gemini_attempt("gemini-2.5-flash", success=True)
        r.set_result(field_count=3, result_hash="x")
        r.finish()
        store.enqueue(r, frame_bytes=b"%PDF-1.4 dummy")
        await store.stop()
        return r.request_id

    rid = asyncio.run(run())
    assert not any(frames.iterdir()) if frames.exists() else True
    assert _row_for(str(db), rid)[-1] is None


def test_db_write_failure_does_not_raise_to_caller(tmp_path):
    """If SQLite write fails mid-drain, the drainer must swallow it; .stop() returns cleanly."""
    db = tmp_path / "r.db"
    store = RequestLogStore(db_path=str(db), frame_dir=str(tmp_path / "frames"))

    async def run():
        await store.start()
        # Sabotage: replace db file with a directory so any write fails.
        Path(db).unlink()
        Path(db).mkdir()
        r = _anomalous_reqlog()
        store.enqueue(r)
        await store.stop()

    # Must not raise.
    asyncio.run(run())


def test_overflow_drops_OLDEST_not_newest(tmp_path):
    """Spec §6: queue full -> drop the OLDEST so the latest debug context survives."""
    db = tmp_path / "r.db"
    store = RequestLogStore(db_path=str(db), frame_dir=str(tmp_path / "frames"), queue_max=2)

    async def run():
        # Don't start the drainer yet; manually fill the queue past its cap.
        # We'll start, then immediately enqueue more than cap before the drainer wakes.
        Path(db).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db)) as con:
            con.executescript(_schema_for_test())
        # Bypass start() so the drainer doesn't immediately empty the queue.
        # Directly fill: enqueue 3 items with cap=2 -> the OLDEST must be dropped.
        r1 = _anomalous_reqlog("S1")
        r2 = _anomalous_reqlog("S2")
        r3 = _anomalous_reqlog("S3")
        store.enqueue(r1)
        store.enqueue(r2)
        store.enqueue(r3)  # cap exceeded -> oldest (r1) must be dropped
        # Now run the drainer to write what's left.
        store._task = asyncio.create_task(store._drain())  # type: ignore[attr-defined]
        await store.stop()
        return [r1.request_id, r2.request_id, r3.request_id]

    rids = asyncio.run(run())
    # r1 should be GONE, r2 and r3 should be present.
    assert _row_for(str(db), rids[0]) is None
    assert _row_for(str(db), rids[1]) is not None
    assert _row_for(str(db), rids[2]) is not None


def _schema_for_test():
    """Return the schema string so the overflow test can pre-create the DB without start()."""
    from reqlog_store import _SCHEMA
    return _SCHEMA
