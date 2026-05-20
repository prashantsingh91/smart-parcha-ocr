# Request DB Logging — Design Spec

**Date:** 2026-05-20
**Owner:** prashant.singh@poctservices.com
**Status:** Draft — pending user review

---

## 1. Goal

Capture **what happened to every OCR-bearing request**, from arrival to
response, with enough structure to answer "where did this request die?" as a
one-row SQL query — instead of grepping `requests.log` and `journalctl` by
hand. Replace the *implicit, scattered* debugging trail (HTTP file log + journald
warnings + frame-capture ring + in-memory state) with one queryable store.

Concrete motivator: today's session `OP2605200000002` hit Gemini's monthly
spending cap → every model 429'd → no result returned. Diagnosing it required
correlating four sources by hand. This workflow would surface it as one row:
`outcome=error, error_stage=gemini, error_type=429, gemini_attempts=3,
gemini_fallback=true, frame_saved=true`.

## 2. Non-goals (explicit out-of-scope)

- Dashboards or network query APIs (CLI-only access).
- Fixing the unauthenticated/internet-exposed gap on the service (separate concern).
- Analytics aggregation, alerting, multi-instance/distributed storage.
- Replacing `requests.log` or `journalctl` (those keep running unchanged).
- Replacing or modifying the existing 50-frame `captured_frames/` ring.

## 3. Scope of "request"

One row per **OCR opportunity**:

- `http:/ingest-frame` — one row per HTTP request.
- `http:/consultations/end` — one row per HTTP request.
- `http:/ocr/extract-from-url` — one row per HTTP request.
- `ws:/ws/live:frame` — one row per inbound frame (the per-frame trigger).
- `ws:structured_loop` — one row per 5-second loop tick that ran.

Pure reads and control (`/health`, `/state`, `/state/json`, `/control*`) and WS
control messages (`page_start`, `clear`) are **out** — they don't generate OCR
work and would just be noise for debugging.

## 4. Stores

Two age-pruned stores, both local, neither ring-bounded:

### 4.1 `logs/requests.db` — SQLite, WAL mode

Single table `request_log`, one row per request. Columns:

| column | type | notes |
|---|---|---|
| `id` | INTEGER PK | autoinc |
| `request_id` | TEXT | uuid4; the WS frame handler creates the `ReqLog` and passes the SAME object into its spawned async `_run_ocr_for_live` task so both sides write to one row |
| `received_at` | TEXT | ISO8601 UTC |
| `completed_at` | TEXT | ISO8601 UTC |
| `duration_ms` | INTEGER | end-to-end |
| `lock_wait_ms` | INTEGER | time waiting for `_get_global_ocr_lock` (latency signal) |
| `source` | TEXT | one of: `http:/ingest-frame`, `http:/consultations/end`, `http:/ocr/extract-from-url`, `ws:/ws/live:frame`, `ws:structured_loop` |
| `client_ip` | TEXT | from request (HTTP) or WS scope; null where N/A |
| `session_id` | TEXT | indexed |
| `page_id` | TEXT | WS only; null otherwise |
| `seq` | INTEGER | WS frame seq; null otherwise |
| `payload_bytes` | INTEGER | size of the incoming frame/body |
| `decision` | TEXT | gate verdict: `processed | deduped | settle_skipped | settle_forced | blocked` |
| `ocr_attempted` | INTEGER (0/1) | whether Gemini was actually called |
| `gemini_model_used` | TEXT | the model that returned a usable response; null on full failure |
| `gemini_attempts` | INTEGER | how many models were tried |
| `gemini_fallback` | INTEGER (0/1) | primary model failed and a fallback won |
| `outcome` | TEXT | `success | skipped | error | discarded_stale`. Mapping: `decision in {deduped, settle_skipped, blocked}` → `skipped` (Gemini never called); `decision in {processed, settle_forced}` → one of `success`/`error`/`discarded_stale` depending on what happened next. |
| `error_stage` | TEXT | `validation | decode | normalize | capture | preprocess | gemini | parse | state`; null if `outcome=success` |
| `error_type` | TEXT | short token: `429`, `504`, `JSONDecodeError`, `invalid_base64`, ... |
| `error_detail` | TEXT | first 500 chars of the exception message; base64-scrubbed via existing `_redact_large_json`-style helper before storing |
| `result_field_count` | INTEGER | populated AI/visitpad field count (non-PHI summary) |
| `result_hash` | TEXT | `sha256(json.dumps(extraction, sort_keys=True, ensure_ascii=False))`; lets you spot output churn between calls without storing content |
| `frame_saved_path` | TEXT | relative path under `logs/request_frames/` if saved; null otherwise |
| `schema_version` | INTEGER | starts at 1; for future migrations |

Indexes: `(received_at)`, `(session_id, received_at)`, `(outcome, received_at)`.

### 4.2 `logs/request_frames/<request_id>.<ext>` — failure-frame store

Only written when the row is **anomalous** (see §5). The exact bytes received
(pre-normalisation, base64-decoded). Independent of `captured_frames/`. Filename
is the row's `request_id`; extension is `.pdf`, `.png`, or `.jpg` from the
detected magic. Pruned by age, not by count.

## 5. Anomaly = save the frame when

Any of:

- `outcome = error` (any stage)
- `gemini_fallback = 1` (primary model failed; fallback won)
- `outcome = discarded_stale` (revision moved before the result could apply)
- `decision = blocked` (`begin_ocr_job` denied — OCR stopped/already processing)

Normal successful requests → metadata only, **no image** persisted.
Anomaly set is constant in v1 (configurable later if it churns).

## 6. Write path (zero impact on the request)

```
       ┌─────────── request flow (HTTP handler / WS frame / structured tick) ──────────┐
       │                                                                                │
   ReqLog()       …mutated at decision points (dedup/settle/begin_ocr_job/gemini/…)
       │                                                                                │
       └── reqlog.finish() ── enqueue ──▶ asyncio.Queue ──▶ background drainer task ──▶ SQLite + frame file
```

- `ReqLog` is a small request-scoped dataclass created at entry, mutated at the
  stage boundaries, and `.finish()`'d once at the end.
- `.finish()` only **enqueues** onto an in-memory `asyncio.Queue`. It does **no I/O**.
- A single background drainer task batch-inserts rows and writes failure-frames.
- Every DB/IO operation in the drainer is wrapped: failures are logged to
  journald and dropped silently. The drainer **must not** be able to surface an
  exception to the request path.
- If the queue is full (cap: 10_000), the oldest item is dropped and a counter
  is logged. Better to lose a debug row than to back-pressure live OCR.
- On shutdown: the drainer flushes the queue (best-effort, bounded by a 2 s deadline).

### 6.1 Instrumentation points (minimal, focused)

`ReqLog` is passed via `request.state.req_log` (HTTP) or as a local per-frame
variable (WS). The decision points that touch it:

| Point | What it sets |
|---|---|
| entry (HTTP middleware / WS frame receive / loop tick) | `request_id`, `received_at`, `source`, `client_ip`, `session_id`, `page_id`, `seq`, `payload_bytes` |
| body validation | `error_stage=validation, error_type` on fail |
| base64 decode | `error_stage=decode` on fail |
| `should_process_*_ingest` / settle-gate | `decision` in {`deduped`, `settle_skipped`, `settle_forced`, `processed`} |
| `normalize_frame_to_pdf_bytes` | `error_stage=normalize` on fail |
| `frame_capture` | `error_stage=capture` on fail (non-fatal today) |
| `begin_ocr_job` | `decision=blocked` if denied |
| acquire `_get_global_ocr_lock` | `lock_wait_ms` (timer around the acquire) |
| `preprocess_pdf` | `error_stage=preprocess` on fail |
| `_call_gemini` (per attempt) | increment `gemini_attempts`; on success set `gemini_model_used`, `gemini_fallback`; on each model failure note `error_type` |
| `_parse_json_response` | `error_stage=parse` on fail |
| `set_state_phaseX` | `error_stage=state` on fail |
| `should_apply_ocr_result` | `outcome=discarded_stale` if false |
| finalize | `completed_at`, `duration_ms`, `outcome`, `result_field_count`, `result_hash`; classify anomaly → write frame if needed; `.finish()` |

## 7. Retention

Settings (added to `Settings`):

| setting | default | meaning |
|---|---|---|
| `request_log_enabled` | `true` | master kill-switch |
| `request_log_retention_days` | **14** | DB rows older than this are deleted |
| `request_frame_retention_days` | **7** | failure-frame files older than this are deleted |
| `request_log_db_path` | `logs/requests.db` | overridable for tests |
| `request_frame_dir` | `logs/request_frames` | overridable for tests |
| `request_log_queue_max` | `10000` | back-pressure cap |

A prune job runs on app startup and every 24 h thereafter. PHI on failure
frames is the reason that retention is shorter than DB row retention.

## 8. Access & security

- **No network endpoint.** The service is unauthenticated and internet-exposed
  (a known separate gap); adding a queryable PHI-adjacent endpoint would widen
  the attack surface and is explicitly out of scope.
- Reads via `sqlite3` CLI or a small read-only script `tools/query_requests.py`
  (filters by `session_id`, time window, `outcome`; prints rows; never serves
  HTTP).
- `logs/requests.db` and `logs/request_frames/` are `.gitignore`d; default file
  permissions are 0600 (owner-only).
- Failure-frames are PHI: short retention, local-only, no copy off-box.

## 9. Testing (TDD)

All unit-testable without Gemini, without network, without a running server:

- `ReqLog` state machine — each decision point sets the right field; `.finish()`
  computes `duration_ms`, classifies anomaly correctly for every combination in
  §5.
- Anomaly classifier — pure function; one test per anomaly condition + one for
  the normal-success path.
- Queue drainer — feed a temp `:memory:` (or `tmp_path`) SQLite, push N
  `ReqLog`s through a real asyncio loop, assert rows materialise with correct
  columns; assert DB error in drainer does NOT raise to caller.
- Frame writer — anomaly with bytes → file at expected path with correct
  extension by magic; non-anomaly → no file written.
- Pruner — seed rows/files at varied timestamps; assert only the right ones
  deleted; idempotent.
- Queue overflow — assert oldest-drop behaviour and counter increment when cap
  exceeded.
- Shutdown flush — pending items written within the deadline.

Integration check (manual, one-off after wiring): start the dev server, hit
`/ingest-frame` with a tiny payload, observe one row appears with sensible
fields. Then knock the API key invalid to force an error and observe the
failure-frame on disk.

## 10. Migration / rollout

- Additive: nothing in the request path's success path semantics changes.
- `request_log_enabled=false` returns the system to today's behaviour exactly.
- No schema migration framework in v1 (single-table, `schema_version` column
  reserved for the future). v1 ships with `CREATE TABLE IF NOT EXISTS`.

## 11. Acceptance gates (before this is considered done)

- All unit tests pass; full suite stays green.
- Manual smoke: a normal `/ingest-frame` round-trip yields one
  `outcome=success` row in `< 5 ms` measurable in `duration_ms`-distribution
  (the row writes happen off-path; the request itself is not slowed).
- An induced Gemini failure yields one `outcome=error, error_stage=gemini` row
  **with** the frame file on disk.
- A duplicate frame yields `decision=deduped, ocr_attempted=0` with no frame
  saved.
- Setting `request_log_enabled=false` makes no rows appear and no files appear,
  and the smoke run still works.

## 12. Open items

- v1 hard-codes the anomaly set; if it churns in practice we'll add a config knob.
- `tools/query_requests.py` interface (flags) is a small follow-up after the
  store is in place.
