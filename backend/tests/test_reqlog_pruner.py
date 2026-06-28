"""Pruner: delete rows/frames older than retention; idempotent."""
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reqlog_pruner import prune_store
from reqlog_store import _SCHEMA


def _seed_row(db_path, request_id, age_days, frame_path=None):
    received = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
    con = sqlite3.connect(db_path)
    con.executescript(_SCHEMA)
    con.execute(
        "INSERT INTO request_log (request_id, received_at, source, outcome, frame_saved_path) "
        "VALUES (?, ?, ?, ?, ?)",
        (request_id, received, "http:/ingest-frame", "success", frame_path),
    )
    con.commit()
    con.close()


def _seed_frame(frame_dir, name, age_days):
    p = Path(frame_dir) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"%PDF dummy")
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    return p


def test_prune_deletes_only_old_rows_and_old_frames(tmp_path):
    db = tmp_path / "r.db"
    frames = tmp_path / "frames"

    _seed_row(str(db), "ancient", age_days=30, frame_path=str(frames / "ancient.pdf"))
    _seed_row(str(db), "old", age_days=20, frame_path=str(frames / "old.pdf"))
    _seed_row(str(db), "fresh", age_days=2, frame_path=str(frames / "fresh.pdf"))

    old_pdf = _seed_frame(str(frames), "old_orphan.pdf", age_days=20)
    fresh_pdf = _seed_frame(str(frames), "fresh_orphan.pdf", age_days=1)
    _seed_frame(str(frames), "ancient.pdf", age_days=30)
    _seed_frame(str(frames), "old.pdf", age_days=20)
    _seed_frame(str(frames), "fresh.pdf", age_days=2)

    counts = prune_store(str(db), str(frames), rows_days=14, frames_days=7)

    # rows: ancient + old deleted; fresh kept
    con = sqlite3.connect(str(db))
    ids = {row[0] for row in con.execute("SELECT request_id FROM request_log").fetchall()}
    con.close()
    assert ids == {"fresh"}
    assert counts["rows_deleted"] == 2

    # frames: old + ancient + old_orphan deleted; fresh kept
    assert not (frames / "ancient.pdf").exists()
    assert not (frames / "old.pdf").exists()
    assert not old_pdf.exists()
    assert (frames / "fresh.pdf").exists()
    assert fresh_pdf.exists()
    assert counts["frames_deleted"] == 3


def test_prune_is_idempotent(tmp_path):
    db = tmp_path / "r.db"
    frames = tmp_path / "frames"
    _seed_row(str(db), "fresh", age_days=1)
    _seed_frame(str(frames), "fresh.pdf", age_days=0)

    c1 = prune_store(str(db), str(frames), rows_days=14, frames_days=7)
    c2 = prune_store(str(db), str(frames), rows_days=14, frames_days=7)
    assert c1["rows_deleted"] == 0 and c1["frames_deleted"] == 0
    assert c2["rows_deleted"] == 0 and c2["frames_deleted"] == 0


def test_prune_handles_missing_paths(tmp_path):
    """Must not raise if db or frame dir don't exist yet."""
    counts = prune_store(str(tmp_path / "nope.db"), str(tmp_path / "no-dir"),
                         rows_days=14, frames_days=7)
    assert counts == {"rows_deleted": 0, "frames_deleted": 0}
