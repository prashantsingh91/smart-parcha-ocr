"""
Prescription field definitions: enum values, CSV-backed lookups, and prompt helpers.

The AI prompt references these so that extracted values match the exact enum/database
values expected by the downstream form (visitpad prescription).
"""
import csv
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent / "data"

# ---------------------------------------------------------------------------
# Enum definitions — sourced from frontend/backend form definitions
# ---------------------------------------------------------------------------

ENUMS = {
    "chiefComplaints.severity": ["mild", "moderate", "severe"],
    "chiefComplaints.durationUnit": ["hours", "days", "weeks", "months", "years"],
    "medicalHistory.chronicIllness": [
        "Type 2 Diabetes Mellitus",
        "Hypertension",
        "Asthma",
        "COPD",
        "Heart Disease",
        "Kidney Disease",
        "Other",
    ],
    "medicalHistory.smokingStatus": ["never", "former", "current"],
    "medicalHistory.alcoholDrinking": ["Former", "Current", "Never"],
    "medicalHistory.dietType": [
        "Vegetarian",
        "Eggetarian",
        "Pescatarian",
        "Vegan",
        "Non - Vegetarian",
    ],
    "medicalHistory.allergyDetails.severity": ["mild", "moderate", "severe"],
    "diagnosis.certainty": ["confirmed", "presumed"],
    "medicines.type": ["Tab", "Cap", "Syrup", "Injection", "Ointment", "Drops"],
    "medicines.frequency": ["Once Daily", "Twice Daily", "Thrice Daily"],
    "medicines.sos": ["After Meals", "Empty Stomach", "At Bedtime", "SOS"],
    "medicines.route": ["Oral", "IV", "IM"],
    "medicines.method": ["Chew", "Suck", "Swallow", "Swish and Swallow"],
    "testsRequired.status": ["pending", "completed", "cancelled"],
    "imagingRequired.name": [
        "X-Ray",
        "CT Scan",
        "MRI",
        "Ultrasound",
        "PET Scan",
        "Mammogram",
        "Bone Density Scan",
        "T.B.",
    ],
    "imagingRequired.status": ["pending", "completed", "cancelled"],
    "vaccinesRequired.name": [
        "BCG",
        "DPT",
        "MMR",
        "Polio",
        "Hepatitis B",
        "Tetanus",
        "Influenza",
        "Pneumococcal",
    ],
    "vaccinesRequired.status": ["pending", "completed", "cancelled"],
    "carePlan.nextVisitUnit": ["Days", "Weeks", "Months"],
    "physicalActivity.exerciseType": [
        "Walking",
        "Jogging",
        "Running",
        "Cycling",
        "Yoga",
        "Gym/Weight Training",
        "Swimming",
        "Stretching Exercise",
    ],
    "womensHealth.menopause": ["Not Applicable", "Perimenopause", "Postmenopause"],
    "womensHealth.pregnancyStatus": [
        "No Pregnancy",
        "Currently Pregnant",
        "Pregnancy with Live Birth's",
        "Pregnancy with Miscarriage",
        "Pregnancy with Abortion",
        "Pregnancy with Stillbirth",
        "Other",
    ],
    "immunizations.vaccineName": [
        "BCG",
        "Hepatitis B",
        "DPT (Diphtheria, Pertussis, Tetanus)",
        "Polio (OPV/IPV)",
        "Hib (Haemophilus influenzae type b)",
        "PCV (Pneumococcal Conjugate Vaccine)",
        "Rotavirus",
        "MMR (Measles, Mumps, Rubella)",
        "Varicella (Chickenpox)",
        "Hepatitis A",
        "Typhoid",
        "Japanese Encephalitis",
        "Meningococcal",
        "HPV (Human Papillomavirus)",
        "Influenza",
        "COVID-19",
        "Other",
    ],
    "immunizations.manufacturer": [
        "Serum Institute of India",
        "Bharat Biotech",
        "Indian Immunologicals",
        "Biological E",
        "Haffkine Bio-Pharmaceutical",
        "Panacea Biotec",
        "Shantha Biotechnics",
        "GSK",
        "Sanofi Pasteur",
        "Pfizer",
        "Other",
    ],
}

# ---------------------------------------------------------------------------
# CSV-backed lookups (loaded once at first access)
# ---------------------------------------------------------------------------

_medicines_cache: list[str] | None = None
_tests_cache: list[str] | None = None


def _load_csv_column(filepath: Path, column: str) -> list[str]:
    """Load a single column from a CSV file, skipping empty rows."""
    values: list[str] = []
    try:
        with open(filepath, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                val = (row.get(column) or "").strip()
                if val:
                    values.append(val)
    except FileNotFoundError:
        logger.warning("CSV not found: %s", filepath)
    return values


def get_medicine_names() -> list[str]:
    global _medicines_cache
    if _medicines_cache is None:
        _medicines_cache = _load_csv_column(DATA_DIR / "medicines.csv", "name")
    return _medicines_cache


def get_test_names() -> list[str]:
    global _tests_cache
    if _tests_cache is None:
        _tests_cache = _load_csv_column(DATA_DIR / "tests.csv", "test_name")
    return _tests_cache


# ---------------------------------------------------------------------------
# Prompt constraint text
# ---------------------------------------------------------------------------

def build_enum_constraints_text() -> str:
    """Build a human-readable block listing all enum constraints for the prompt.

    This text is appended to the Gemini OCR prompt so the model outputs values
    that exactly match the enums/database entries used by the downstream form.
    """
    lines = [
        "IMPORTANT — VALUE CONSTRAINTS",
        "When you recognise any of the following field types in the handwriting, "
        "you MUST use the exact value from the corresponding list below. "
        "Do NOT paraphrase, abbreviate, or invent alternatives.",
        "",
        "Enum fields (use one of these exact strings):",
    ]

    for field_path, values in ENUMS.items():
        quoted = ", ".join(f'"{v}"' for v in values)
        lines.append(f"  {field_path}: [{quoted}]")

    lines.append("")
    lines.append(
        "Database-backed fields (match the closest entry from the reference list):"
    )
    lines.append("")

    medicine_names = get_medicine_names()
    if medicine_names:
        lines.append("  Medicine names (for the medications field):")
        lines.append(f"    [{', '.join(medicine_names)}]")
    else:
        lines.append("  Medicine names: free text (no reference list available)")

    lines.append("")

    test_names = get_test_names()
    if test_names:
        lines.append("  Test names (for the tests_required field):")
        lines.append(f"    [{', '.join(test_names)}]")
    else:
        lines.append("  Test names: free text (no reference list available)")

    return "\n".join(lines)
