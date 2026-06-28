"""Before/after demo for the /ingest-frame decouple fix — NO real Gemini.

Mocks the OCR call to sleep OCR_SECONDS (simulating Gemini's 12-46s latency),
then drives the ASGI app in-process and measures:

  1) SYNC  POST /ingest-frame            -> how long the caller is BLOCKED
  2) ASYNC POST /ingest-frame?nowait=1   -> how long the caller is blocked
  3) poll  GET  /state/json              -> when the result actually lands

BEFORE the fix: nowait is ignored, so (2) blocks the full OCR_SECONDS just like
(1) -> this is what makes the gateway time out (500).
AFTER the fix: (2) returns in milliseconds with 202 'processing', and the result
shows up on a later poll -> no timeout.
"""
import asyncio
import base64
import io
import sys
import time
from pathlib import Path

import httpx
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main

OCR_SECONDS = 5.0          # stand-in for real Gemini latency
GATEWAY_TIMEOUT = 3.0      # a typical upstream timeout, for illustration
SENTINEL = "DUMMY-OCR-DONE"


def _slow_phase1(_b64pdf):
    time.sleep(OCR_SECONDS)                      # blocking, like the real call in a thread
    return {"AI": {"parse_error": SENTINEL}}


def _slow_phase2(_b64pdf, _prev):
    time.sleep(OCR_SECONDS)
    return {"AI": {"parse_error": SENTINEL}}


# Patch the names as referenced inside main's namespace.
main.extract_prescription_phase1 = _slow_phase1
main.extract_prescription_phase2 = _slow_phase2


def _png_b64() -> str:
    img = Image.new("RGB", (8, 8), "white")
    buf = io.BytesIO(); img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def main_demo():
    png = _png_b64()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as c:

        def payload(sid):
            return {"frame": png, "session_id": sid, "timestamp": "2026-06-24T00:00:00Z"}

        print(f"(mocked OCR latency = {OCR_SECONDS}s, illustrative gateway timeout = {GATEWAY_TIMEOUT}s)\n")

        # 1) SYNC submit — current behavior, caller waits for OCR
        t0 = time.monotonic()
        r1 = await c.post("/ingest-frame?force=1", json=payload("demo-sync"))
        dt1 = time.monotonic() - t0
        verdict1 = "WOULD TIME OUT -> 500" if dt1 > GATEWAY_TIMEOUT else "ok"
        print(f"1) SYNC  POST /ingest-frame           -> {r1.status_code} {r1.json().get('status'):<10} "
              f"blocked {dt1:5.2f}s   [{verdict1}]")

        # 2) ASYNC submit — should return immediately AFTER the fix
        t0 = time.monotonic()
        r2 = await c.post("/ingest-frame?force=1&nowait=1", json=payload("demo-async"))
        dt2 = time.monotonic() - t0
        verdict2 = "WOULD TIME OUT -> 500" if dt2 > GATEWAY_TIMEOUT else "FAST -> no timeout"
        print(f"2) ASYNC POST /ingest-frame?nowait=1  -> {r2.status_code} {r2.json().get('status'):<10} "
              f"blocked {dt2:5.2f}s   [{verdict2}]")

        # 3) poll for the result to land (only meaningful for the async path)
        t0 = time.monotonic()
        landed = None
        for _ in range(int((OCR_SECONDS + 3) / 0.25)):
            await asyncio.sleep(0.25)
            s = (await c.get("/state/json?session_id=demo-async")).json()
            if s.get("data", {}).get("AI", {}).get("parse_error") == SENTINEL:
                landed = time.monotonic() - t0
                break
        print(f"3) poll  GET  /state/json (async sid) -> result landed after "
              f"{('%.2fs' % landed) if landed else 'NOT WITHIN WINDOW'}")

        print("\nINTERPRETATION:")
        if dt2 > GATEWAY_TIMEOUT:
            print("  nowait still BLOCKS -> fix NOT applied yet (this is the BEFORE state).")
        else:
            print("  nowait returns instantly + result lands via poll -> fix WORKING (AFTER state).")


if __name__ == "__main__":
    asyncio.run(main_demo())
