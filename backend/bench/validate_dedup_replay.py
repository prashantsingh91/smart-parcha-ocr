"""Validate the structured-loop dedup fix on REAL old captured frames.

Two parts:

  A) SEQUENCE REPLAY — run a real captured session through OLD (sha256) and
     NEW (dHash) dedup, print per-frame dHash distances, and assert the dedup
     INVARIANTS hold on real data (new never fires more than old; every skip is
     perceptually within threshold of the last fire; every fire is the first or
     differs > threshold).

  B) BUG REPRODUCTION — the on-disk captures are mostly byte-identical, but the
     runtime bug was byte-DISTINCT, perceptually-SAME frames (live camera sensor
     noise). Reproduce that exactly: take ONE real old frame, emit K byte-distinct
     noisy copies (imperceptible noise) + one genuinely different real frame.
     OLD sha256 fires on every noisy copy (the bug); NEW dHash fires ~twice.

Neither part calls Gemini — both exercise only the gating decision the fix changed.
"""
import base64
import hashlib
import io
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import get_settings
from ingest import (
    normalize_frame_to_base64_pdf,
    frame_hash_from_pdf_b64,
    structured_perceptually_changed,
)

FRAME_DIR = ROOT / "captured_frames"
THRESHOLD = get_settings().dhash_threshold


def _png_to_pdf_b64(png_bytes: bytes) -> str:
    return normalize_frame_to_base64_pdf(base64.b64encode(png_bytes).decode("ascii"))


def _old_sha_fires(pdfs):
    fires, last = 0, None
    for pdf in pdfs:
        h = hashlib.sha256(pdf.encode("ascii")).hexdigest()
        if h != last:
            fires += 1
            last = h
    return fires


def _new_dhash_run(pdfs):
    """Return (fires, fire_indices, hashes) under the new perceptual dedup."""
    fires, last_dh, idx = 0, None, []
    hashes = [frame_hash_from_pdf_b64(p) for p in pdfs]
    for i, dh in enumerate(hashes):
        if structured_perceptually_changed(last_dh, dh, THRESHOLD):
            fires += 1
            idx.append(i)
            last_dh = dh
    return fires, idx, hashes


def part_a_sequence_replay(pat: str) -> None:
    frames = sorted(
        f for f in FRAME_DIR.glob("*.png") if f.stat().st_size > 0 and pat in f.name
    )
    print(f"\n=== A) SEQUENCE REPLAY  session={pat or '(all)'}  threshold={THRESHOLD} ===")
    if not frames:
        print("  (no frames matched)"); return

    pdfs = []
    for f in frames:
        try:
            pdfs.append(_png_to_pdf_b64(f.read_bytes()))
        except Exception as e:
            print(f"  skip unreadable {f.name}: {e}")
    n = len(pdfs)

    old = _old_sha_fires(pdfs)
    new, fire_idx, hashes = _new_dhash_run(pdfs)

    # consecutive dHash distances (real frame-to-frame visual change)
    dists = [hashes[i] - hashes[i - 1] for i in range(1, n)]
    print(f"  frames={n}  OLD sha256 fires={old}  NEW dHash fires={new}")
    print(f"  consecutive dHash distances: {dists}")
    print(f"  NEW fires at indices: {fire_idx}")

    # INVARIANTS that must hold on any real sequence:
    assert new <= old, "perceptual dedup fired MORE than exact dedup — impossible"
    assert new >= 1, "dedup suppressed everything — would never OCR"
    fired = set(fire_idx)
    for i in range(n):
        if i == 0:
            continue
        last_fire = max(j for j in fire_idx if j <= i)
        d = hashes[i] - hashes[last_fire] if last_fire != i else 0
        if i in fired and last_fire == i:
            prev_fire = max((j for j in fire_idx if j < i), default=None)
            if prev_fire is not None:
                assert hashes[i] - hashes[prev_fire] > THRESHOLD, \
                    f"frame {i} fired but is within threshold of last fire {prev_fire}"
        elif i not in fired:
            assert d <= THRESHOLD, \
                f"frame {i} skipped but differs {d} > {THRESHOLD} from last fire {last_fire}"
    print("  INVARIANTS OK (fires only on >threshold change; skips are within threshold)")


def part_b_bug_reproduction(pat: str, k: int = 12) -> None:
    """Reproduce the runtime condition: byte-distinct, perceptually-identical frames."""
    base = next(
        (f for f in sorted(FRAME_DIR.glob("*.png"))
         if f.stat().st_size > 0 and pat in f.name), None
    )
    others = [f for f in sorted(FRAME_DIR.glob("*.png"))
              if f.stat().st_size > 0 and pat in f.name and f != base]
    print(f"\n=== B) BUG REPRODUCTION  base={base.name if base else None}  k={k} ===")
    if base is None:
        print("  (no base frame)"); return

    from PIL import ImageDraw
    img = np.asarray(Image.open(io.BytesIO(base.read_bytes())).convert("RGB"), dtype=np.int16)
    h, w = img.shape[:2]

    # K byte-distinct copies with imperceptible noise (simulate camera sensor).
    seq_pngs = []
    rng = np.random.default_rng(0)
    for _ in range(k):
        noisy = np.clip(img + rng.integers(-2, 3, img.shape), 0, 255).astype(np.uint8)
        buf = io.BytesIO(); Image.fromarray(noisy).save(buf, format="PNG")
        seq_pngs.append(buf.getvalue())

    # Then a GENUINELY changed page: same base with simulated new ink (bands of
    # black across the page) -> a real visual change that must cross threshold.
    changed = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8)).copy()
    d = ImageDraw.Draw(changed)
    for yb in range(int(h * 0.2), int(h * 0.8), max(1, h // 12)):
        d.rectangle([int(w * 0.1), yb, int(w * 0.9), yb + max(2, h // 60)], fill="black")
    cbuf = io.BytesIO(); changed.save(cbuf, format="PNG")
    seq_pngs.append(cbuf.getvalue())

    pdfs = [_png_to_pdf_b64(p) for p in seq_pngs]
    old = _old_sha_fires(pdfs)
    new, fire_idx, hashes = _new_dhash_run(pdfs)
    dists = [hashes[i] - hashes[0] for i in range(len(hashes))]

    print(f"  sequence: {k} noisy copies of the SAME page + 1 simulated-new-ink page")
    print(f"  dHash distance of each frame vs frame 0: {dists}")
    print(f"  OLD sha256 fires = {old}   <- the bug: re-OCRs identical page every tick")
    print(f"  NEW dHash  fires = {new} at {fire_idx}   <- fix: 1 for the page + 1 for the real change")

    assert old >= k, f"expected sha256 to fire on each byte-distinct copy, got {old}"
    assert new == 2, f"expected dHash to collapse noise to 1 + fire once on change = 2, got {new}"
    assert (len(pdfs) - 1) in set(fire_idx), "the genuinely-changed page did NOT fire"
    assert dists[-1] > THRESHOLD, f"changed page dHash dist {dists[-1]} not > threshold {THRESHOLD}"
    print("  REPRODUCTION OK (exact dedup over-fires; perceptual dedup collapses noise, keeps real change)")


def main() -> int:
    pat = sys.argv[1] if len(sys.argv) > 1 else "OP2605010000004"
    part_a_sequence_replay(pat)
    part_b_bug_reproduction(pat)
    print("\nVALIDATION PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
