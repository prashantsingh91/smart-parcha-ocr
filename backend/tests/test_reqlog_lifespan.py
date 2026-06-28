"""Lifespan helper: starts store + periodic pruner; stops cleanly; singleton accessor."""
import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import reqlog_lifespan as L
from reqlog import ReqLog


def test_lifespan_start_stop_creates_singleton_and_persists(tmp_path):
    """start_request_logging() exposes a store via get_store(); stop flushes."""
    db = tmp_path / "r.db"
    frames = tmp_path / "frames"

    async def run():
        assert L.get_store() is None
        await L.start_request_logging(
            enabled=True,
            db_path=str(db),
            frame_dir=str(frames),
            queue_max=100,
            rows_days=14,
            frames_days=7,
        )
        store = L.get_store()
        assert store is not None

        r = ReqLog(source="http:/ingest-frame", session_id="OP_LIFE")
        r.set_decision("processed")
        r.mark_ocr_attempted()
        r.note_gemini_attempt("gemini-2.5-flash", success=True)
        r.set_result(field_count=1, result_hash="z")
        r.finish()
        store.enqueue(r)

        await L.stop_request_logging()
        assert L.get_store() is None
        return r.request_id

    rid = asyncio.run(run())
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT request_id FROM request_log WHERE request_id=?", (rid,)).fetchone()
    con.close()
    assert row is not None


def test_lifespan_disabled_skips_everything(tmp_path):
    """If enabled=False, no store is created and stop is a no-op."""
    async def run():
        await L.start_request_logging(
            enabled=False,
            db_path=str(tmp_path / "nope.db"),
            frame_dir=str(tmp_path / "frames"),
            queue_max=100,
            rows_days=14,
            frames_days=7,
        )
        assert L.get_store() is None
        await L.stop_request_logging()

    asyncio.run(run())
    assert not (tmp_path / "nope.db").exists()
