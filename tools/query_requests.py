#!/usr/bin/env python3
"""
Read-only CLI to query the request DB log produced by the request-DB workflow.

Examples:
    tools/query_requests.py --session OP2605200000002
    tools/query_requests.py --outcome error --since 1d
    tools/query_requests.py --outcome error --limit 5 --frames

This script NEVER writes; it just SELECTs and prints rows. Intended for local
debugging only — DO NOT expose over HTTP (the service is unauthenticated).
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


DEFAULT_DB = Path(__file__).resolve().parent.parent / "backend" / "logs" / "requests.db"


def _parse_since(s: str) -> str:
    """Accepts '1h', '30m', '2d', or ISO8601. Returns ISO8601 cutoff in UTC."""
    s = s.strip()
    if s.endswith("d"):
        delta = timedelta(days=int(s[:-1]))
    elif s.endswith("h"):
        delta = timedelta(hours=int(s[:-1]))
    elif s.endswith("m"):
        delta = timedelta(minutes=int(s[:-1]))
    else:
        return s  # assume ISO8601
    return (datetime.now(timezone.utc) - delta).isoformat()


def main() -> int:
    ap = argparse.ArgumentParser(description="Query the request DB log (read-only).")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--session", help="filter by session_id (exact match)")
    ap.add_argument("--outcome", choices=["success", "skipped", "error", "discarded_stale"])
    ap.add_argument("--since", help="cutoff: 30m / 2h / 1d, or ISO8601")
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--frames", action="store_true", help="only rows with a saved failure-frame")
    args = ap.parse_args()

    if not Path(args.db).is_file():
        print(f"DB not found: {args.db}", file=sys.stderr)
        return 1

    where = []
    params: list = []
    if args.session:
        where.append("session_id = ?")
        params.append(args.session)
    if args.outcome:
        where.append("outcome = ?")
        params.append(args.outcome)
    if args.since:
        where.append("received_at >= ?")
        params.append(_parse_since(args.since))
    if args.frames:
        where.append("frame_saved_path IS NOT NULL")

    sql = (
        "SELECT received_at, source, session_id, decision, outcome, gemini_model_used, "
        "       gemini_attempts, gemini_fallback, error_stage, error_type, "
        "       duration_ms, frame_saved_path, request_id "
        "FROM request_log"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY received_at DESC LIMIT ?"
    params.append(args.limit)

    con = sqlite3.connect(args.db)
    try:
        cur = con.execute(sql, params)
        rows = cur.fetchall()
    finally:
        con.close()

    if not rows:
        print("(no rows)")
        return 0

    cols = ["received_at", "source", "session_id", "decision", "outcome", "model",
            "attempts", "fb", "err_stage", "err_type", "ms", "frame", "request_id"]
    print(" | ".join(cols))
    print("-" * 200)
    for row in rows:
        print(" | ".join("" if v is None else str(v) for v in row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
