"""
RxLens — Real-time handwriting OCR for prescriptions.
POST /ingest-frame: accept base64 image/PDF, normalize to PDF, then Gemini OCR.
GET /state: SSE stream of prescription state updates.
"""
import io
import asyncio
import json
import logging
from contextlib import suppress
from contextlib import asynccontextmanager
from typing import Any

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from fastapi import FastAPI, Request
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from config import get_settings
from ingest import (
    get_frame_hash_from_pil,
    normalize_frame_to_base64_pdf,
    normalize_frame_to_pdf_bytes,
    pdf_b64_to_pil_for_hash,
    reset_session_metadata,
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings()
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


@app.post("/ingest-frame")
async def ingest_frame(body: IngestFrameRequest, force: int = 0):
    """
    Accept a canvas frame. Run dHash + stability buffer; when stable, run OCR
    and update prescription state. State updates are streamed via GET /state.
    Query param force=1 skips the stability check and always runs OCR (useful for curl/testing).
    """
    session_id = body.session_id
    try:
        base64_pdf = normalize_frame_to_base64_pdf(body.frame)
    except Exception as e:
        return {"success": False, "message": f"invalid_frame: {e}", "data": get_state(session_id), "control": get_control(session_id)}

    allowed, reason, revision = begin_ocr_job(session_id)
    if not allowed:
        state = get_state(session_id)
        return {"success": True, "status": reason, "control": get_control(session_id), "data": state}

    try:
        if not force and not should_trigger_ocr(session_id, base64_pdf):
            return {
                "success": True,
                "status": "skipped",
                "reason": "unchanged_vs_previous_two_or_unstable",
                "control": get_control(session_id),
                "data": get_state(session_id),
            }

        settings = get_settings()
        use_merge = getattr(settings, "use_merge_state", False)

        if use_merge:
            previous = get_state(session_id)
            previous_json = json.dumps(previous, ensure_ascii=False)
            extraction = extract_prescription_phase2(base64_pdf, previous_json)
            state = set_state_phase2(session_id, extraction)
        else:
            extraction = extract_prescription_phase1(base64_pdf)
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
                    previous = get_state(session_id)
                    ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
                    is_empty = not any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
                    if is_empty:
                        extraction = extract_prescription_phase1(pdf_b64)
                        structured_state = set_state_phase1(session_id, extraction)
                    else:
                        previous_json = json.dumps(previous, ensure_ascii=False)
                        extraction = extract_prescription_phase2(pdf_b64, previous_json)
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
            previous = get_state(session_id)
            ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
            is_empty = not any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
            if is_empty:
                extraction = extract_prescription_phase1(pdf_b64)
                structured_state = set_state_phase1(session_id, extraction)
            else:
                previous_json = json.dumps(previous, ensure_ascii=False)
                extraction = extract_prescription_phase2(pdf_b64, previous_json)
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
        for i, page in enumerate(body.pages):
            base64_pdf = normalize_frame_to_base64_pdf(page.data_base64)
            previous = get_state(session_id)
            is_first = i == 0
            ai_prev = previous.get("AI") if isinstance(previous.get("AI"), dict) else {}
            has_any = any((ai_prev.get(f) or "").strip() for f in CONSULTATION_FIELDS)
            if is_first and not has_any:
                extraction = extract_prescription_phase1(base64_pdf)
                set_state_phase1(session_id, extraction)
            else:
                previous_json = json.dumps(previous, ensure_ascii=False)
                extraction = extract_prescription_phase2(base64_pdf, previous_json)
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
