"""
App-lifespan helper for the request-DB workflow.

Owns the singleton `RequestLogStore` and a background periodic pruner task.
Wired into the FastAPI lifespan in main.py.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Optional

from reqlog_pruner import prune_store
from reqlog_store import RequestLogStore

logger = logging.getLogger(__name__)

_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60

_store: Optional[RequestLogStore] = None
_prune_task: Optional[asyncio.Task] = None
_prune_cfg: Optional[dict] = None


def get_store() -> Optional[RequestLogStore]:
    return _store


async def start_request_logging(
    *,
    enabled: bool,
    db_path: str,
    frame_dir: str,
    queue_max: int,
    rows_days: int,
    frames_days: int,
) -> None:
    global _store, _prune_task, _prune_cfg
    if not enabled:
        return
    _store = RequestLogStore(db_path=db_path, frame_dir=frame_dir, queue_max=queue_max)
    await _store.start()
    _prune_cfg = {
        "db_path": db_path,
        "frame_dir": frame_dir,
        "rows_days": rows_days,
        "frames_days": frames_days,
    }
    # Prune once on startup, then on the periodic schedule.
    _safe_prune()
    _prune_task = asyncio.create_task(_prune_loop())


async def stop_request_logging() -> None:
    global _store, _prune_task, _prune_cfg
    if _prune_task is not None:
        _prune_task.cancel()
        with suppress(asyncio.CancelledError):
            await _prune_task
        _prune_task = None
    if _store is not None:
        await _store.stop(deadline_s=2.0)
        _store = None
    _prune_cfg = None


def _safe_prune() -> None:
    if _prune_cfg is None:
        return
    try:
        counts = prune_store(
            _prune_cfg["db_path"],
            _prune_cfg["frame_dir"],
            rows_days=_prune_cfg["rows_days"],
            frames_days=_prune_cfg["frames_days"],
        )
        if counts["rows_deleted"] or counts["frames_deleted"]:
            logger.info("reqlog prune: rows=%d frames=%d", counts["rows_deleted"], counts["frames_deleted"])
    except Exception:
        logger.exception("reqlog prune failed")


async def _prune_loop() -> None:
    try:
        while True:
            await asyncio.sleep(_PRUNE_INTERVAL_SECONDS)
            await asyncio.to_thread(_safe_prune)
    except asyncio.CancelledError:
        raise
