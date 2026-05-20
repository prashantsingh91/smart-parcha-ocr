"""
Age-based pruner for request_log rows and request_frames files.

Idempotent. Safe to run on missing paths (returns zero counts).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict

logger = logging.getLogger(__name__)


def prune_store(db_path: str, frame_dir: str, *, rows_days: int, frames_days: int) -> Dict[str, int]:
    """Delete DB rows older than `rows_days` and frame files older than `frames_days`."""
    counts = {"rows_deleted": 0, "frames_deleted": 0}

    db = Path(db_path)
    if db.is_file():
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=rows_days)).isoformat()
        try:
            with sqlite3.connect(db_path) as con:
                cur = con.execute(
                    "DELETE FROM request_log WHERE received_at < ?",
                    (cutoff_iso,),
                )
                counts["rows_deleted"] = cur.rowcount or 0
                con.commit()
        except sqlite3.Error:
            logger.exception("reqlog_pruner: row prune failed")

    fdir = Path(frame_dir)
    if fdir.is_dir():
        cutoff_ts = time.time() - frames_days * 86400
        for p in fdir.iterdir():
            if not p.is_file():
                continue
            try:
                if p.stat().st_mtime < cutoff_ts:
                    p.unlink()
                    counts["frames_deleted"] += 1
            except OSError:
                logger.exception("reqlog_pruner: failed to remove %s", p)

    return counts
