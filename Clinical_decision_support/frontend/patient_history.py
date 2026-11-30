"""Longitudinal patient history: one pre-visit summary every agent shares.

Built only from the EHR chart (Snowflake EHR.SHEETS) - never inferred. It gives:
  * active problems, medications and allergies
  * vital-sign and lab trends (last three values and direction)
  * recent encounters, orders and their results
  * chronic conditions that carry a CMS-HCC category, for annual recapture
  * the account picture: prior claims and open patient balances

Uses: the Ambient Scribe screen (pre-visit summary), CDS (history-aware, still citation-grounded),
Coding (HCC recapture prompts) and Billing (account history).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from frontend import hcc

KEY_LABS = ("a1c", "ldl", "cholesterol", "creatinine", "egfr", "glucose", "hemoglobin", "potassium", "tsh", "albumin")
ACTIVE = {"active", "recurrence", "relapse", ""}


def _rows(chart: dict[str, Any] | None, sheet: str) -> list[dict[str, Any]]:
    return [row for row in ((chart or {}).get("records") or {}).get(sheet) or [] if isinstance(row, dict)]


def _date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        for fmt in ("%d/%m/%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    return None


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _direction(values: list[float]) -> str:
    if len(values) < 2 or values[-2] == 0:
        return "single value" if values else ""
    change = (values[-1] - values[-2]) / abs(values[-2])
    if change > 0.05:
        return "rising"
    if change < -0.05:
        return "falling"
    return "stable"


def _is_active(row: dict[str, Any], *fields: str) -> bool:
    return any(str(row.get(field) or "").strip().lower() in ACTIVE for field in fields if field in row) or not any(
        field in row for field in fields)


def build_history(chart: dict[str, Any] | None, *, exclude_encounter: str = "", today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    patient = (chart or {}).get("patient") or {}
    problems = [
        {"code": str(row.get("ICD_10_CM") or "").upper(), "name": str(row.get("Problem_Name") or ""),
         "onset": str(row.get("Onset_Date") or "")[:10]}
        for row in _rows(chart, "Problems") if _is_active(row, "Clinical_Status")
    ]
    medications = [
        {"name": str(row.get("Medication") or ""), "dose": str(row.get("Dose") or ""), "frequency": str(row.get("Frequency") or ""),
         "since": str(row.get("Start_Date") or "")[:10]}
        for row in _rows(chart, "Medications") if _is_active(row, "Status") and row.get("Medication")
    ]
    allergies = [
        {"substance": str(row.get("Substance") or ""), "reaction": str(row.get("Reaction") or ""), "severity": str(row.get("Severity") or "")}
        for row in _rows(chart, "Allergies") if _is_active(row, "Clinical_Status") and row.get("Substance")
    ]
    vitals = sorted((row for row in _rows(chart, "Vitals") if _date(row.get("Observed_Date"))), key=lambda row: _date(row["Observed_Date"]))
    bp = [(str(_date(row["Observed_Date"])), _number(row.get("Systolic_mmHg")), _number(row.get("Diastolic_mmHg")))
          for row in vitals if _number(row.get("Systolic_mmHg")) is not None][-3:]
    weights = [(str(_date(row["Observed_Date"])), _number(row.get("Weight_kg"))) for row in vitals if _number(row.get("Weight_kg"))][-3:]
    labs_by_test: dict[str, list[dict[str, Any]]] = {}
    for row in sorted((row for row in _rows(chart, "Labs") if _date(row.get("Result_Date"))), key=lambda row: _date(row["Result_Date"])):
        labs_by_test.setdefault(str(row.get("Test_Name") or row.get("LOINC_Code") or "Lab"), []).append(row)
    lab_trends = []
    for test, results in labs_by_test.items():
        recent = results[-3:]
        numeric = [_number(row.get("Result")) for row in recent]
        lab_trends.append({
            "test": test,
            "values": [{"date": str(_date(row["Result_Date"])), "value": row.get("Result"), "unit": str(row.get("Unit") or ""),
                        "flag": str(row.get("Flag") or "")} for row in recent],
            "direction": _direction([value for value in numeric if value is not None]),
            "key": any(word in test.lower() for word in KEY_LABS),
            "last_date": str(_date(recent[-1]["Result_Date"])),
        })
    lab_trends = sorted(lab_trends, key=lambda item: (not item["key"], -int(item["last_date"].replace("-", "") or 0)))
    encounters = sorted(
        (row for row in _rows(chart, "Encounters") if str(row.get("Encounter_ID")) != exclude_encounter and _date(row.get("Date"))),
        key=lambda row: _date(row["Date"]), reverse=True)
    recent_encounters = [
        {"id": str(row.get("Encounter_ID")), "date": str(_date(row["Date"])), "type": str(row.get("Type") or ""),
         "provider": str(row.get("Provider") or ""), "diagnosis": str(row.get("Primary_Diagnosis") or row.get("Primary_Diagnosis_Code") or ""),
         "status": str(row.get("Status") or "")}
        for row in encounters[:5]
    ]
    orders = sorted((row for row in _rows(chart, "Orders_Procedures") if str(row.get("Encounter_ID")) != exclude_encounter
                     and _date(row.get("Order_Date"))), key=lambda row: _date(row["Order_Date"]), reverse=True)
    recent_orders = [
        {"date": str(_date(row["Order_Date"])), "test": str(row.get("Order_Description") or ""), "status": str(row.get("Status") or ""),
         "result": str(row.get("Result_Value") or "")}
        for row in orders[:5]
    ]
    hcc_conditions = []
    for problem in problems:
        category = hcc.hcc_for(problem["code"])
        if category:
            hcc_conditions.append({**problem, "hcc": category, "label": hcc.label(category)})
    balances = [row for row in _rows(chart, "Patient_Balance") if str(row.get("Encounter_ID")) != exclude_encounter]
    open_balance = round(sum(max(0.0, _number(row.get("Delta_Patient_Balance")) or 0.0) for row in balances), 2)
    claims = [row for row in _rows(chart, "Billing_Claims") if str(row.get("Encounter_ID")) != exclude_encounter]
    return {
        "patient": {"name": str(patient.get("Legal_Name") or ""), "mrn": str(patient.get("MRN") or ""),
                    "dob": str(patient.get("DOB") or "")[:10], "sex": str(patient.get("Sex_at_Birth") or "")},
        "problems": problems,
        "medications": medications,
        "allergies": allergies,
        "blood_pressure": [{"date": d, "systolic": s, "diastolic": di} for d, s, di in bp],
        "bp_direction": _direction([s for _, s, _ in bp if s is not None]),
        "weight": [{"date": d, "kg": w} for d, w in weights],
        "labs": lab_trends[:8],
        "encounters": recent_encounters,
        "orders": recent_orders,
        "hcc_conditions": hcc_conditions,
        "claims_count": len({str(row.get("Claim_ID")) for row in claims}),
        "open_balance": open_balance,
        "as_of": today.isoformat(),
        "empty": not (problems or medications or allergies or bp or lab_trends or recent_encounters),
    }


def summary_text(history: dict[str, Any], max_chars: int = 1800) -> str:
    """Compact, factual history for an LLM prompt (no interpretation added)."""
    if not history or history.get("empty"):
        return "No prior history on file in the EHR."
    lines = []
    if history["problems"]:
        lines.append("Active problems: " + "; ".join(f"{p['name']} ({p['code']})" for p in history["problems"][:10]))
    if history["medications"]:
        lines.append("Current medications: " + "; ".join(f"{m['name']} {m['dose']} {m['frequency']}".strip() for m in history["medications"][:12]))
    lines.append("Allergies: " + ("; ".join(a["substance"] for a in history["allergies"]) or "none recorded (NKDA)"))
    if history["blood_pressure"]:
        lines.append("Blood pressure: " + ", ".join(f"{b['systolic']:g}/{b['diastolic']:g} ({b['date']})" for b in history["blood_pressure"]
                                                    if b["systolic"] is not None and b["diastolic"] is not None)
                     + (f" - {history['bp_direction']}" if history["bp_direction"] else ""))
    for lab in history["labs"][:6]:
        values = ", ".join(f"{v['value']}{(' ' + v['unit']) if v['unit'] else ''} ({v['date']})" for v in lab["values"])
        lines.append(f"{lab['test']}: {values}" + (f" - {lab['direction']}" if lab["direction"] not in {"", "single value"} else ""))
    if history["encounters"]:
        lines.append("Recent visits: " + "; ".join(f"{e['date']} {e['type']} - {e['diagnosis']}".strip(" -") for e in history["encounters"][:3]))
    text = "\n".join(lines)
    return text[:max_chars]


def recapture_candidates(history: dict[str, Any], coded_icd: list[str]) -> list[dict[str, Any]]:
    """Chronic HCC conditions on the problem list that this encounter has not coded yet (annual recapture).

    A condition may be coded only when this visit's note documents it (MEAT); the coder queries the clinician.
    """
    coded = {str(code).upper() for code in coded_icd}
    coded_hccs = {hcc.hcc_for(code) for code in coded if hcc.hcc_for(code)}
    candidates = []
    for condition in history.get("hcc_conditions") or []:
        if condition["code"] in coded or condition["hcc"] in coded_hccs:
            continue
        candidates.append(condition)
    return candidates
