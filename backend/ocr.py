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
from google.api_core.exceptions import DeadlineExceeded
from google.generativeai.types import RequestOptions
from PIL import Image

from config import get_settings
from field_definitions import build_prompt_constraints, get_medicine_names, get_test_names
from gemini_catalog_match import match_visitpad_names
from state import CONSULTATION_FIELDS

logger = logging.getLogger(__name__)

AI_JSON_SHAPE = "{\n  " + ",\n  ".join(f'"{k}": ""' for k in CONSULTATION_FIELDS) + "\n}"

# Fallback chain if primary model fails
# Tried in order if primary (GEMINI_MODEL) errors — keep 2.5 family as stable backup.
FALLBACK_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro")

_AI_EXTRACTION_RULES = """
AI (legacy) formatting:
- Each AI field value is a single string.
- If multiple distinct items apply to a field (several medicines, tests, diagnoses, complaints, referrals, etc.), join them with ", " (comma + space).
- No bullet lists and no line breaks inside values.
- refer_to_hospital: use for an explicit referral to another hospital when written; also put the printed clinic/hospital/facility name from the letterhead, header, logo block, or stamp when visible (if both appear, join with ", ").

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
  - numbers -> 0
  - arrays -> []
  - objects -> include keys with empty values
- Row rule: create a row whenever you can identify the primary item (e.g. a medicine name, a test name, an imaging/vaccine name, a diagnosis note, a complaint text).
  - If other fields are not present on the page, keep them as empty defaults ("", 0).
  - Do NOT drop a row just because some secondary fields are missing.
- Do not invent IDs. Use plain text strings for medicine/test refs if ID is unknown.
- Enum fields (excluding immunizations vaccine/manufacturer — see Immunizations section below): if you can infer an enum value, use one of the exact allowed strings from the ALLOWED VALUES section below; otherwise use "" (empty string).
- Medicine names: match the closest entry from the medicine reference list in the ALLOWED VALUES section. Use the exact spelling from the list.
- Test names: match the closest entry from the test reference list in the ALLOWED VALUES section. Use the exact spelling from the list.
"""

_IMMUNIZATION_GUIDANCE = """
Immunizations (free text; no fixed vaccine/manufacturer vocabulary lists):
- Vaccines and manufacturers may be from any country. Follow only what is visible on the slip or clearly inferable from it—do not assume a region or prefer domestic vs imported brands when the document is ambiguous.
- immunizations[].vaccineName: concise vaccine or programme name (e.g. COVID-19, Hepatitis B, MMR). Transcribe from the image; fix obvious handwriting/OCR spelling mistakes when confident. Leave "" only if illegible or absent.
- immunizations[].manufacturer: company or brand as printed or handwritten from any country. Put trade-only labels here when that is all that appears (e.g. "Moderna Vaccine" → manufacturer "Moderna", vaccineName "COVID-19" or "" if type not stated). Do not use the literal word "Other" as a manufacturer placeholder—use "" if unknown, otherwise the actual name you infer from the slip.
- Preserve dates and lot numbers faithfully; normalize dates to ISO YYYY-MM-DD when you can read them reliably (including DD-MM-YYYY slips).
"""

_VISITPAD_SCHEMA = """
visitpad object shape (always include; use empty defaults if not found):
{
  "prescription": {
    "vitals": { "bloodPressure": {"systolic": 0, "diastolic": 0}, "pulseRate": 0, "temperature": 0, "oxygenSaturation": 0, "respiratoryRate": 0, "height": 0, "weight": 0, "bmi": "", "rbs": "" },
    "chiefComplaints": [{"complaint":"<text>","severity":"<text>","duration":"<text>","durationUnit":"<text>","notes":"<text>"}],
    "medicalHistory": {
      "chronicIllness":"<text>","historyOfPresentIllness":"<text>","labType":"<text>",
      "smokingStatus":"<text>","alcoholDrinking":"<text>","dietType":"<text>",
      "allergyDetails":[{"allergies":"<text>","reactions":"<text>","severity":"<text>"}],
      "previousMedication":[{"medicine":"<text>","type":"<text>","strength":"<text>","dose":"<text>","days":0,"frequency":"<text>","TOA":"<text>","quantity":0,"route":"<text>","method":"<text>"}],
      "previousMedicalProcedure":[{"procedure":"<text>","date":"<date>","status":"<text>","outcome":"<text>","postProcedureFinding":"<text>"}],
      "familyHistory":[{"memberName":"<text>","relationship":"<text>","condition":"<text>","status":"<text>","severity":"<text>"}]
    },
    "diagnosis":[{"notes":"<text>","certainty":"<text>"}],
    "medicines":[{"medicine":"<text>","type":"<text>","dosage":"<text>","frequency":"<text>","duration":"<text>","sos":"<text>","quantity":0,"route":"<text>","method":"<text>"}],
    "testsRequired":[{"test":"<text>","name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "imagingRequired":[{"name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "vaccinesRequired":[{"name":"<text>","byWhen":"<date-time>","instructions":"<text>","status":"<text>"}],
    "carePlan":{"advice":"<text>","referTo":"<text>","nextVisit":0,"nextVisitUnit":"<text>"},
    "physicalActivity":[{"stepsCount":0,"sleepDuration":0,"caloriesBurned":0,"exerciseType":["<text>"]}],
    "womensHealth":{"lmp":"<date>","menarche":0,"menopause":"<text>","pregnancyStatus":"<text>","numberOfLivingChildren":0},
    "medicalProcedure":[{"procedureName":"<text>","advisedDate":"<date-time>"}],
    "immunizations":[{"vaccineName":"<text>","manufacturer":"<text>","lotNumber":"<text>","notes":"<text>","dateOfDose":"<date>","nextDueDoseDate":"<date>","doseNumber":0,"lastImmunizationPerformedBy":"<text>"}]
  }
}
"""

_VISITPAD_ENUMS = """
Enum guidance (use these exact strings when applicable; else use ""):
- chiefComplaints.severity: mild | moderate | severe
- chiefComplaints.durationUnit: hours | days | weeks | months | years
- medicalHistory.chronicIllness: Type 2 Diabetes Mellitus | Hypertension | Asthma | COPD | Heart Disease | Kidney Disease | Other
- medicalHistory.smokingStatus: never | former | current | ""
- medicalHistory.alcoholDrinking: Former | Current | Never
- medicalHistory.dietType: Vegetarian | Eggetarian | Pescatarian | Vegan | Non - Vegetarian
- allergyDetails.severity: mild | moderate | severe
- diagnosis.certainty: confirmed | presumed
- medicines.type: Tab | Cap | Syrup | Injection | Ointment | Drops
- medicines.frequency: Once Daily | Twice Daily | Thrice Daily  (normalize OD/BD/TDS when seen)
- medicines.sos: After Meals | Empty Stomach | At Bedtime | SOS
- medicines.route: Oral | IV | IM
- medicines.method: Chew | Suck | Swallow | Swish and Swallow | Swish and swallow
- testsRequired/imagingRequired/vaccinesRequired.status: pending | completed | cancelled
- carePlan.nextVisitUnit: Days | Weeks | Months
- womensHealth.menopause: Not Applicable | Perimenopause | Postmenopause
- womensHealth.pregnancyStatus: No Pregnancy | Currently Pregnant | Pregnancy with Live Birth's | Pregnancy with Miscarriage | Pregnancy with Abortion | Pregnancy with Stillbirth | Other
- physicalActivity.exerciseType items: Walking | Jogging | Running | Cycling | Yoga | Gym/Weight Training | Swimming | Stretching Exercise
"""


def _visitpad_template() -> dict[str, Any]:
    return {
        "prescription": {
            "vitals": {
                "bloodPressure": {"systolic": 0, "diastolic": 0},
                "pulseRate": 0,
                "temperature": 0,
                "oxygenSaturation": 0,
                "respiratoryRate": 0,
                "height": 0,
                "weight": 0,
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
            "carePlan": {"advice": "", "referTo": "", "nextVisit": 0, "nextVisitUnit": ""},
            "physicalActivity": [],
            "womensHealth": {
                "lmp": "",
                "menarche": 0,
                "menopause": "",
                "pregnancyStatus": "",
                "numberOfLivingChildren": 0,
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
    # Per-call timeout: without this, a stalled connection hangs the call forever and,
    # because OCR runs inside the OCR concurrency gate, would block other sessions.
    timeout_s = get_settings().gemini_timeout_seconds
    response = model.generate_content(
        [
            {"inline_data": {"mime_type": "application/pdf", "data": pdf_bytes}},
            prompt,
        ],
        safety_settings=safety_off,
        request_options=RequestOptions(timeout=timeout_s),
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
    processed_pdf = preprocess_pdf(pdf_bytes) if settings.preprocess_pdf_enabled else pdf_bytes

    constraints = build_prompt_constraints()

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
""" + _IMMUNIZATION_GUIDANCE + """
""" + _VISITPAD_ENUMS + """

""" + constraints + """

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
        except DeadlineExceeded as e:
            # A timeout signals systemic slowness/hang. Don't try the remaining
            # fallback models — that would stack N x the timeout and keep the OCR
            # slot held. Fail fast so the slot is released and the gate recovers.
            logger.warning("Gemini %s timed out (%.0fs) — aborting fallback chain", model_name, settings.gemini_timeout_seconds)
            raise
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


def _as_number(v: Any) -> float:
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return 0.0
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        if not m:
            return 0.0
        try:
            return float(m.group(0))
        except Exception:
            return 0.0
    return 0.0


def _norm_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    return str(v).strip()


def _norm_enum(
    v: Any,
    allowed: list[str],
    *,
    synonyms: dict[str, str] | None = None,
) -> str:
    s = _norm_str(v)
    if not s:
        return ""
    key = s.casefold()
    if synonyms and key in synonyms:
        cand = synonyms[key]
        return cand if cand in allowed else ""
    for a in allowed:
        if a.casefold() == key:
            return a
    return ""


def _match_csv_name(v: Any, reference: list[str]) -> str:
    """Try to match a value against a CSV reference list (case-insensitive).

    Returns the exact reference-list entry on match, or the original string
    if no match is found (so we never discard what the AI extracted).
    """
    s = _norm_str(v)
    if not s or not reference:
        return s
    key = s.casefold()
    for ref in reference:
        if ref.casefold() == key:
            return ref
    # Try substring containment: if the extracted name is contained within
    # a reference entry (or vice-versa), pick the reference entry.
    for ref in reference:
        ref_lower = ref.casefold()
        if key in ref_lower or ref_lower in key:
            return ref
    return s  # keep original if no match


def _visitpad_gemini_catalog_maps(out: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """If enabled in settings, batch-call Gemini for medicine + test name alignment."""
    try:
        settings = get_settings()
    except Exception:
        return {}, {}
    if not settings.gemini_catalog_match_enabled:
        return {}, {}

    med_inputs: list[str] = []
    for r in out.get("medicalHistory", {}).get("previousMedication", []) or []:
        if isinstance(r, dict):
            s = _norm_str(r.get("medicine"))
            if s:
                med_inputs.append(s)
    for r in out.get("medicines", []) or []:
        if isinstance(r, dict):
            s = _norm_str(r.get("medicine"))
            if s:
                med_inputs.append(s)

    test_inputs: list[str] = []
    for r in out.get("testsRequired", []) or []:
        if isinstance(r, dict):
            for key in ("test", "name"):
                s = _norm_str(r.get(key))
                if s:
                    test_inputs.append(s)

    try:
        return match_visitpad_names(
            med_inputs,
            test_inputs,
            get_medicine_names(),
            get_test_names(),
            api_key=settings.gemini_api_key,
            model_name=settings.gemini_model,
        )
    except Exception as e:
        logger.warning("visitpad Gemini catalog match skipped: %s", e)
        return {}, {}


def _resolve_medicine_name(raw: Any, gemini_map: dict[str, str], reference: list[str]) -> str:
    s = _norm_str(raw)
    if not s:
        return ""
    if gemini_map and s in gemini_map:
        g = _norm_str(gemini_map[s])
        if g:
            return g
    return _match_csv_name(s, reference)


def _resolve_test_field(raw: Any, gemini_map: dict[str, str], reference: list[str]) -> str:
    s = _norm_str(raw)
    if not s:
        return ""
    if gemini_map and s in gemini_map:
        g = _norm_str(gemini_map[s])
        if g:
            return g
    return _match_csv_name(s, reference)


_ENUM_SEVERITY = ["mild", "moderate", "severe"]
_ENUM_DURATION_UNIT = ["hours", "days", "weeks", "months", "years"]
_ENUM_CHRONIC = [
    "Type 2 Diabetes Mellitus",
    "Hypertension",
    "Asthma",
    "COPD",
    "Heart Disease",
    "Kidney Disease",
    "Other",
]
_ENUM_SMOKING = ["never", "former", "current", ""]
_ENUM_ALCOHOL = ["Former", "Current", "Never"]
_ENUM_DIET = ["Vegetarian", "Eggetarian", "Pescatarian", "Vegan", "Non - Vegetarian"]
_ENUM_CERTAINTY = ["confirmed", "presumed"]
_ENUM_MED_TYPE = ["Tab", "Cap", "Syrup", "Injection", "Ointment", "Drops"]
_ENUM_FREQ = ["Once Daily", "Twice Daily", "Thrice Daily"]
_FREQ_SYNONYMS = {
    "od": "Once Daily",
    "once daily": "Once Daily",
    "bd": "Twice Daily",
    "twice daily": "Twice Daily",
    "tds": "Thrice Daily",
    "thrice daily": "Thrice Daily",
}
_ENUM_SOS = ["After Meals", "Empty Stomach", "At Bedtime", "SOS"]
_SOS_SYNONYMS = {
    "after meals": "After Meals",
    "post meals": "After Meals",
    "empty stomach": "Empty Stomach",
    "before meals": "Empty Stomach",
    "at bedtime": "At Bedtime",
    "hs": "At Bedtime",
    "sos": "SOS",
}
_ENUM_ROUTE = ["Oral", "IV", "IM"]
_ROUTE_SYNONYMS = {"po": "Oral", "oral": "Oral", "iv": "IV", "im": "IM"}
_ENUM_METHOD = ["Chew", "Suck", "Swallow", "Swish and Swallow", "Swish and swallow"]
_METHOD_SYNONYMS = {
    "chew": "Chew",
    "suck": "Suck",
    "swallow": "Swallow",
    "swish and swallow": "Swish and Swallow",
    "swish and swallow.": "Swish and Swallow",
}
_ENUM_STATUS = ["pending", "completed", "cancelled"]
_ENUM_NEXT_UNIT = ["Days", "Weeks", "Months"]
_ENUM_MENOPAUSE = ["Not Applicable", "Perimenopause", "Postmenopause"]
_ENUM_PREG = [
    "No Pregnancy",
    "Currently Pregnant",
    "Pregnancy with Live Birth's",
    "Pregnancy with Miscarriage",
    "Pregnancy with Abortion",
    "Pregnancy with Stillbirth",
    "Other",
]
_ENUM_EXERCISE = [
    "Walking",
    "Jogging",
    "Running",
    "Cycling",
    "Yoga",
    "Gym/Weight Training",
    "Swimming",
    "Stretching Exercise",
]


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
                out["vitals"]["bloodPressure"]["systolic"] = int(_as_number(bp.get("systolic")))
            if "diastolic" in bp:
                out["vitals"]["bloodPressure"]["diastolic"] = int(_as_number(bp.get("diastolic")))
        for k in ("pulseRate","temperature","oxygenSaturation","respiratoryRate","height","weight","bmi","rbs"):
            if k in vitals:
                if k in ("bmi", "rbs"):
                    out["vitals"][k] = _norm_str(vitals.get(k))
                else:
                    out["vitals"][k] = int(_as_number(vitals.get(k)))

    out["chiefComplaints"] = clean_list(
        "chiefComplaints",
        prescription.get("chiefComplaints"),
        ("complaint",),
    )
    for r in out["chiefComplaints"]:
        r["complaint"] = _norm_str(r.get("complaint"))
        r["severity"] = _norm_enum(r.get("severity"), _ENUM_SEVERITY)
        r["duration"] = _norm_str(r.get("duration"))
        r["durationUnit"] = _norm_enum(r.get("durationUnit"), _ENUM_DURATION_UNIT)
        r["notes"] = _norm_str(r.get("notes"))

    mh = prescription.get("medicalHistory")
    if isinstance(mh, dict):
        out["medicalHistory"]["chronicIllness"] = _norm_enum(mh.get("chronicIllness"), _ENUM_CHRONIC)
        out["medicalHistory"]["historyOfPresentIllness"] = _norm_str(mh.get("historyOfPresentIllness"))
        out["medicalHistory"]["labType"] = _norm_str(mh.get("labType"))
        out["medicalHistory"]["smokingStatus"] = _norm_enum(mh.get("smokingStatus"), _ENUM_SMOKING)
        out["medicalHistory"]["alcoholDrinking"] = _norm_enum(mh.get("alcoholDrinking"), _ENUM_ALCOHOL)
        out["medicalHistory"]["dietType"] = _norm_enum(mh.get("dietType"), _ENUM_DIET)
        out["medicalHistory"]["previousMedication"] = clean_list(
            "previousMedication", mh.get("previousMedication"), ("medicine",)
        )
        out["medicalHistory"]["previousMedicalProcedure"] = clean_list(
            "previousMedicalProcedure", mh.get("previousMedicalProcedure"), ("procedure",)
        )
        for r in out["medicalHistory"]["previousMedicalProcedure"]:
            r["procedure"] = _norm_str(r.get("procedure"))
            r["date"] = _norm_str(r.get("date"))
            r["status"] = _norm_str(r.get("status"))
            r["outcome"] = _norm_str(r.get("outcome"))
            r["postProcedureFinding"] = _norm_str(r.get("postProcedureFinding"))
        out["medicalHistory"]["allergyDetails"] = clean_list(
            "allergyDetails", mh.get("allergyDetails"), ("allergies",)
        )
        for r in out["medicalHistory"]["allergyDetails"]:
            r["allergies"] = _norm_str(r.get("allergies"))
            r["reactions"] = _norm_str(r.get("reactions"))
            r["severity"] = _norm_enum(r.get("severity"), _ENUM_SEVERITY)
        out["medicalHistory"]["familyHistory"] = clean_list(
            "familyHistory", mh.get("familyHistory"), ("condition",)
        )
        for r in out["medicalHistory"]["familyHistory"]:
            r["memberName"] = _norm_str(r.get("memberName"))
            r["relationship"] = _norm_str(r.get("relationship"))
            r["condition"] = _norm_str(r.get("condition"))
            r["status"] = _norm_str(r.get("status"))
            r["severity"] = _norm_str(r.get("severity"))

    out["diagnosis"] = clean_list("diagnosis", prescription.get("diagnosis"), ("notes",))
    for r in out["diagnosis"]:
        r["notes"] = _norm_str(r.get("notes"))
        r["certainty"] = _norm_enum(r.get("certainty"), _ENUM_CERTAINTY)

    out["medicines"] = clean_list(
        "medicines",
        prescription.get("medicines"),
        ("medicine",),
    )
    out["testsRequired"] = clean_list("testsRequired", prescription.get("testsRequired"), ("test",))

    _g_med, _g_test = _visitpad_gemini_catalog_maps(out)
    _med_ref = get_medicine_names()
    _test_ref = get_test_names()

    for r in out["medicalHistory"]["previousMedication"]:
        r["medicine"] = _resolve_medicine_name(r.get("medicine"), _g_med, _med_ref)
        r["type"] = _norm_enum(r.get("type"), _ENUM_MED_TYPE)
        r["strength"] = _norm_str(r.get("strength"))
        r["dose"] = _norm_str(r.get("dose"))
        r["days"] = int(_as_number(r.get("days")))
        r["frequency"] = _norm_enum(r.get("frequency"), _ENUM_FREQ, synonyms=_FREQ_SYNONYMS)
        r["TOA"] = _norm_enum(r.get("TOA"), _ENUM_SOS, synonyms=_SOS_SYNONYMS)
        r["quantity"] = int(_as_number(r.get("quantity")))
        r["route"] = _norm_enum(r.get("route"), _ENUM_ROUTE, synonyms=_ROUTE_SYNONYMS)
        r["method"] = _norm_enum(r.get("method"), _ENUM_METHOD, synonyms=_METHOD_SYNONYMS)

    for r in out["medicines"]:
        r["medicine"] = _resolve_medicine_name(r.get("medicine"), _g_med, _med_ref)
        r["type"] = _norm_enum(r.get("type"), _ENUM_MED_TYPE)
        r["dosage"] = _norm_str(r.get("dosage"))
        r["frequency"] = _norm_enum(r.get("frequency"), _ENUM_FREQ, synonyms=_FREQ_SYNONYMS)
        r["duration"] = _norm_str(r.get("duration"))
        r["sos"] = _norm_enum(r.get("sos"), _ENUM_SOS, synonyms=_SOS_SYNONYMS)
        r["quantity"] = int(_as_number(r.get("quantity")))
        r["route"] = _norm_enum(r.get("route"), _ENUM_ROUTE, synonyms=_ROUTE_SYNONYMS)
        r["method"] = _norm_enum(r.get("method"), _ENUM_METHOD, synonyms=_METHOD_SYNONYMS)

    for r in out["testsRequired"]:
        r["test"] = _resolve_test_field(r.get("test"), _g_test, _test_ref)
        r["name"] = _resolve_test_field(r.get("name"), _g_test, _test_ref)
        r["byWhen"] = _norm_str(r.get("byWhen"))
        r["instructions"] = _norm_str(r.get("instructions"))
        r["status"] = _norm_enum(r.get("status"), _ENUM_STATUS)

    out["imagingRequired"] = clean_list("imagingRequired", prescription.get("imagingRequired"), ("name",))
    for r in out["imagingRequired"]:
        r["name"] = _norm_str(r.get("name"))
        r["byWhen"] = _norm_str(r.get("byWhen"))
        r["instructions"] = _norm_str(r.get("instructions"))
        r["status"] = _norm_enum(r.get("status"), _ENUM_STATUS)

    out["vaccinesRequired"] = clean_list("vaccinesRequired", prescription.get("vaccinesRequired"), ("name",))
    for r in out["vaccinesRequired"]:
        r["name"] = _norm_str(r.get("name"))
        r["byWhen"] = _norm_str(r.get("byWhen"))
        r["instructions"] = _norm_str(r.get("instructions"))
        r["status"] = _norm_enum(r.get("status"), _ENUM_STATUS)

    care = prescription.get("carePlan")
    if isinstance(care, dict):
        out["carePlan"]["advice"] = _norm_str(care.get("advice"))
        out["carePlan"]["referTo"] = _norm_str(care.get("referTo"))
        out["carePlan"]["nextVisit"] = int(_as_number(care.get("nextVisit")))
        out["carePlan"]["nextVisitUnit"] = _norm_enum(care.get("nextVisitUnit"), _ENUM_NEXT_UNIT)

    pa = prescription.get("physicalActivity")
    if isinstance(pa, list):
        pa_clean = [r for r in pa if isinstance(r, dict) and any(_is_non_empty(v) for v in r.values())]
        out_rows: list[dict[str, Any]] = []
        for r in pa_clean:
            ex = r.get("exerciseType")
            ex_list = ex if isinstance(ex, list) else []
            ex_norm = [x for x in (_norm_enum(x, _ENUM_EXERCISE) for x in ex_list) if x]
            out_rows.append(
                {
                    "stepsCount": int(_as_number(r.get("stepsCount"))),
                    "sleepDuration": int(_as_number(r.get("sleepDuration"))),
                    "caloriesBurned": int(_as_number(r.get("caloriesBurned"))),
                    "exerciseType": ex_norm,
                }
            )
        out["physicalActivity"] = out_rows

    wh = prescription.get("womensHealth")
    if isinstance(wh, dict):
        out["womensHealth"]["lmp"] = _norm_str(wh.get("lmp"))
        out["womensHealth"]["menarche"] = int(_as_number(wh.get("menarche")))
        out["womensHealth"]["menopause"] = _norm_enum(wh.get("menopause"), _ENUM_MENOPAUSE)
        out["womensHealth"]["pregnancyStatus"] = _norm_enum(wh.get("pregnancyStatus"), _ENUM_PREG)
        out["womensHealth"]["numberOfLivingChildren"] = int(_as_number(wh.get("numberOfLivingChildren")))

    out["medicalProcedure"] = clean_list("medicalProcedure", prescription.get("medicalProcedure"), ("procedureName",))
    for r in out["medicalProcedure"]:
        r["procedureName"] = _norm_str(r.get("procedureName"))
        r["advisedDate"] = _norm_str(r.get("advisedDate"))

    imm = prescription.get("immunizations")
    if isinstance(imm, list):
        imm_clean = [r for r in imm if isinstance(r, dict) and any(_is_non_empty(v) for v in r.values())]
        out_rows = []
        for r in imm_clean:
            out_rows.append(
                {
                    "vaccineName": _norm_str(r.get("vaccineName")),
                    "manufacturer": _norm_str(r.get("manufacturer")),
                    "lotNumber": _norm_str(r.get("lotNumber")),
                    "notes": _norm_str(r.get("notes")),
                    "dateOfDose": _norm_str(r.get("dateOfDose")),
                    "nextDueDoseDate": _norm_str(r.get("nextDueDoseDate")),
                    "doseNumber": int(_as_number(r.get("doseNumber"))),
                    "lastImmunizationPerformedBy": _norm_str(r.get("lastImmunizationPerformedBy")),
                }
            )
        out["immunizations"] = out_rows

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
    processed_pdf = preprocess_pdf(pdf_bytes) if settings.preprocess_pdf_enabled else pdf_bytes

    constraints = build_prompt_constraints()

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
{_IMMUNIZATION_GUIDANCE}
{_VISITPAD_ENUMS}

{constraints}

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
        except DeadlineExceeded as e:
            # A timeout signals systemic slowness/hang. Don't try the remaining
            # fallback models — that would stack N x the timeout and keep the OCR
            # slot held. Fail fast so the slot is released and the gate recovers.
            logger.warning("Gemini %s timed out (%.0fs) — aborting fallback chain", model_name, settings.gemini_timeout_seconds)
            raise
        except Exception as e:
            last_error = e
            logger.warning("Gemini %s failed: %s", model_name, e)
            continue
    if last_error:
        raise last_error
    return _parse_json_response("")
