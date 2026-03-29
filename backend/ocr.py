"""Preprocess frame and run Gemini OCR. Returns structured JSON."""
import base64
import io
import json
import logging
import re
from typing import Any

import cv2
import numpy as np
import google.generativeai as genai
from PIL import Image

from config import get_settings
from state import CONSULTATION_FIELDS

logger = logging.getLogger(__name__)

CONSULTATION_JSON_SHAPE = "{\n  " + ",\n  ".join(
    f'"{k}": ""' for k in CONSULTATION_FIELDS
) + "\n}"

# Fallback chain if primary model fails
FALLBACK_MODELS = ("gemini-2.5-flash-lite", "gemini-2.5-pro")

_EXTRACTION_RULES = """
Formatting (all fields):
- Each JSON value is a single string. If multiple distinct items apply to a field (several medicines, tests, diagnoses, complaints, referrals, etc.), join them with ", " (comma + space). No bullet lists or line breaks inside values.

Medications (and previous_medications when relevant):
- For every prescribed drug, capture name plus dose and schedule whenever visible (handwriting or print), e.g. "Paracetamol 500 mg TDS", "Amoxicillin-clavulanate 625 mg twice daily".
- Dosage may appear as drawings near the drug: circles, rings, ticks, underlines, tallies, or arrows. Treat these as dosage/frequency cues: infer a plain-language regimen when reasonable and note uncertainty, e.g. "once daily (inferred from single circle beside name)"; if you cannot infer, describe the mark literally, e.g. "Ibuprofen — two circles drawn next to name".
- Use standard/generic or common brand names only when you are confident the text refers to a real pharmaceutical. If the name is unclear, non-standard, or unlikely to be a real drug, transcribe exactly as written and suffix " [unverified]" for human review. Do not invent drugs or doses not supported by the page.

Other clinical lists (tests_required, imaging_required, diagnosis, chief_complaints, vaccines_required, etc.):
- Same rule: multiple items → one comma-separated string.

Use "" only when the field is absent or unreadable. Do not hallucinate content.
"""


def _pdf_bytes_to_pil_rgb(pdf_bytes: bytes) -> Image.Image:
    """Render PDF page 1 to a PIL RGB image."""
    try:
        import fitz  # type: ignore
    except Exception as e:  # pragma: no cover
        raise RuntimeError(
            "PDF processing requires PyMuPDF. Install it with: pip install PyMuPDF"
        ) from e

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if doc.page_count < 1:
            raise ValueError("PDF has no pages.")
        page = doc.load_page(0)
        mat = fitz.Matrix(2, 2)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    finally:
        doc.close()


def _pil_to_pdf_bytes(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.convert("RGB").save(out, format="PDF")
    return out.getvalue()


def preprocess_pdf(pdf_bytes: bytes) -> bytes:
    """Render PDF -> grayscale+CLAHE -> re-encode as single-page PDF bytes."""
    img = _pdf_bytes_to_pil_rgb(pdf_bytes)
    arr = cv2.cvtColor(__pillow_to_cv(img), cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(arr)
    enhanced_pil = Image.fromarray(enhanced).convert("RGB")
    return _pil_to_pdf_bytes(enhanced_pil)


def __pillow_to_cv(pil_img: Image.Image) -> np.ndarray:
    return np.array(pil_img)


def _call_gemini(model_name: str, pdf_bytes: bytes, prompt: str, api_key: str) -> str:
    """Call Gemini with PDF + prompt. Returns response text or raises with clear error."""
    genai.configure(api_key=api_key)
    safety_off = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    ]
    model = genai.GenerativeModel(model_name)
    response = model.generate_content(
        [
            {"inline_data": {"mime_type": "application/pdf", "data": pdf_bytes}},
            prompt,
        ],
        safety_settings=safety_off,
    )
    if not response.candidates:
        msg = "No response from Gemini (empty candidates)."
        if getattr(response, "prompt_feedback", None):
            msg += f" Prompt feedback: {response.prompt_feedback}"
        raise RuntimeError(msg)
    try:
        text = response.text or ""
    except Exception as e:
        raise RuntimeError(f"Gemini blocked response: {e}") from e
    text = text.strip()
    if not text:
        raise RuntimeError("Gemini returned empty text.")
    return text


def extract_prescription_phase1(base64_pdf: str) -> dict[str, Any]:
    """
    Phase 1: No prior state. Ask Gemini for consultation form fields (OCR + context).
    Returns dict with consultation field keys and string values; leave blank if not found.
    """
    settings = get_settings()
    pdf_bytes = base64.b64decode(base64_pdf)
    processed_pdf = preprocess_pdf(pdf_bytes)

    prompt = """You are an OCR system for doctor's handwritten consultation notes.
Look at the image and extract structured information into these exact fields.
Use empty string "" for any field not present or not readable.
Return ONLY valid JSON, no markdown, no code blocks, no explanation.

JSON shape (all values are strings; use "" if not found):
""" + CONSULTATION_JSON_SHAPE + """

Field meanings: Chief Complaints, Medical History, Diagnosis, Medications, Tests Required,
Imaging Required, Vaccines Required, Women's Health, Chronic Illness & Lifestyle,
Previous Medications, Previous Medical Procedure, Allergy Details, Family History,
Advice, Next Visit in, Refer to Doctor, Refer to Hospital.
""" + _EXTRACTION_RULES + """

Return nothing but this JSON."""

    models_to_try = [settings.gemini_model] + [m for m in FALLBACK_MODELS if m != settings.gemini_model]
    last_error = None
    for model_name in models_to_try:
        try:
            text = _call_gemini(model_name, processed_pdf, prompt, settings.gemini_api_key)
            if text:
                return _parse_json_response(text)
        except Exception as e:
            last_error = e
            logger.warning("Gemini %s failed: %s", model_name, e)
            continue
    if last_error:
        raise last_error
    return _parse_json_response("")


def _parse_json_response(text: str) -> dict[str, Any]:
    """Strip markdown code fences if present and parse JSON."""
    text = text.strip()
    for pattern in (r"```(?:json)?\s*([\s\S]*?)\s*```", r"^([\s\S]*)$"):
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            raw = m.group(1).strip()
            try:
                return _normalize_consultation_extraction(json.loads(raw))
            except json.JSONDecodeError:
                continue
    try:
        return _normalize_consultation_extraction(json.loads(text))
    except json.JSONDecodeError:
        out = {f: "" for f in CONSULTATION_FIELDS}
        out["parse_error"] = text[:500]
        return out


def _normalize_consultation_extraction(parsed: dict[str, Any]) -> dict[str, Any]:
    """Ensure only CONSULTATION_FIELDS exist with string values (for phase1/phase2)."""
    out: dict[str, Any] = {}
    for k in CONSULTATION_FIELDS:
        v = parsed.get(k)
        if v is None:
            out[k] = ""
        elif isinstance(v, str):
            out[k] = v.strip()
        else:
            out[k] = str(v).strip() if v else ""
    return out


def extract_prescription_phase2(base64_pdf: str, previous_state_json: str) -> dict[str, Any]:
    """
    Phase 2: Pass previous state as context. Gemini returns full extraction;
    merge is done in state.merge_extraction. Only add/update fields; leave others unchanged.
    """
    settings = get_settings()
    pdf_bytes = base64.b64decode(base64_pdf)
    processed_pdf = preprocess_pdf(pdf_bytes)

    prompt = f"""You are an OCR system for doctor's handwritten consultation notes.
Below is the CURRENT extracted state. Only ADD or UPDATE field values from the image; do not remove or clear existing text.
Extract from the image and return a JSON object with the same keys, all string values. Use "" only for fields that have no new information.

JSON shape (all values are strings):
{CONSULTATION_JSON_SHAPE}
{_EXTRACTION_RULES}

Current state:
{previous_state_json}

Return ONLY valid JSON, no markdown, no explanation."""

    models_to_try = [settings.gemini_model] + [m for m in FALLBACK_MODELS if m != settings.gemini_model]
    last_error = None
    for model_name in models_to_try:
        try:
            text = _call_gemini(model_name, processed_pdf, prompt, settings.gemini_api_key)
            if text:
                return _parse_json_response(text)
        except Exception as e:
            last_error = e
            logger.warning("Gemini %s failed: %s", model_name, e)
            continue
    if last_error:
        raise last_error
    return _parse_json_response("")
