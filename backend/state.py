"""
PrescriptionState: in-memory state per session.
Phase 1: simple store of last extraction.
Phase 2: merge engine and new_additions.
"""
import json
from typing import Any

# Consultation form fields (session + end-of-session extraction)
CONSULTATION_FIELDS = [
    "chief_complaints",
    "hospital_name",
    "medical_history",
    "diagnosis",
    "medications",
    "tests_required",
    "imaging_required",
    "vaccines_required",
    "womens_health",
    "chronic_illness_lifestyle",
    "previous_medications",
    "previous_medical_procedure",
    "allergy_details",
    "family_history",
    "advice",
    "next_visit_in",
    "refer_to_doctor",
    "refer_to_hospital",
]

# Default structure for extraction: AI (legacy flat fields) + visitpad (structured) + new_additions
DEFAULT_STATE = {
    "AI": {f: "" for f in CONSULTATION_FIELDS},
    "visitpad": {
        "prescription": {
            "hospitalName": "",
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
    },
    "new_additions": [],
}

DEFAULT_CONTROL_STATE = {
    "ocr_enabled": True,
    "processing": False,
    "revision": 0,
}

# In-memory: session_id -> state dict
_states: dict[str, dict[str, Any]] = {}
_controls: dict[str, dict[str, Any]] = {}


def _fresh_structured_state() -> dict[str, Any]:
    return {
        "AI": {f: "" for f in CONSULTATION_FIELDS},
        "visitpad": json.loads(json.dumps(DEFAULT_STATE["visitpad"])),
        "new_additions": [],
    }


def _ensure_control(session_id: str) -> dict[str, Any]:
    if session_id not in _controls:
        _controls[session_id] = dict(DEFAULT_CONTROL_STATE)
    return _controls[session_id]


def get_control(session_id: str) -> dict[str, Any]:
    control = _ensure_control(session_id)
    return {
        "ocr_enabled": control["ocr_enabled"],
        "processing": control["processing"],
    }


def begin_ocr_job(session_id: str) -> tuple[bool, str, int]:
    """
    Start an OCR job for a session.
    Returns (allowed, reason, revision_snapshot).
    """
    control = _ensure_control(session_id)
    revision = control["revision"]
    if not control["ocr_enabled"]:
        return False, "stopped", revision
    if control["processing"]:
        return False, "busy", revision
    control["processing"] = True
    return True, "started", revision


def should_apply_ocr_result(session_id: str, revision: int) -> bool:
    control = _ensure_control(session_id)
    return control["ocr_enabled"] and control["revision"] == revision


def finish_ocr_job(session_id: str, revision: int) -> dict[str, Any]:
    control = _ensure_control(session_id)
    if control["revision"] == revision:
        control["processing"] = False
    return get_control(session_id)


def stop_ocr(session_id: str) -> dict[str, Any]:
    control = _ensure_control(session_id)
    control["ocr_enabled"] = False
    control["processing"] = False
    control["revision"] += 1
    return get_control(session_id)


def resume_ocr(session_id: str) -> dict[str, Any]:
    control = _ensure_control(session_id)
    control["ocr_enabled"] = True
    control["processing"] = False
    return get_control(session_id)


def clear_session_state(session_id: str) -> None:
    _states[session_id] = _fresh_structured_state()
    control = _ensure_control(session_id)
    control["processing"] = False
    control["revision"] += 1


def get_state(session_id: str) -> dict[str, Any]:
    if session_id not in _states:
        _states[session_id] = _fresh_structured_state()
    return _states[session_id].copy()


def set_state_phase1(session_id: str, extraction: dict[str, Any]) -> dict[str, Any]:
    """Phase 1: replace state with latest extraction (no merge)."""
    state = _fresh_structured_state()
    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else extraction
    for k in CONSULTATION_FIELDS:
        v = (ai or {}).get(k)
        state["AI"][k] = (v.strip() if isinstance(v, str) else str(v or "")) if v else ""
    # Preserve parse_error if model returned invalid JSON at some point
    if isinstance((ai or {}).get("parse_error"), str) and (ai or {}).get("parse_error"):
        state["AI"]["parse_error"] = (ai or {}).get("parse_error")
    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else None
    if isinstance(visitpad, dict):
        state["visitpad"] = visitpad
    _states[session_id] = state
    return state.copy()


def merge_extraction(session_id: str, extraction: dict[str, Any]) -> dict[str, Any]:
    """
    Phase 2: merge extraction into existing state. Only add/update; never clear a field.
    Returns merged state and sets new_additions for this round.
    """
    current = get_state(session_id)
    new_additions = []
    current_ai = current.get("AI") if isinstance(current.get("AI"), dict) else {}
    ai = extraction.get("AI") if isinstance(extraction.get("AI"), dict) else extraction
    for k in CONSULTATION_FIELDS:
        v = (ai or {}).get(k)
        val = (v.strip() if isinstance(v, str) else str(v or "")) if v else ""
        cur = (current_ai.get(k) or "").strip()
        if val and val != cur:
            current_ai[k] = val
            new_additions.append({"field": k, "value": val})
    current["AI"] = current_ai
    if isinstance((ai or {}).get("parse_error"), str) and (ai or {}).get("parse_error"):
        current_ai["parse_error"] = (ai or {}).get("parse_error")

    visitpad = extraction.get("visitpad") if isinstance(extraction.get("visitpad"), dict) else None
    if isinstance(visitpad, dict):
        current["visitpad"] = visitpad
    current["new_additions"] = new_additions
    _states[session_id] = current
    return current.copy()


def set_state_phase2(session_id: str, extraction: dict[str, Any]) -> dict[str, Any]:
    """Phase 2: merge and return state with new_additions."""
    return merge_extraction(session_id, extraction)
