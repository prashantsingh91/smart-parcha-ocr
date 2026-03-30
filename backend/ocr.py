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

AI_JSON_SHAPE = "{\n  " + ",\n  ".join(f'"{k}": ""' for k in CONSULTATION_FIELDS) + "\n}"

# Fallback chain if primary model fails
FALLBACK_MODELS = ("gemini-2.5-flash-lite", "gemini-2.5-pro")

_AI_EXTRACTION_RULES = """
AI (legacy) formatting:
- Each AI field value is a single string.
- If multiple distinct items apply to a field (several medicines, tests, diagnoses, complaints, referrals, etc.), join them with ", " (comma + space).
- No bullet lists and no line breaks inside values.

Medication dosage guidance (for AI.medications and AI.previous_medications):
- Capture drug name plus dose and schedule whenever visible (handwriting or print), e.g. "Paracetamol 500 mg TDS".
- Dosage may appear as drawings near the drug: circles, rings, ticks, underlines, tallies, or arrows. Treat these as dosage/frequency cues:
  - infer a plain-language regimen when reasonable and note uncertainty, e.g. "once daily (inferred from single circle beside name)";
  - if you cannot infer, describe the mark literally, e.g. "Ibuprofen — two circles drawn next to name".
- Use standard/generic or common brand names only when you are confident the text refers to a real pharmaceutical.
  - If unclear/non-standard/unlikely: transcribe exactly as written and suffix " [unverified]".
- Do not invent drugs or doses not supported by the page.
"""

_VISITPAD_RULES = """
visitpad (structured) formatting:
- Always return a "visitpad" object with the full structure shown in the schema.
- If something is not found, keep the field present but empty:
  - strings -> ""
  - numbers -> null
  - arrays -> []
  - objects -> include keys with empty values
- Row rule: create a row whenever you can identify the primary item (e.g. a medicine name, a test name, an imaging/vaccine name, a diagnosis note, a complaint text).
  - If other fields are not present on the page, keep them as empty defaults ("", null).
  - Do NOT drop a row just because some secondary fields are missing.
- Do not invent IDs. Use plain text strings for medicine/test refs if ID is unknown.
"""

_VISITPAD_SCHEMA = """
visitpad object shape (always include; use empty defaults if not found):
{
  "prescription": {
    "vitals": { "bloodPressure": {"systolic": null, "diastolic": null}, "pulseRate": null, "temperature": null, "oxygenSaturation": null, "respiratoryRate": null, "height": null, "weight": null, "bmi": "", "rbs": "" },
    "chiefComplaints": [{"complaint":"<text>","severity":"<text>","duration":"<text>","durationUnit":"<text>","notes":"<text>"}],
    "medicalHistory": {
      "chronicIllness":"<text>","smokingStatus":"<text>","alcoholDrinking":"<text>","dietType":"<text>","labType":"<text>","historyOfPresentIllness":"<text>",
      "previousMedication":[{"medicine":"<text>","type":"<text>","strength":"<text>","dose":"<text>","days":0,"frequency":"<text>","TOA":"<text>","quantity":0,"route":"<text>","method":"<text>"}],
      "previousMedicalProcedure":[{"procedure":"<text>","date":"<date>","status":"<text>","outcome":"<text>","postProcedureFinding":"<text>"}],
      "allergyDetails":[{"allergies":"<text>","reactions":"<text>","severity":"<text>"}],
      "familyHistory":[{"memberName":"<text>","relationship":"<text>","condition":"<text>","status":"<text>","severity":"<text>"}]
    },
    "diagnosis":[{"notes":"<text>","certainty":"<text>"}],
    "medicines":[{"medicine":"<text>","type":"<text>","dosage":"<text>","frequency":"<text>","duration":"<text>","sos":"<text>","quantity":0,"route":"<text>","method":"<text>"}],
    "testsRequired":[{"test":"<text>","name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "imagingRequired":[{"name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "vaccinesRequired":[{"name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "carePlan":{"advice":"<text>","nextVisit":"<text>","nextVisitUnit":"<text>","referTo":"<text>"},
    "physicalActivity":[{"stepsCount":0,"sleepDuration":0,"caloriesBurned":0,"exerciseType":["<text>"]}],
    "womensHealth":{"lmp":"<date>","menarche":0,"menopause":"<text>","pregnancyStatus":"<text>","numberOfLivingChildren":0},
    "medicalProcedure":[{"procedureName":"<text>","advisedDate":"<date-time>"}],
    "immunizations":[{"vaccineName":"<text>","manufacturer":"<text>","lotNumber":"<text>","dateOfDose":"<date>","doseNumber":0,"nextDueDoseDate":"<date>","notes":"<text>","lastImmunizationPerformedBy":"<text>"}]
  }
}
"""


def _visitpad_template() -> dict[str, Any]:
    return {
        "prescription": {
            "vitals": {
                "bloodPressure": {"systolic": None, "diastolic": None},
                "pulseRate": None,
                "temperature": None,
                "oxygenSaturation": None,
                "respiratoryRate": None,
                "height": None,
                "weight": None,
                "bmi": "",
                "rbs": "",
            },
            "chiefComplaints": [],
            "medicalHistory": {
                "chronicIllness": "",
                "smokingStatus": "",
                "alcoholDrinking": "",
                "dietType": "",
                "labType": "",
                "historyOfPresentIllness": "",
                "previousMedication": [],
                "previousMedicalProcedure": [],
                "allergyDetails": [],
                "familyHistory": [],
            },
            "diagnosis": [],
            "medicines": [],
            "testsRequired": [],
            "imagingRequired": [],
            "vaccinesRequired": [],
            "carePlan": {"advice": "", "nextVisit": "", "nextVisitUnit": "", "referTo": ""},
            "physicalActivity": [],
            "womensHealth": {
                "lmp": "",
                "menarche": None,
                "menopause": "",
                "pregnancyStatus": "",
                "numberOfLivingChildren": None,
            },
            "medicalProcedure": [],
            "immunizations": [],
        }
    }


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
    """Render PDF -> grayscale(+auto-invert)+CLAHE -> re-encode as single-page PDF bytes."""
    img = _pdf_bytes_to_pil_rgb(pdf_bytes)
    arr = cv2.cvtColor(__pillow_to_cv(img), cv2.COLOR_RGB2GRAY)
    # Many inputs come from a dark canvas with light ink; invert if background is predominantly dark.
    # Heuristic: if mean intensity is low, invert to get dark text on light background.
    if float(np.mean(arr)) < 127.0:
        arr = 255 - arr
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
Look at the image and extract two outputs:
1) "AI": the legacy flat consultation fields (strings, comma-separated lists).
2) "visitpad": a structured object (always include full structure with empty defaults).

Return ONLY valid JSON, no markdown, no code blocks, no explanation.

"AI" JSON shape (all values are strings; use "" if not found):
""" + AI_JSON_SHAPE + """

Rules:
""" + _AI_EXTRACTION_RULES + """
""" + _VISITPAD_RULES + """

visitpad schema reference:
""" + _VISITPAD_SCHEMA + """

Output JSON shape:
{
  "AI": <object matching the AI shape>,
  "visitpad": <object matching visitpad schema>
}
"""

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
                return _normalize_extraction(json.loads(raw))
            except json.JSONDecodeError:
                continue
    try:
        return _normalize_extraction(json.loads(text))
    except json.JSONDecodeError:
        out = {"AI": {f: "" for f in CONSULTATION_FIELDS}, "visitpad": {}}
        out["AI"]["parse_error"] = text[:500]
        return out


def _normalize_ai(parsed: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in CONSULTATION_FIELDS:
        v = parsed.get(k)
        if v is None:
            out[k] = ""
        elif isinstance(v, str):
            out[k] = v.strip()
        else:
            out[k] = str(v).strip() if v else ""
    # Preserve any diagnostic fields if present (shown in UI)
    if isinstance(parsed.get("parse_error"), str) and parsed.get("parse_error"):
        out["parse_error"] = parsed.get("parse_error")
    return out


def _is_non_empty(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (int, float)):
        return True
    if isinstance(v, list):
        return any(_is_non_empty(x) for x in v)
    if isinstance(v, dict):
        return any(_is_non_empty(x) for x in v.values())
    return True


def _clean_visitpad_into_template(visitpad: Any) -> dict[str, Any]:
    """
    Always return full visitpad structure (empty defaults when not found),
    while dropping invalid rows (non-empty rows missing mandatory fields).
    """
    tpl = _visitpad_template()
    if not isinstance(visitpad, dict):
        return tpl
    prescription = visitpad.get("prescription")
    if not isinstance(prescription, dict):
        return tpl

    def clean_list(name: str, rows: Any, required: tuple[str, ...]) -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            return []
        out_rows: list[dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if not any(_is_non_empty(v) for v in r.values()):
                continue
            if any(not _is_non_empty(r.get(k)) for k in required):
                continue
            out_rows.append(r)
        return out_rows

    out = tpl["prescription"]

    vitals = prescription.get("vitals")
    if isinstance(vitals, dict):
        bp = vitals.get("bloodPressure")
        if isinstance(bp, dict):
            if "systolic" in bp:
                out["vitals"]["bloodPressure"]["systolic"] = bp.get("systolic")
            if "diastolic" in bp:
                out["vitals"]["bloodPressure"]["diastolic"] = bp.get("diastolic")
        for k in ("pulseRate","temperature","oxygenSaturation","respiratoryRate","height","weight","bmi","rbs"):
            if k in vitals:
                out["vitals"][k] = vitals.get(k)

    out["chiefComplaints"] = clean_list(
        "chiefComplaints",
        prescription.get("chiefComplaints"),
        ("complaint",),
    )

    mh = prescription.get("medicalHistory")
    if isinstance(mh, dict):
        for k in ("chronicIllness","smokingStatus","alcoholDrinking","dietType","labType","historyOfPresentIllness"):
            if k in mh and isinstance(mh.get(k), str):
                out["medicalHistory"][k] = mh.get(k) or ""
        out["medicalHistory"]["previousMedication"] = clean_list(
            "previousMedication", mh.get("previousMedication"), ("medicine",)
        )
        out["medicalHistory"]["previousMedicalProcedure"] = clean_list(
            "previousMedicalProcedure", mh.get("previousMedicalProcedure"), ("procedure",)
        )
        out["medicalHistory"]["allergyDetails"] = clean_list(
            "allergyDetails", mh.get("allergyDetails"), ("allergies", "reactions", "severity")
        )
        out["medicalHistory"]["familyHistory"] = clean_list(
            "familyHistory", mh.get("familyHistory"), ("condition",)
        )

    out["diagnosis"] = clean_list("diagnosis", prescription.get("diagnosis"), ("notes",))

    out["medicines"] = clean_list(
        "medicines",
        prescription.get("medicines"),
        ("medicine",),
    )

    out["testsRequired"] = clean_list("testsRequired", prescription.get("testsRequired"), ("test",))

    out["imagingRequired"] = clean_list("imagingRequired", prescription.get("imagingRequired"), ("name",))

    out["vaccinesRequired"] = clean_list("vaccinesRequired", prescription.get("vaccinesRequired"), ("name",))

    care = prescription.get("carePlan")
    if isinstance(care, dict):
        for k in ("advice", "nextVisit", "nextVisitUnit", "referTo"):
            if k in care and isinstance(care.get(k), str):
                out["carePlan"][k] = care.get(k) or ""

    pa = prescription.get("physicalActivity")
    if isinstance(pa, list):
        pa_clean = [r for r in pa if isinstance(r, dict) and any(_is_non_empty(v) for v in r.values())]
        out["physicalActivity"] = pa_clean

    wh = prescription.get("womensHealth")
    if isinstance(wh, dict):
        for k in ("lmp", "menarche", "menopause", "pregnancyStatus", "numberOfLivingChildren"):
            if k in wh:
                out["womensHealth"][k] = wh.get(k)

    out["medicalProcedure"] = clean_list("medicalProcedure", prescription.get("medicalProcedure"), ("procedureName",))

    imm = prescription.get("immunizations")
    if isinstance(imm, list):
        imm_clean = [r for r in imm if isinstance(r, dict) and any(_is_non_empty(v) for v in r.values())]
        out["immunizations"] = imm_clean

    return tpl


def _normalize_extraction(parsed: Any) -> dict[str, Any]:
    """
    Normalize model output to: { "AI": {<consultation_fields>}, "visitpad": {..} }
    Back-compat: if model returns the legacy flat dict, we treat it as AI.
    """
    if not isinstance(parsed, dict):
        return {"AI": {f: "" for f in CONSULTATION_FIELDS}, "visitpad": {}}

    ai_raw = parsed.get("AI")
    if not isinstance(ai_raw, dict):
        # legacy response: fields at top-level
        ai_raw = parsed
    ai = _normalize_ai(ai_raw)

    visitpad_raw = parsed.get("visitpad")
    visitpad = _clean_visitpad_into_template(visitpad_raw)

    out: dict[str, Any] = {"AI": ai, "visitpad": visitpad}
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
Below is the CURRENT extracted state. Only ADD or UPDATE; do not remove/clear existing information.
Return ONLY valid JSON, no markdown, no code blocks, no explanation.

You must return two outputs:
1) "AI": the legacy flat consultation fields (strings, comma-separated lists).
2) "visitpad": a structured object (Option A: omit empty sections).

"AI" JSON shape (all values are strings; use "" if not found):
{AI_JSON_SHAPE}

Rules:
{_AI_EXTRACTION_RULES}
{_VISITPAD_RULES}

visitpad schema reference:
{_VISITPAD_SCHEMA}

Current state (for context; do not clear it):
{previous_state_json}

Output JSON shape:
{{
  "AI": <object matching the AI shape>,
  "visitpad": <object matching visitpad schema, or omit if nothing found>
}}
"""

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
