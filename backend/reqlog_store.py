"""
SQLite-backed store + background drainer for ReqLog records.

Off the request path: the request enqueues; this module drains and writes.
Any I/O failure here is swallowed (logged via journald) — must never raise to
the caller.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Optional, Tuple

from reqlog import ReqLog, is_anomaly

logger = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    received_at TEXT,
    completed_at TEXT,
    duration_ms INTEGER,
    lock_wait_ms INTEGER,
    source TEXT,
    client_ip TEXT,
    session_id TEXT,
    page_id TEXT,
    seq INTEGER,
    payload_bytes INTEGER,
    decision TEXT,
    ocr_attempted INTEGER,
    gemini_model_used TEXT,
    gemini_attempts INTEGER,
    gemini_fallback INTEGER,
    outcome TEXT,
    error_stage TEXT,
    error_type TEXT,
    error_detail TEXT,
    result_field_count INTEGER,
    result_hash TEXT,
    frame_saved_path TEXT,
    schema_version INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_request_log_received_at ON request_log(received_at);
CREATE INDEX IF NOT EXISTS idx_request_log_session ON request_log(session_id, received_at);
CREATE INDEX IF NOT EXISTS idx_request_log_outcome ON request_log(outcome, received_at);
"""


class RequestLogStore:
    """Background drainer: enqueue rows on request path, write to SQLite off-path."""

    def __init__(self, db_path: str, frame_dir: str, queue_max: int = 10_000):
        self._db_path = db_path
        self._frame_dir = Path(frame_dir)
        self._queue: "asyncio.Queue[Optional[Tuple[ReqLog, Optional[bytes]]]]" = asyncio.Queue(maxsize=queue_max)
        self._task: Optional[asyncio.Task] = None
        self._stop_sentinel = object()  # placeholder; we use None below

    async def start(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._frame_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._db_path) as con:
            con.executescript(_SCHEMA)
            con.commit()
        self._task = asyncio.create_task(self._drain())

    def enqueue(self, r: ReqLog, frame_bytes: Optional[bytes] = None) -> None:
        try:
            self._queue.put_nowait((r, frame_bytes))
        except asyncio.QueueFull:
            # Spec §6: drop the OLDEST so the latest debug context survives.
            try:
                dropped = self._queue.get_nowait()
                logger.warning(
                    "reqlog_store: queue full, dropped oldest session=%s",
                    dropped[0].session_id if dropped else "?",
                )
            except asyncio.QueueEmpty:
                pass
            with suppress(asyncio.QueueFull):
                self._queue.put_nowait((r, frame_bytes))

    async def stop(self, deadline_s: float = 2.0) -> None:
        await self._queue.put(None)  # poison pill to wake the drainer
        if self._task is None:
            return
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._task, timeout=deadline_s)

    async def _drain(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            try:
                await asyncio.to_thread(self._write_one, item[0], item[1])
            except Exception:
                logger.exception("reqlog_store: write failed")

    def _write_one(self, r: ReqLog, frame_bytes: Optional[bytes]) -> None:
        # Frame first (so frame_saved_path can be set on the row).
        if frame_bytes is not None and is_anomaly(r):
            r.frame_saved_path = self._save_frame(r.request_id, frame_bytes)
        with sqlite3.connect(self._db_path) as con:
            con.execute(
                """INSERT INTO request_log
                (request_id, received_at, completed_at, duration_ms, lock_wait_ms, source,
                 client_ip, session_id, page_id, seq, payload_bytes, decision, ocr_attempted,
                 gemini_model_used, gemini_attempts, gemini_fallback, outcome, error_stage,
                 error_type, error_detail, result_field_count, result_hash, frame_saved_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    r.request_id, r.received_at, r.completed_at, r.duration_ms, r.lock_wait_ms,
                    r.source, r.client_ip, r.session_id, r.page_id, r.seq, r.payload_bytes,
                    r.decision, int(r.ocr_attempted), r.gemini_model_used, r.gemini_attempts,
                    int(r.gemini_fallback), r.outcome, r.error_stage, r.error_type, r.error_detail,
                    r.result_field_count, r.result_hash, r.frame_saved_path,
                ),
            )
            con.commit()

    def _save_frame(self, request_id: str, data: bytes) -> Optional[str]:
        ext = _detect_ext(data)
        if ext is None:
            return None
        path = self._frame_dir / f"{request_id}{ext}"
        try:
            path.write_bytes(data)
            os.chmod(path, 0o600)
            return str(path)
        except OSError:
            logger.exception("reqlog_store: frame save failed")
            return None


def _detect_ext(data: bytes) -> Optional[str]:
    if not data:
        return None
    if data[:4] == b"%PDF":
        return ".pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    return None
