"""
RxLens — Real-time handwriting OCR for prescriptions.
POST /ingest-frame: accept base64 image/PDF, normalize to PDF, then Gemini OCR.
POST /ocr/prescription/extract-from-url: fetch JPG/PNG/PDF by URL, OCR, return hospital + tests.
GET /state: SSE stream of prescription state updates.
"""
import base64
import io
import asyncio
import ipaddress
import json
import logging
import socket
import time
from contextlib import suppress
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Request/response logging -> local file (see lifespan). Large base64 fields are replaced with lengths only.
request_file_logger = logging.getLogger("smartparcha.requests")
_LOG_BODY_MAX_CHARS = 16000

from fastapi import FastAPI, Request
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import httpx
from pydantic import BaseModel, HttpUrl
from sse_starlette.sse import EventSourceResponse
from starlette.responses import Response

from config import get_settings
from frame_capture import record_frame_capture_async
from ingest import (
    get_frame_hash_from_pil,
    normalize_frame_to_base64_pdf,
    normalize_frame_to_pdf_bytes,
    pdf_b64_to_pil_for_hash,
    reset_http_ingest_metadata,
    reset_session_metadata,
    should_process_http_ingest,
    should_trigger_ocr,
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

# SSE subscribers: session_id -> queue
_sse_queues: dict[str, asyncio.Queue] = {}

# One Gemini OCR at a time process-wide; extra requests wait (FIFO) instead of running in parallel.
_global_ocr_lock: asyncio.Lock | None = None


def _get_global_ocr_lock() -> asyncio.Lock:
    global _global_ocr_lock
    if _global_ocr_lock is None:
        _global_ocr_lock = asyncio.Lock()
    return _global_ocr_lock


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


MAX_IMAGE_URL_BYTES = 15 * 1024 * 1024


def _assert_jpg_png_or_pdf(raw: bytes) -> None:
    """JPG/JPEG, PNG, or PDF only (multi-page PDF uses first page downstream)."""
    if len(raw) < 12:
        raise ValueError("file_empty_or_too_short")
    if raw[:4] == b"%PDF":
        return
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return
    if raw[:3] == b"\xff\xd8\xff":
        return
    raise ValueError("unsupported_file_type: expected JPG, PNG, or PDF")


def _assert_fetchable_public_url(url: str) -> None:
    """http(s) only; block loopback/private/resolved IPs (basic SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("url_must_be_http_or_https")
    host = parsed.hostname
    if not host:
        raise ValueError("url_missing_host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError(f"cannot_resolve_host: {e}") from e
    for item in infos:
        ip_str = item[4][0]
        with suppress(ValueError):
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ValueError("url_host_not_allowed")


def _hospital_from_extraction(extraction: dict[str, Any]) -> str:
    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else {}
    presc = visitpad.get("prescription") if isinstance(visitpad.get("prescription"), dict) else {}
    h = (presc.get("hospitalName") or "").strip()
    if h:
        return h
    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else {}
    return (ai.get("hospital_name") or "").strip()


def _tests_from_extraction(extraction: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else {}
    presc = visitpad.get("prescription") if isinstance(visitpad.get("prescription"), dict) else {}
    rows = presc.get("testsRequired")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            t = (row.get("test") or row.get("name") or "").strip()
            if t and t not in seen:
                seen.add(t)
                ordered.append(t)
    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else {}
    raw = (ai.get("tests_required") or "").strip()
    if raw:
        for part in raw.split(","):
            p = part.strip()
            if p and p not in seen:
                seen.add(p)
                ordered.append(p)
    return ordered


async def _fetch_url_bytes(url: str) -> bytes:
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_IMAGE_URL_BYTES:
                    raise ValueError("image_too_large")
                chunks.append(chunk)
            return b"".join(chunks)


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings()
    _configure_request_file_logging()
    yield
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


class ImageUrlExtractRequest(BaseModel):
    image_url: HttpUrl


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
    """
    Download a prescription file from a public URL (JPG, PNG, or PDF), run OCR once,
    and return hospital name and lab tests. Multi-page PDFs use page 1 only.
    """
    url = str(body.image_url)
    try:
        await asyncio.to_thread(_assert_fetchable_public_url, url)
    except ValueError as e:
        return {"success": False, "message": str(e), "hospital_name": "", "tests": []}
    try:
        raw = await _fetch_url_bytes(url)
    except httpx.HTTPStatusError as e:
        return {
            "success": False,
            "message": f"fetch_failed_http_{e.response.status_code}",
            "hospital_name": "",
            "tests": [],
        }
    except (httpx.RequestError, ValueError) as e:
        return {"success": False, "message": str(e), "hospital_name": "", "tests": []}
    try:
        await asyncio.to_thread(_assert_jpg_png_or_pdf, raw)
    except ValueError as e:
        return {"success": False, "message": str(e), "hospital_name": "", "tests": []}
    b64 = base64.b64encode(raw).decode("ascii")
    try:
        base64_pdf = await asyncio.to_thread(normalize_frame_to_base64_pdf, b64)
    except Exception as e:
        return {
            "success": False,
            "message": f"invalid_image: {e}",
            "hospital_name": "",
            "tests": [],
        }
    try:
        async with _get_global_ocr_lock():
            extraction = await asyncio.to_thread(extract_prescription_phase1, base64_pdf)
    except Exception as e:
        logger.exception("extract_prescription_from_url OCR failed")
        return {"success": False, "message": str(e), "hospital_name": "", "tests": []}
    return {
        "success": True,
        "hospital_name": _hospital_from_extraction(extraction),
        "tests": _tests_from_extraction(extraction),
    }


@app.post("/ingest-frame")
async def ingest_frame(request: Request, body: IngestFrameRequest, force: int = 0):
    """
    Accept a canvas frame. Without force=1, HTTP clients skip OCR when the raw
    frame base64 matches both of the last two submissions (SHA-256). force=1
    bypasses that check entirely. Dedup runs BEFORE normalization to avoid
    wasted CPU on duplicate frames.
    """
    session_id = body.session_id

    # --- Early dedup on raw base64 (before expensive normalization) ---
    if not force and not should_process_http_ingest(session_id, body.frame):
        return {
            "success": True,
            "status": "skipped",
            "reason": "unchanged_vs_previous_two",
            "control": get_control(session_id),
            "data": get_state(session_id),
        }

    try:
        base64_pdf = normalize_frame_to_base64_pdf(body.frame)
    except Exception as e:
        return {"success": False, "message": f"invalid_frame: {e}", "data": get_state(session_id), "control": get_control(session_id)}

    try:
        await record_frame_capture_async(body.frame, session_id, request.url.scheme)
    except Exception:
        logger.exception("frame_capture failed (ingest-frame)")

    allowed, reason, revision = begin_ocr_job(session_id)
    if not allowed:
        state = get_state(session_id)
        return {"success": True, "status": reason, "control": get_control(session_id), "data": state}

    try:

        settings = get_settings()
        use_merge = getattr(settings, "use_merge_state", False)

        async with _get_global_ocr_lock():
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
            return {"success": True, "status": "cancelled", "control": get_control(session_id), "data": get_state(session_id)}
        _broadcast_state(session_id, state)
        return {"success": True, "status": "processed", "data": state, "control": get_control(session_id)}
    except Exception as e:
        logger.exception("OCR failed")
        return {"success": False, "status": "error", "message": str(e), "data": get_state(session_id), "control": get_control(session_id)}
    finally:
        finish_ocr_job(session_id, revision)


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
    last_structured_hash: str | None = None
    stop_event = asyncio.Event()

    async def _send(payload: dict[str, Any]) -> None:
        try:
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            stop_event.set()

    async def _structured_loop() -> None:
        nonlocal last_structured_hash
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(1, interval_s))
                break
            except asyncio.TimeoutError:
                pass

            pdf_b64 = latest_pdf_by_page.get(current_page_id)
            if not pdf_b64:
                continue

            try:
                img = pdf_b64_to_pil_for_hash(pdf_b64)
                h = str(get_frame_hash_from_pil(img))
                if h == last_structured_hash:
                    continue
                allowed, reason, revision = begin_ocr_job(session_id)
                if not allowed:
                    continue
                try:
                    async with _get_global_ocr_lock():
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
                        continue
                    last_structured_hash = h
                    _broadcast_state(session_id, structured_state)
                    await _send(
                        {
                            "type": "fields_update",
                            "structured_state": structured_state,
                            "control": get_control(session_id),
                        }
                    )
                finally:
                    finish_ocr_job(session_id, revision)
            except Exception as e:
                logger.exception("Structured extraction failed")
                await _send({"type": "error", "scope": "structured", "detail": str(e)})

    structured_task = asyncio.create_task(_structured_loop())

    async def _run_ocr_for_live(page_id: str, pdf_b64: str, revision: int) -> None:
        try:
            async with _get_global_ocr_lock():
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
                return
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
            logger.exception("Structured extraction failed")
            await _send({"type": "error", "scope": "structured", "detail": str(e)})
        finally:
            finish_ocr_job(session_id, revision)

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
                for pid in list(latest_pdf_by_page.keys()):
                    reset_session_metadata(f"{session_id}:{pid}")
                latest_pdf_by_page.clear()
                last_structured_hash = None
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

            try:
                base64_pdf = normalize_frame_to_base64_pdf(data_b64)
            except Exception as e:
                await _send({"type": "error", "scope": "frame", "detail": f"invalid_frame: {e}"})
                continue

            try:
                ws_scheme = ws.scope.get("scheme") or "ws"
                await record_frame_capture_async(data_b64, session_id, ws_scheme)
            except Exception:
                logger.exception("frame_capture failed (websocket)")

            latest_pdf_by_page[page_id] = base64_pdf
            meta_session_id = f"{session_id}:{page_id}"
            triggered = False
            if should_trigger_ocr(meta_session_id, base64_pdf):
                allowed, _reason, revision = begin_ocr_job(session_id)
                if allowed:
                    triggered = True
                    asyncio.create_task(_run_ocr_for_live(page_id, base64_pdf, revision))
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
    try:
        async with _get_global_ocr_lock():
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
        _broadcast_state(session_id, final_state)
        return {"success": True, "data": final_state}
    except Exception as e:
        logger.exception("End consultation extraction failed")
        return {"success": False, "message": str(e), "data": get_state(session_id)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8010, reload=True)
