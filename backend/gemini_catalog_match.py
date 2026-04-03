"""
Optional batch matcher: map visitpad medicine / lab test strings to catalog lines via Gemini.

Disabled by default (config.gemini_catalog_match_enabled). When disabled, callers use
``_match_csv_name`` only. No PDF — text-only call for lower latency than full OCR passes.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import google.generativeai as genai

logger = logging.getLogger(__name__)

_FALLBACK_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro")


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        if not x or x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out


def _parse_json_response(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            return json.loads(m.group(0))
        raise


def _call_gemini_text(model_name: str, prompt: str, api_key: str) -> str:
    genai.configure(api_key=api_key)
    safety_off = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    ]
    model = genai.GenerativeModel(model_name)
    response = model.generate_content(prompt, safety_settings=safety_off)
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


def _build_prompt(
    medicine_inputs: list[str],
    test_inputs: list[str],
    medicine_catalog: list[str],
    test_catalog: list[str],
) -> str:
    med_cat = "\n".join(f"  - {m}" for m in medicine_catalog) if medicine_catalog else "  (empty)"
    tst_cat = "\n".join(f"  - {t}" for t in test_catalog) if test_catalog else "  (empty)"
    med_in = json.dumps(medicine_inputs, ensure_ascii=False)
    tst_in = json.dumps(test_inputs, ensure_ascii=False)
    return f"""You align OCR-extracted medicine and lab test labels to fixed master lists.

Rules:
- Fix obvious OCR and spelling errors first (wrong letters, missing letters, common confusions), then pick the best catalog line. Example: "Solo" when context suggests paracetamol brand → map to the correct catalog drug name if present.
- Output catalog strings EXACTLY as they appear in the lists below (same spelling and capitalization).
- Map only the drug or test identity. Inputs may contain extra words or dose fragments; ignore dose/strength for choosing the row — those are stored in other fields.
- If nothing in the catalog is a reasonable match, use an empty string for "matched".
- Return ONLY valid JSON, no markdown fences, no commentary.

Medicine catalog ({len(medicine_catalog)} entries, one per line):
{med_cat}

Test catalog ({len(test_catalog)} entries, one per line):
{tst_cat}

Strings to match (medicines from visitpad — previous + current Rx):
{med_in}

Strings to match (lab tests from visitpad testsRequired — test and name fields):
{tst_in}

Output shape (same length and order as the two input arrays; each "input" must equal the corresponding list element exactly):
{{"medicines":[{{"input":"<string>","matched":"<exact catalog line or empty>"}}],"tests":[{{"input":"<string>","matched":"<exact catalog line or empty>"}}]}}
"""


def _rows_to_map(
    rows: Any,
    catalog: list[str],
) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(rows, list):
        return out
    cat_lower = {c.casefold(): c for c in catalog}
    for item in rows:
        if not isinstance(item, dict):
            continue
        key = (item.get("input") or "").strip() if isinstance(item.get("input"), str) else ""
        if not key:
            continue
        matched = item.get("matched")
        m = matched.strip() if isinstance(matched, str) else ""
        if not m:
            out[key] = ""
            continue
        canon = cat_lower.get(m.casefold())
        if canon is not None:
            out[key] = canon
            continue
        ml = m.casefold()
        for ref in catalog:
            rl = ref.casefold()
            if ml == rl or ml in rl or rl in ml:
                out[key] = ref
                break
        else:
            out[key] = m
    return out


def match_visitpad_names(
    medicine_inputs: list[str],
    test_inputs: list[str],
    medicine_catalog: list[str],
    test_catalog: list[str],
    *,
    api_key: str,
    model_name: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Returns (medicine_map, test_map): input string -> canonical catalog string or "".
    On any failure, returns ({}, {}) so callers fall back to fuzzy CSV matching.
    """
    meds = _dedupe_preserve([x.strip() for x in medicine_inputs if x and str(x).strip()])
    tests = _dedupe_preserve([x.strip() for x in test_inputs if x and str(x).strip()])
    if not meds and not tests:
        return {}, {}

    prompt = _build_prompt(meds, tests, medicine_catalog, test_catalog)
    models_to_try = [model_name] + [m for m in _FALLBACK_MODELS if m != model_name]
    last_err: Exception | None = None
    for mname in models_to_try:
        try:
            text = _call_gemini_text(mname, prompt, api_key)
            parsed = _parse_json_response(text)
            med_map = _rows_to_map(parsed.get("medicines"), medicine_catalog)
            test_map = _rows_to_map(parsed.get("tests"), test_catalog)
            return med_map, test_map
        except Exception as e:
            last_err = e
            logger.warning("Gemini catalog match (%s) failed: %s", mname, e)
            continue
    if last_err:
        logger.exception("Gemini catalog match exhausted fallbacks", exc_info=last_err)
    return {}, {}
