"""
RxLens — Real-time handwriting OCR for prescriptions.
POST /ingest-frame: accept base64 image/PDF, normalize to PDF, then Gemini OCR.
POST /ocr/prescription/extract-from-url: fetch JPG/PNG/PDF by URL, OCR, return hospital + tests.
GET /state: SSE stream of prescription state updates.
"""
import io
import asyncio
import json
import logging
import time
from contextlib import suppress
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Request/response logging -> local file (see lifespan). Large base64 fields are replaced with lengths only.
request_file_logger = logging.getLogger("smartparcha.requests")
_LOG_BODY_MAX_CHARS = 16000

from fastapi import FastAPI, Request
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.responses import Response

from config import get_settings
from frame_capture import record_frame_capture_async
from ingest import (
    frame_hash_from_pdf_b64,
    get_frame_hash_from_pil,
    normalize_frame_to_base64_pdf,
    normalize_frame_to_pdf_bytes,
    pdf_b64_to_pil_for_hash,
    reset_http_ingest_metadata,
    reset_session_metadata,
    reset_settle_state,
    reset_ws_ingest_metadata,
    should_ocr_on_settle,
    should_process_http_ingest,
    should_trigger_ocr,
    structured_perceptually_changed,
)
from ocr import extract_prescription_phase1, extract_prescription_phase2
from state import (
    CONSULTATION_FIELDS,
    begin_ocr_job,
    clear_session_state,
    finish_ocr_job,
    get_control,
    get_state,
    resume_ocr,
    set_state_phase1,
    set_state_phase2,
    should_apply_ocr_result,
    stop_ocr,
)
from prescription_url_extract import (
    ImageUrlExtractRequest,
    extract_prescription_from_image_url,
)
from reqlog import ReqLog, is_anomaly
from reqlog_helpers import (
    _classify_gemini_error,
    _count_populated,
    _emit_req_log,
    _hash_extraction,
)
from reqlog_lifespan import get_store, start_request_logging, stop_request_logging

# SSE subscribers: session_id -> queue
_sse_queues: dict[str, asyncio.Queue] = {}

# Bound concurrent Gemini OCR calls process-wide. This was a single asyncio.Lock that
# serialized ALL OCR; combined with a timeout-less Gemini call, one hung call held the
# lock forever and froze every session. A semaphore lets `ocr_max_concurrency` calls run
# in parallel, so one slow/stuck call (which now also times out) can't block other visits.
_ocr_semaphore: asyncio.Semaphore | None = None


def _get_ocr_semaphore() -> asyncio.Semaphore:
    global _ocr_semaphore
    if _ocr_semaphore is None:
        _ocr_semaphore = asyncio.Semaphore(get_settings().ocr_max_concurrency)
    return _ocr_semaphore


def _broadcast_state(session_id: str, state: dict[str, Any]) -> None:
    q = _sse_queues.get(session_id)
    if q:
        try:
            q.put_nowait(state)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except Exception:
                return
            try:
                q.put_nowait(state)
            except Exception:
                return


def _configure_request_file_logging() -> Path:
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "requests.log"
    if not request_file_logger.handlers:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        request_file_logger.addHandler(fh)
        request_file_logger.setLevel(logging.INFO)
        request_file_logger.propagate = False
    logger.info("HTTP request log: %s", log_path)
    return log_path


def _redact_large_json(obj: Any) -> Any:
    """Shorten huge base64 strings in nested dict/list for logging."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, str) and k in ("frame", "data_base64") and len(v) > 120:
                out[k] = f"<base64 chars={len(v)}>"
            elif isinstance(v, dict):
                out[k] = _redact_large_json(v)
            elif isinstance(v, list):
                out[k] = _redact_large_json(v)
            else:
                out[k] = v
        return out
    if isinstance(obj, list):
        return [_redact_large_json(x) for x in obj]
    return obj


def _summarize_http_body(raw: bytes, content_type: str | None) -> str:
    if not raw:
        return "-"
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in ("application/pdf",) or "octet-stream" in ct:
        return f"<binary ct={ct or '?'} bytes={len(raw)}>"
    if ct == "application/json" or raw[:1] in (b"{", b"["):
        try:
            text = raw.decode("utf-8")
            parsed = json.loads(text)
            out = json.dumps(_redact_large_json(parsed), ensure_ascii=False)
            if len(out) > _LOG_BODY_MAX_CHARS:
                return out[:_LOG_BODY_MAX_CHARS] + f"...<truncated chars={len(out)}>"
            return out
        except Exception:
            pass
    text = raw.decode("utf-8", errors="replace")
    if len(text) > _LOG_BODY_MAX_CHARS:
        return text[:_LOG_BODY_MAX_CHARS] + f"...<truncated bytes={len(raw)}>"
    return text


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    _configure_request_file_logging()
    # Request-DB debug log: off-path; never blocks/breaks live requests.
    await start_request_logging(
        enabled=settings.request_log_enabled,
        db_path=settings.request_log_db_path,
        frame_dir=settings.request_frame_dir,
        queue_max=settings.request_log_queue_max,
        rows_days=settings.request_log_retention_days,
        frames_days=settings.request_frame_retention_days,
    )
    yield
    await stop_request_logging()
    _sse_queues.clear()


app = FastAPI(title="RxLens", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _log_http_request_response(request: Request, call_next):
    req_ct = request.headers.get("content-type")
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        req_bytes = await request.body()

        async def receive():
            return {"type": "http.request", "body": req_bytes, "more_body": False}

        request = Request(request.scope, receive)
        req_body_log = _summarize_http_body(req_bytes, req_ct)
    else:
        req_body_log = "-"

    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000
    client = request.client.host if request.client else "-"
    path_qs = request.url.path
    if request.url.query:
        path_qs = f"{path_qs}?{request.url.query}"
    resp_ct_full = response.headers.get("content-type") or "-"
    resp_ct = resp_ct_full.split(";", 1)[0].strip() if resp_ct_full else "-"

    if "text/event-stream" in resp_ct_full:
        resp_body_log = "<event-stream not buffered>"
    else:
        chunks: list[bytes] = []
        async for part in response.body_iterator:
            chunks.append(part)
        resp_bytes = b"".join(chunks)
        resp_body_log = _summarize_http_body(resp_bytes, resp_ct_full)
        response = Response(
            content=resp_bytes,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.media_type,
            background=getattr(response, "background", None),
        )

    request_file_logger.info(
        "%s | %s %s -> %s | %s | %.0fms\n  request_body: %s\n  response_body: %s",
        client,
        request.method,
        path_qs,
        response.status_code,
        resp_ct,
        elapsed_ms,
        req_body_log,
        resp_body_log,
    )
    return response


class IngestFrameRequest(BaseModel):
    frame: str  # base64 image OR base64 PDF (will be normalized to single-page PDF)
    session_id: str
    timestamp: str  # ISO8601


class SessionRequest(BaseModel):
    session_id: str


class EndConsultationPage(BaseModel):
    page_id: str = "1"
    data_base64: str
    mime: str = "image/png"  # "image/png" | "application/pdf"


class EndConsultationRequest(BaseModel):
    session_id: str
    pages: list[EndConsultationPage]  # at least one; order preserved


@app.get("/health")
def health():
    """Quick liveness check."""
    try:
        s = get_settings()
        return {"status": "ok", "model": s.gemini_model, "key_set": bool(s.gemini_api_key)}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@app.post("/ocr/prescription/extract-from-url")
async def extract_prescription_from_url(body: ImageUrlExtractRequest):
    """Delegates to prescription_url_extract (URL fetch → normalize → phase-1 OCR)."""
    r = ReqLog(source="http:/ocr/extract-from-url", payload_bytes=len(str(body.image_url)))
    r.set_decision("processed")
    r.mark_ocr_attempted()
    try:
        result = await extract_prescription_from_image_url(
            str(body.image_url),
            get_ocr_lock=_get_ocr_semaphore,
        )
        if isinstance(result, dict) and result.get("success") is False:
            # The helper returns {success: False, message: ...} on any failure
            # (fetch/decode/normalize/gemini). We can't tell which stage without
            # parsing the message; settle for stage='gemini' as the catch-all.
            msg = str(result.get("message") or "")
            r.set_error(stage="gemini", type_=_classify_gemini_error(Exception(msg)), detail=msg)
        else:
            # Success path: result has hospital_name + tests list
            r.set_result(
                field_count=(1 if result.get("hospital_name") else 0) + len(result.get("tests") or []),
                result_hash=_hash_extraction(result),
            )
        return result
    except Exception as e:
        r.set_error(stage="gemini", type_=_classify_gemini_error(e), detail=str(e))
        raise
    finally:
        _emit_req_log(r)  # frame bytes not available here (helper fetches internally)


async def _run_http_ocr(session_id, base64_pdf, revision, r, raw_frame_b64, use_merge):
    """Run one OCR job under the global lock, apply state, finalize the job, and
    emit the request log. Owns finish_ocr_job + reqlog emission for this job, so
    it is safe to await inline (sync mode) or run as a background task (nowait)."""
    try:
        r.mark_ocr_attempted()
        async with _get_ocr_semaphore():
            if use_merge:
                previous = get_state(session_id)
                previous_json = json.dumps(previous, ensure_ascii=False)
                extraction = await asyncio.to_thread(
                    extract_prescription_phase2, base64_pdf, previous_json
                )
                state = set_state_phase2(session_id, extraction)
            else:
                extraction = await asyncio.to_thread(extract_prescription_phase1, base64_pdf)
                state = set_state_phase1(session_id, extraction)
        if not should_apply_ocr_result(session_id, revision):
            r.mark_discarded_stale()
            return {"success": True, "status": "cancelled", "control": get_control(session_id), "data": get_state(session_id)}
        r.set_result(field_count=_count_populated(state), result_hash=_hash_extraction(extraction))
        _broadcast_state(session_id, state)
        return {"success": True, "status": "processed", "data": state, "control": get_control(session_id)}
    except Exception as e:
        r.set_error(stage="gemini", type_=_classify_gemini_error(e), detail=str(e))
        logger.exception("OCR failed")
        return {"success": False, "status": "error", "message": str(e), "data": get_state(session_id), "control": get_control(session_id)}
    finally:
        finish_ocr_job(session_id, revision)
        _emit_req_log(r, raw_frame_b64=raw_frame_b64)


@app.post("/ingest-frame")
async def ingest_frame(request: Request, body: IngestFrameRequest, force: int = 0, nowait: int = 0):
    """
    Accept a canvas frame and run OCR.

    Default (nowait=0): SYNCHRONOUS — waits for OCR and returns the extracted
    fields in `data` (legacy behavior used by the in-browser frontend).

    nowait=1: DECOUPLED — kicks OCR off in the background and returns 202
    'processing' immediately. The caller reads the result from GET /state/json
    (poll) or GET /state (SSE). Use this for the gateway so it never blocks on
    Gemini and never hits an upstream timeout (the 500).

    Without force=1, frames whose raw base64 matches both of the last two
    submissions are skipped (SHA-256 dedup before normalization).
    """
    session_id = body.session_id
    r = ReqLog(
        source="http:/ingest-frame",
        session_id=session_id,
        client_ip=request.client.host if request.client else None,
        payload_bytes=len(body.frame or ""),
    )

    # --- Early dedup on raw base64 (before expensive normalization) ---
    if not force and not should_process_http_ingest(session_id, body.frame):
        r.set_decision("deduped")
        _emit_req_log(r, raw_frame_b64=body.frame)
        return {
            "success": True, "status": "skipped", "reason": "unchanged_vs_previous_two",
            "control": get_control(session_id), "data": get_state(session_id),
        }

    try:
        base64_pdf = normalize_frame_to_base64_pdf(body.frame)
    except Exception as e:
        r.set_error(stage="normalize", type_=type(e).__name__, detail=str(e))
        _emit_req_log(r, raw_frame_b64=body.frame)
        return {"success": False, "message": f"invalid_frame: {e}", "data": get_state(session_id), "control": get_control(session_id)}

    try:
        await record_frame_capture_async(body.frame, session_id, request.url.scheme)
    except Exception as e:
        r.set_error(stage="capture", type_=type(e).__name__, detail=str(e))
        logger.exception("frame_capture failed (ingest-frame)")

    allowed, reason, revision = begin_ocr_job(session_id)
    if not allowed:
        # Job already running. Do NOT call finish_ocr_job here — doing so would
        # release the in-flight job's single-flight gate and let frames queue up
        # behind the global OCR lock (the latency/queueing bug).
        r.set_decision("blocked")
        _emit_req_log(r, raw_frame_b64=body.frame)
        return {"success": True, "status": reason, "control": get_control(session_id), "data": get_state(session_id)}

    r.set_decision("processed")
    use_merge = getattr(get_settings(), "use_merge_state", False)

    if nowait:
        # Decoupled: run OCR in the background and return immediately. The spawned
        # task owns finish_ocr_job + reqlog emission via _run_http_ocr's finally.
        asyncio.create_task(_run_http_ocr(session_id, base64_pdf, revision, r, body.frame, use_merge))
        return JSONResponse(
            status_code=202,
            content={"success": True, "status": "processing", "session_id": session_id,
                     "control": get_control(session_id)},
        )

    # Synchronous (legacy): run inline and return the extracted fields.
    return await _run_http_ocr(session_id, base64_pdf, revision, r, body.frame, use_merge)


@app.get("/state")
async def state_stream(request: Request, session_id: str):
    """SSE stream of prescription state. Connect with EventSource."""
    async def event_generator():
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        _sse_queues[session_id] = queue
        # Send current state immediately
        current = get_state(session_id)
        yield {"data": json.dumps(current)}
        try:
            while await request.is_disconnected() is False:
                try:
                    state = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield {"data": json.dumps(state)}
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": ""}
        finally:
            _sse_queues.pop(session_id, None)

    return EventSourceResponse(event_generator())


@app.get("/state/json")
def state_json(session_id: str):
    """One-shot JSON state (e.g. for polling)."""
    return {"success": True, "data": get_state(session_id)}


@app.get("/control")
def control_state(session_id: str):
    """One-shot OCR control state for a session."""
    return get_control(session_id)


@app.post("/frame/pdf")
async def frame_to_pdf(body: IngestFrameRequest):
    """
    Convert an uploaded frame (base64 image OR base64 PDF) into a single-page PDF.
    Returns application/pdf bytes (useful for download/forwarding).
    """
    try:
        pdf_bytes = normalize_frame_to_pdf_bytes(body.frame)
    except Exception as e:
        return {"status": "error", "detail": f"invalid_frame: {e}"}

    filename = f"{body.session_id or 'frame'}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.websocket("/ws/live")
async def ws_live(ws: WebSocket):
    """
    Live mode over WebSocket.

    Client sends:
      - {"type":"page_start","page_id":"1"}
      - {"type":"frame","page_id":"1","seq":123,"mime":"image/png|application/pdf", "data_base64":"..."}
      - {"type":"clear"}

    Server sends:
      - {"type":"init","control":{...},"structured_state":{...}}
      - {"type":"frame_ack","page_id":"1","seq_ack":123,"control":{...}}
      - {"type":"fields_update","structured_state":{...},"control":{...}}
      - {"type":"error","detail":"...","scope":"..."}
    """
    session_id = ws.query_params.get("session_id")
    if not session_id:
        await ws.close(code=1008)
        return

    await ws.accept()
    settings = get_settings()
    interval_s = int(getattr(settings, "live_structured_interval_seconds", 5))

    current_page_id = "1"
    latest_pdf_by_page: dict[str, str] = {}
    last_structured_dhash = None  # dHash of the last frame the loop actually OCR'd
    stop_event = asyncio.Event()

    async def _send(payload: dict[str, Any]) -> None:
        try:
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            stop_event.set()

    async def _structured_loop() -> None:
        nonlocal last_structured_dhash
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(1, interval_s))
                break
            except asyncio.TimeoutError:
                pass

            pdf_b64 = latest_pdf_by_page.get(current_page_id)
            if not pdf_b64:
                continue

            r = ReqLog(
                source="ws:structured_loop",
                session_id=session_id,
                page_id=current_page_id,
                client_ip=(ws.client.host if ws.client else None),
                payload_bytes=len(pdf_b64),
            )
            revision = None
            try:
                # Perceptual (dHash) dedup: skip OCR unless the page has
                # meaningfully changed since the last extraction. A SHA-256 of
                # the raw bytes never matched on live camera frames (sensor
                # noise differs every frame), so the loop re-OCR'd unchanged
                # pages on every tick. Hash render is off the event loop.
                curr_dhash = await asyncio.to_thread(frame_hash_from_pdf_b64, pdf_b64)
                if not structured_perceptually_changed(
                    last_structured_dhash, curr_dhash, settings.dhash_threshold
                ):
                    r.set_decision("deduped")
                    continue
                allowed, reason, revision = begin_ocr_job(session_id)
                if not allowed:
                    r.set_decision("blocked")
                    continue
                r.set_decision("processed")
                r.mark_ocr_attempted()
                async with _get_ocr_semaphore():
                    previous = get_state(session_id)
                    ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
                    is_empty = not any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
                    if is_empty:
                        extraction = await asyncio.to_thread(
                            extract_prescription_phase1, pdf_b64
                        )
                        structured_state = set_state_phase1(session_id, extraction)
                    else:
                        previous_json = json.dumps(previous, ensure_ascii=False)
                        extraction = await asyncio.to_thread(
                            extract_prescription_phase2, pdf_b64, previous_json
                        )
                        structured_state = set_state_phase2(session_id, extraction)
                if not should_apply_ocr_result(session_id, revision):
                    r.mark_discarded_stale()
                    continue
                r.set_result(field_count=_count_populated(structured_state),
                             result_hash=_hash_extraction(extraction))
                last_structured_dhash = curr_dhash
                _broadcast_state(session_id, structured_state)
                await _send(
                    {
                        "type": "fields_update",
                        "structured_state": structured_state,
                        "control": get_control(session_id),
                    }
                )
            except Exception as e:
                r.set_error(stage="gemini", type_=_classify_gemini_error(e), detail=str(e))
                logger.exception("Structured extraction failed")
                await _send({"type": "error", "scope": "structured", "detail": str(e)})
            finally:
                if revision is not None:
                    finish_ocr_job(session_id, revision)
                _emit_req_log(r, raw_frame_b64=pdf_b64)

    structured_task = asyncio.create_task(_structured_loop())

    async def _run_ocr_for_live(page_id: str, pdf_b64: str, revision: int,
                                req_log: "ReqLog | None" = None,
                                raw_frame_b64: "str | None" = None) -> None:
        try:
            async with _get_ocr_semaphore():
                previous = get_state(session_id)
                ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
                is_empty = not any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
                if is_empty:
                    extraction = await asyncio.to_thread(extract_prescription_phase1, pdf_b64)
                    structured_state = set_state_phase1(session_id, extraction)
                else:
                    previous_json = json.dumps(previous, ensure_ascii=False)
                    extraction = await asyncio.to_thread(
                        extract_prescription_phase2, pdf_b64, previous_json
                    )
                    structured_state = set_state_phase2(session_id, extraction)
            if not should_apply_ocr_result(session_id, revision):
                if req_log is not None:
                    req_log.mark_discarded_stale()
                return
            if req_log is not None:
                req_log.set_result(field_count=_count_populated(structured_state),
                                   result_hash=_hash_extraction(extraction))
            _broadcast_state(session_id, structured_state)
            await _send(
                {
                    "type": "fields_update",
                    "structured_state": structured_state,
                    "control": get_control(session_id),
                    "page_id": page_id,
                }
            )
        except Exception as e:
            if req_log is not None:
                req_log.set_error(stage="gemini", type_=_classify_gemini_error(e), detail=str(e))
            logger.exception("Structured extraction failed")
            await _send({"type": "error", "scope": "structured", "detail": str(e)})
        finally:
            finish_ocr_job(session_id, revision)
            if req_log is not None:
                _emit_req_log(req_log, raw_frame_b64=raw_frame_b64)

    await _send(
        {
            "type": "init",
            "control": get_control(session_id),
            "structured_state": get_state(session_id),
            "page_id": current_page_id,
            "structured_interval_seconds": interval_s,
        }
    )

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                await _send({"type": "error", "scope": "protocol", "detail": "invalid_json"})
                continue

            mtype = msg.get("type")
            if mtype == "page_start":
                page_id = str(msg.get("page_id") or "1")
                current_page_id = page_id
                await _send({"type": "page_ack", "page_id": current_page_id})
                continue

            if mtype == "clear":
                clear_session_state(session_id)
                reset_session_metadata(session_id)
                reset_http_ingest_metadata(session_id)
                reset_ws_ingest_metadata(session_id)
                reset_settle_state(session_id)
                for pid in list(latest_pdf_by_page.keys()):
                    reset_session_metadata(f"{session_id}:{pid}")
                    reset_ws_ingest_metadata(f"{session_id}:{pid}")
                    reset_settle_state(f"{session_id}:{pid}")
                latest_pdf_by_page.clear()
                last_structured_dhash = None
                await _send(
                    {
                        "type": "cleared",
                        "control": get_control(session_id),
                        "structured_state": get_state(session_id),
                    }
                )
                continue

            if mtype != "frame":
                await _send({"type": "error", "scope": "protocol", "detail": "unknown_type"})
                continue

            page_id = str(msg.get("page_id") or current_page_id)
            seq = msg.get("seq")
            data_b64 = msg.get("data_base64")
            if not data_b64:
                await _send({"type": "error", "scope": "protocol", "detail": "missing_data_base64"})
                continue

            r = ReqLog(
                source="ws:/ws/live:frame",
                session_id=session_id,
                page_id=page_id,
                seq=seq if isinstance(seq, int) else None,
                client_ip=(ws.client.host if ws.client else None),
                payload_bytes=len(data_b64 or ""),
            )

            try:
                base64_pdf = normalize_frame_to_base64_pdf(data_b64)
            except Exception as e:
                r.set_error(stage="normalize", type_=type(e).__name__, detail=str(e))
                _emit_req_log(r, raw_frame_b64=data_b64)
                await _send({"type": "error", "scope": "frame", "detail": f"invalid_frame: {e}"})
                continue

            try:
                ws_scheme = ws.scope.get("scheme") or "ws"
                await record_frame_capture_async(data_b64, session_id, ws_scheme)
            except Exception as e:
                r.set_error(stage="capture", type_=type(e).__name__, detail=str(e))
                logger.exception("frame_capture failed (websocket)")

            latest_pdf_by_page[page_id] = base64_pdf
            meta_session_id = f"{session_id}:{page_id}"
            triggered = False

            # C settle-gate: OCR only once the page perceptually settles (or a
            # max_wait liveness force), instead of on nearly every frame. This
            # changes WHICH/WHEN frame is sent, never the bytes Gemini receives
            # for a given call -> accuracy-neutral. Hash render is off-loop.
            frame_hash = await asyncio.to_thread(frame_hash_from_pdf_b64, base64_pdf)
            settled = should_ocr_on_settle(
                meta_session_id,
                frame_hash,
                now=time.monotonic(),
                threshold=settings.dhash_threshold,
                stability=settings.stability_frames,
                max_wait=settings.ocr_max_wait_seconds,
            )
            if settled:
                allowed, _reason, revision = begin_ocr_job(session_id)
                if allowed:
                    triggered = True
                    r.set_decision("processed")
                    r.mark_ocr_attempted()
                    # Async task owns the ReqLog from here; it finalizes + emits.
                    asyncio.create_task(
                        _run_ocr_for_live(page_id, base64_pdf, revision,
                                          req_log=r, raw_frame_b64=data_b64)
                    )
                else:
                    r.set_decision("blocked")
                    _emit_req_log(r, raw_frame_b64=data_b64)
            else:
                r.set_decision("settle_skipped")
                _emit_req_log(r)  # not anomalous -> no frame saved
            await _send(
                {
                    "type": "frame_ack",
                    "page_id": page_id,
                    "seq_ack": seq,
                    "control": get_control(session_id),
                    "triggered": triggered,
                }
            )
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        structured_task.cancel()
        with suppress(asyncio.CancelledError):
            await structured_task


@app.post("/control/stop")
def control_stop(body: SessionRequest):
    """Pause OCR and invalidate any in-flight OCR result."""
    control = stop_ocr(body.session_id)
    return {"status": "stopped", "control": control}


@app.post("/control/resume")
def control_resume(body: SessionRequest):
    """Resume OCR ingestion for the session."""
    control = resume_ocr(body.session_id)
    return {"status": "watching", "control": control}


@app.post("/control/clear")
def control_clear(body: SessionRequest):
    """
    Clear all displayed output and cancel any in-flight OCR result.
    Also resets frame-diff metadata so the next OCR starts fresh.
    """
    clear_session_state(body.session_id)
    reset_session_metadata(body.session_id)
    reset_http_ingest_metadata(body.session_id)
    structured_state = get_state(body.session_id)
    _broadcast_state(body.session_id, structured_state)
    return {
        "status": "cleared",
        "control": get_control(body.session_id),
        "state": structured_state,
    }


@app.post("/consultations/end")
async def end_consultation(body: EndConsultationRequest):
    """
    End consultation: send final page(s) as PDF/image. Server runs OCR on all pages
    in order, merges into session state, and returns the filled consultation fields.
    Use this after the doctor clicks "End consultation" with the final canvas/page(s).
    """
    if not body.pages:
        return {"success": False, "message": "pages_required"}
    session_id = body.session_id
    # One ReqLog covers the whole multi-page call (it's a single user-facing request).
    first_page_b64 = body.pages[0].data_base64 if body.pages else None
    r = ReqLog(
        source="http:/consultations/end",
        session_id=session_id,
        payload_bytes=sum(len(p.data_base64 or "") for p in body.pages),
    )
    r.set_decision("processed")
    r.mark_ocr_attempted()
    try:
        async with _get_ocr_semaphore():
            for i, page in enumerate(body.pages):
                base64_pdf = normalize_frame_to_base64_pdf(page.data_base64)
                previous = get_state(session_id)
                is_first = i == 0
                ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
                has_any = any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
                if is_first and not has_any:
                    extraction = await asyncio.to_thread(
                        extract_prescription_phase1, base64_pdf
                    )
                    set_state_phase1(session_id, extraction)
                else:
                    previous_json = json.dumps(previous, ensure_ascii=False)
                    extraction = await asyncio.to_thread(
                        extract_prescription_phase2, base64_pdf, previous_json
                    )
                    set_state_phase2(session_id, extraction)
        final_state = get_state(session_id)
        r.set_result(field_count=_count_populated(final_state), result_hash=_hash_extraction(final_state))
        _broadcast_state(session_id, final_state)
        return {"success": True, "data": final_state}
    except Exception as e:
        r.set_error(stage="gemini", type_=_classify_gemini_error(e), detail=str(e))
        logger.exception("End consultation extraction failed")
        return {"success": False, "message": str(e), "data": get_state(session_id)}
    finally:
        _emit_req_log(r, raw_frame_b64=first_page_b64)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8010, reload=True)
