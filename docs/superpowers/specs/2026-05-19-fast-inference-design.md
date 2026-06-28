# Fast Inference Without Compromising Accuracy — Design Spec

**Date:** 2026-05-19
**Owner:** prashant.singh@poctservices.com
**Status:** Draft — pending approval

---

## 1. Goal

Reduce OCR inference latency for the SmartParcha/RxLens prescription pipeline
**without changing what the model outputs**.

Two latency targets, ranked:

1. **(Primary) End-to-end live-transcript responsiveness** — time from a frame
   being drawn to the extracted fields appearing for the doctor.
2. **(Secondary) Single-call OCR latency** — time for one frame → Gemini → parsed
   fields.

## 2. Hard accuracy guardrail

**Only provably-neutral changes.** A change qualifies only if it *cannot* alter
the model's output:

- No model swap.
- No prompt trimming or reordering.
- No image resolution / DPI / colour change.
- No change to what bytes Gemini receives for a given decision to call it.

Any change that *could* move output is out of scope, regardless of speed gain.

Session merge/replace state logic (`state.py`) is **out of scope**.

## 3. Approaches (locked order: B → C → A)

### B — Single-pass image pipeline (eliminate the double render) — **REJECTED 2026-05-19**

**Outcome (measured, 50 real frames, `backend/bench/replay_once.py`):**
B is **disqualified**. bytes-to-Gemini SHA identical current-vs-single-render =
**0/50** — removing render #1 changes the model input on every frame (render
#1's 2× upsample feeds render #2's CLAHE), violating the no-resampling
guardrail. Also not worth it: render #1 = 169.5 ms p50 (13.9% of a 1235.9 ms
render path), and the whole render path is ~1.2 s of a 6–24 s request. Pivot to
C, where the provably-neutral, multi-second win is.

Original B writeup retained below for the record.



**Problem.** Today a frame is rendered by PyMuPDF (`fitz`) **twice**: once in
`ingest.normalize_frame_to_pdf_bytes` (render #1) and again in
`ocr.preprocess_pdf` (render #2 @ `Matrix(2,2)` + grayscale + auto-invert +
CLAHE + re-encode PDF). Two full raster passes per frame are pure latency.

**Change.** Collapse to a single render pass that produces the **exact same
final PDF bytes** that Gemini receives today.

**Neutrality proof (the binding gate).** The bytes sent to Gemini after the
change must be **SHA-256 identical** to the bytes sent before, for every frame
in the corpus. If any frame differs, B is rejected. Asserting at the *input*
layer is required because Gemini is nondeterministic — identical output cannot
be asserted against the live API, so a field-level output diff is a sanity
check only, never the gate; identical input bytes is the only sound proof of
neutrality.

### C — Stability debounce gate (stop re-OCRing a settling page)

**Problem.** Logs show ~2,400 OCR calls largely re-processing the *same*
prescription as the doctor keeps writing. Each redundant call is full Gemini
latency and a hallucination risk.

**What "stability" means.** *The drawing has stopped changing meaningfully* —
the doctor paused a stroke — **not** that two frames are byte-identical:

- Byte/SHA equality is useless here: while writing, consecutive frames always
  differ by a few pixels. The current SHA-exact dedup only catches a fully idle
  canvas.
- So we use **perceptual similarity via dHash** (the existing
  `imagehash.dhash` in `ingest.py`). For each new frame, compute its perceptual
  hash and the Hamming distance to the recent frame(s).

```
new frame → dHash it
  ├─ distance vs previous  >  DHASH_THRESHOLD → "still writing": reset counter, no OCR
  └─ distance vs previous  ≤  DHASH_THRESHOLD → "settled-ish": counter += 1
        └─ counter ≥ STABILITY_FRAMES → OCR the LATEST frame, reset counter
```

- We OCR the **latest** frame (fullest version of the page when writing paused)
  → maximal context, also mitigates the half-written-context problem.
- **Continuous-writing guard:** if `T_max` seconds elapse with no trigger, force
  one OCR so the live transcript still updates. `T_max` is the only new knob;
  `DHASH_THRESHOLD` (=8) and `STABILITY_FRAMES` (=3) already exist in `.env`.

**Neutrality.** dHash only decides *which* frame is sent and *when* — it never
alters what Gemini outputs for the frame it processes. Proof: the frame the gate
selects is the same settled frame the old code would eventually have OCR'd, and
the transcript still updates within `T_max`.

This reactivates the currently-DEAD dHash/stability logic in
`ingest.should_trigger_ocr`.

### A — Pipeline/concurrency of the per-call path

**Problem.** A process-wide `asyncio` OCR lock serializes all OCR work; render
and Gemini call are sequential within a call.

**Change.** Overlap provably-independent stages (e.g. render of frame N+1 while
Gemini processes frame N) and/or narrow the global lock scope, **without**
changing per-frame inputs or outputs. Exact scope finalized after B and C land
and are measured. Any concurrency change must keep the bytes-to-Gemini and the
per-frame decision identical.

## 4. Measurement & acceptance gates (one-shot, throwaway)

Deliberately **not perpetual**. No permanent instrumentation, no WS timing log,
no dashboard. One manual before/after, then the scaffolding is deleted.

- **Script:** `backend/bench/replay_once.py` — replays the existing
  `backend/captured_frames/` corpus (real prod PNGs + `manifest.json`). Never
  touches the request path, the running service, or prod logs.
- **Run twice manually:** once on old code, once on new code.
- **Prints one table:**

| Metric | Source | Gate |
|---|---|---|
| Render stage ms (fitz #1+#2) p50/p90 | harness timer | B: must drop |
| Gemini call ms p50/p90 | harness timer | informational |
| Total single-call ms p50/p90/max | harness | B/A: must drop |
| Gemini calls per settling prescription | `smartparcha.requests` count/session | C: must drop |
| **SHA-256 bytes-to-Gemini, old vs new** | harness | **B/C/A: 100% identical or REJECT (binding gate)** |
| Field-level JSON diff vs baseline | harness | sanity only — non-zero is expected from Gemini nondeterminism even with identical input; investigate only if large/systematic, never an auto-reject |

- Before/after numbers are pasted into the PR as evidence; then
  `backend/bench/` is **deleted**.
- Live-path (`/ws/live`) improvement is *inferred* from the single-call
  render-time drop (B) + the Gemini-call-count drop (C) — no code left behind.

## 5. Out of scope

- Model selection, prompt content, image resolution.
- `state.py` merge/replace logic.
- PHI-in-logs / auth exposure (separate security concern, tracked elsewhere).
- Any perpetual metrics/observability.

## 6. Open items

- Exact scope of A — decided after B + C measured.
- Default value for `T_max` (continuous-writing liveness force).
