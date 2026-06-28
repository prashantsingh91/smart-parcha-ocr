"""
THROWAWAY one-shot bench. Not wired to anything. Delete after use.

Measures the render path that B would touch, with NO Gemini calls:
  render #1 = ingest.normalize_frame_to_pdf_bytes  (fitz 2x -> PIL -> PDF)
  render #2 = ocr.preprocess_pdf                   (fitz 2x -> gray -> CLAHE -> PDF)

Also computes SHA-256 of the bytes that WOULD go to Gemini:
  current : preprocess_pdf(normalize(client_pdf))   (double render, live path)
  B-cand  : preprocess_pdf(client_pdf)              (single render)
to prove whether B is byte-neutral.
"""
import hashlib
import io
import statistics
import sys
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest import normalize_frame_to_pdf_bytes  # noqa: E402
from ocr import preprocess_pdf  # noqa: E402

CORPUS = sorted((Path(__file__).resolve().parent.parent / "captured_frames").glob("*.png"))


def png_to_client_pdf_bytes(png_path: Path) -> bytes:
    """Mimic the browser: image -> single-page PDF (PIL), as the WS client sends."""
    img = Image.open(png_path).convert("RGB")
    out = io.BytesIO()
    img.save(out, format="PDF")
    return out.getvalue()


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * p
    f = int(k)
    return xs[f] if f + 1 >= len(xs) else xs[f] + (xs[f + 1] - xs[f]) * (k - f)


def main() -> None:
    import base64

    r1_ms, r2_ms, tot_ms = [], [], []
    identical = 0
    n = 0
    for png in CORPUS:
        try:
            client_pdf = png_to_client_pdf_bytes(png)
        except Exception as e:
            print(f"skip {png.name}: {e}")
            continue
        client_b64 = base64.b64encode(client_pdf).decode("ascii")

        t0 = time.perf_counter()
        r1_pdf = normalize_frame_to_pdf_bytes(client_b64)  # render #1
        t1 = time.perf_counter()
        cur_bytes = preprocess_pdf(r1_pdf)  # render #2 (current -> Gemini)
        t2 = time.perf_counter()

        cand_bytes = preprocess_pdf(client_pdf)  # B candidate: single render -> Gemini

        r1 = (t1 - t0) * 1000
        r2 = (t2 - t1) * 1000
        r1_ms.append(r1)
        r2_ms.append(r2)
        tot_ms.append(r1 + r2)

        if hashlib.sha256(cur_bytes).digest() == hashlib.sha256(cand_bytes).digest():
            identical += 1
        n += 1

    print(f"\nframes measured: {n}\n")
    for name, xs in (("render#1 (B removes)", r1_ms), ("render#2 (kept)", r2_ms), ("total render", tot_ms)):
        print(f"{name:24s}  p50={pct(xs,.5):7.1f}ms  p90={pct(xs,.9):7.1f}ms  max={max(xs):7.1f}ms")
    share = (statistics.mean(r1_ms) / statistics.mean(tot_ms) * 100) if tot_ms else 0
    print(f"\nrender#1 share of render path: {share:.1f}%")
    print(f"bytes-to-Gemini SHA identical (current vs B single-render): {identical}/{n}")
    print("  -> B is provably-neutral ONLY if this is n/n. Otherwise B changes model input.")


def _ts_seconds(name: str) -> float:
    """Parse 20260519T101527_328Z... -> epoch-ish seconds (relative is fine)."""
    import datetime as dt

    d = dt.datetime.strptime(name[:19], "%Y%m%dT%H%M%S_%f")
    return d.timestamp()


def replay_sessions() -> None:
    """Per real session: OLD WS gate (SHA dedup) vs NEW settle gate, real timestamps,
    production .env settings. Counts how many OCR (Gemini) calls each would fire."""
    import base64
    import re
    from collections import defaultdict

    from config import get_settings
    from ingest import (
        frame_hash_from_pdf_b64,
        normalize_frame_to_base64_pdf,
        reset_settle_state,
        reset_ws_ingest_metadata,
        should_ocr_on_settle,
        should_process_ws_ingest,
    )

    s = get_settings()
    thr, stab, mw = s.dhash_threshold, s.stability_frames, s.ocr_max_wait_seconds
    print(f"\nsettings: dhash_threshold={thr} stability_frames={stab} ocr_max_wait_seconds={mw}\n")

    sessions: dict[str, list[Path]] = defaultdict(list)
    for p in CORPUS:
        m = re.search(r"_(OP\d+)\.png$", p.name)
        if m:
            sessions[m.group(1)].append(p)

    tot_old = tot_new = tot_frames = 0
    for sid, paths in sorted(sessions.items(), key=lambda kv: -len(kv[1])):
        paths = sorted(paths)
        if len(paths) < 3:
            continue
        reset_settle_state(sid)
        reset_ws_ingest_metadata(sid)
        old_fire = new_fire = settle_fire = force_fire = 0
        t0 = _ts_seconds(paths[0].name)
        for p in paths:
            try:
                client_pdf = png_to_client_pdf_bytes(p)
            except Exception:
                continue
            client_b64 = base64.b64encode(client_pdf).decode("ascii")
            norm_b64 = normalize_frame_to_base64_pdf(client_b64)
            now = _ts_seconds(p.name) - t0

            if should_process_ws_ingest(sid, client_b64):
                old_fire += 1

            fh = frame_hash_from_pdf_b64(norm_b64)
            before_lt = None
            from ingest import _settle_state
            st = _settle_state.get(sid)
            if st:
                before_lt = st["last_trigger"]
            if should_ocr_on_settle(sid, fh, now=now, threshold=thr, stability=stab, max_wait=mw):
                new_fire += 1
                st = _settle_state.get(sid)
                # classify: forced if it fired exactly at the max_wait boundary
                if before_lt is not None and (now - before_lt) >= mw:
                    force_fire += 1
                else:
                    settle_fire += 1

        n = len(paths)
        tot_old += old_fire
        tot_new += new_fire
        tot_frames += n
        red = (1 - new_fire / old_fire) * 100 if old_fire else 0
        print(
            f"{sid:18s} frames={n:3d}  OLD gate fires={old_fire:3d}  "
            f"NEW fires={new_fire:3d} (settle={settle_fire}, forced={force_fire})  "
            f"reduction={red:5.1f}%"
        )

    red = (1 - tot_new / tot_old) * 100 if tot_old else 0
    print(
        f"\nTOTAL  frames={tot_frames}  OLD Gemini calls={tot_old}  "
        f"NEW Gemini calls={tot_new}  reduction={red:.1f}%"
    )


if __name__ == "__main__":
    main()
    replay_sessions()
