"""
CSV-backed reference data and prompt constraint builder.

Loads medicine and test names from CSVs so the Gemini prompt can guide the AI
to output values matching the actual database entries. Enum allowed-values are
also listed here for prompt injection (the post-processing normalisation in
ocr.py remains the safety net).
"""
import csv
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"

# ---------------------------------------------------------------------------
# CSV-backed lookups (loaded once at first access, then cached)
# ---------------------------------------------------------------------------

_medicines_cache: list[str] | None = None
_tests_cache: list[str] | None = None


def _load_csv_column(filepath: Path, column: str) -> list[str]:
    """Load a single column from a CSV, skipping blanks."""
    values: list[str] = []
    try:
        with open(filepath, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                val = (row.get(column) or "").strip()
                if val:
                    values.append(val)
    except FileNotFoundError:
        logger.warning("CSV not found: %s", filepath)
    return values


def get_medicine_names() -> list[str]:
    global _medicines_cache
    if _medicines_cache is None:
        _medicines_cache = _load_csv_column(DATA_DIR / "medicines_updated.csv", "name")
    return _medicines_cache


def get_test_names() -> list[str]:
    global _tests_cache
    if _tests_cache is None:
        _tests_cache = _load_csv_column(DATA_DIR / "tests.csv", "test_name")
    return _tests_cache


# ---------------------------------------------------------------------------
# Prompt constraint block
# ---------------------------------------------------------------------------

def build_prompt_constraints() -> str:
    """Return a text block listing enum allowed-values and CSV reference lists.

    This is appended to the Gemini prompt so the model can pick exact values
    rather than paraphrasing.  Post-processing in ``_clean_visitpad_into_template``
    still normalises, but getting it right at the prompt level reduces mismatches.
    """
    lines = [
        "ALLOWED VALUES — use these exact strings where applicable.",
        "",
        "Enum fields:",
        '  severity (chiefComplaints / allergyDetails): "mild", "moderate", "severe"',
        '  durationUnit: "hours", "days", "weeks", "months", "years"',
        '  chronicIllness: "Type 2 Diabetes Mellitus", "Hypertension", "Asthma", "COPD", "Heart Disease", "Kidney Disease", "Other"',
        '  smokingStatus: "never", "former", "current"',
        '  alcoholDrinking: "Former", "Current", "Never"',
        '  dietType: "Vegetarian", "Eggetarian", "Pescatarian", "Vegan", "Non - Vegetarian"',
        '  diagnosis.certainty: "confirmed", "presumed"',
        '  medicines.type / previousMedication.type: "Tab", "Cap", "Syrup", "Injection", "Ointment", "Drops"',
        '  frequency: "Once Daily", "Twice Daily", "Thrice Daily"',
        '  sos / TOA: "After Meals", "Empty Stomach", "At Bedtime", "SOS"',
        '  route: "Oral", "IV", "IM"',
        '  method: "Chew", "Suck", "Swallow", "Swish and Swallow"',
        '  status (tests/imaging/vaccines): "pending", "completed", "cancelled"',
        '  carePlan.nextVisitUnit: "Days", "Weeks", "Months"',
        '  exerciseType items: "Walking", "Jogging", "Running", "Cycling", "Yoga", "Gym/Weight Training", "Swimming", "Stretching Exercise"',
        '  menopause: "Not Applicable", "Perimenopause", "Postmenopause"',
        '  pregnancyStatus: "No Pregnancy", "Currently Pregnant", "Pregnancy with Live Birth\'s", "Pregnancy with Miscarriage", "Pregnancy with Abortion", "Pregnancy with Stillbirth", "Other"',
        '  immunizations.vaccineName: "BCG", "Hepatitis B", "DPT (Diphtheria, Pertussis, Tetanus)", "Polio (OPV/IPV)", "Hib (Haemophilus influenzae type b)", "PCV (Pneumococcal Conjugate Vaccine)", "Rotavirus", "MMR (Measles, Mumps, Rubella)", "Varicella (Chickenpox)", "Hepatitis A", "Typhoid", "Japanese Encephalitis", "Meningococcal", "HPV (Human Papillomavirus)", "Influenza", "COVID-19", "Other"',
        '  immunizations.manufacturer: "Serum Institute of India", "Bharat Biotech", "Indian Immunologicals", "Biological E", "Haffkine Bio-Pharmaceutical", "Panacea Biotec", "Shantha Biotechnics", "GSK", "Sanofi Pasteur", "Pfizer", "Other"',
        "",
        "Database reference lists — pick the closest match from these when you",
        "recognise a medicine or test name in the handwriting:",
        "",
    ]

    meds = get_medicine_names()
    if meds:
        lines.append(f"  Medicine names ({len(meds)} entries):")
        lines.append(f"    {', '.join(meds)}")
    else:
        lines.append("  Medicine names: (no reference list available — use free text)")

    lines.append("")

    tests = get_test_names()
    if tests:
        lines.append(f"  Test names ({len(tests)} entries):")
        lines.append(f"    {', '.join(tests)}")
    else:
        lines.append("  Test names: (no reference list available — use free text)")

    return "\n".join(lines)
