"""Encounter coding and billing logic (no page rendering).

Turns transcripts into clinical insights, matches ICD-10/CPT codes (backend first,
local matcher as fallback), and decides which CPT lines are billable and how they price.
"""

import math
import re

from frontend import coding_rules
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

from frontend.api_client import HealthcareApiClient
from frontend.chargemaster import _configured_path as configured_chargemaster_path
from frontend.chargemaster import build_cpt_bill_rows, charge_sheet_item, supplemental_item
from frontend.settings import PROJECT_ROOT

try:
    from cpt_coder import (
        classify_medical_item,
        classify_procedure_status,
        extract_performed_procedures,
        get_cpt_candidate_sets,
        get_cpt_codes,
        infer_documented_procedures,
        is_explicitly_performed,
    )
    from icd10_coder import get_icd10_candidate_sets, get_icd10_codes
    from code_matcher import ct_body_site
except ModuleNotFoundError:
    ct_body_site = lambda _documentation: None  # noqa: E731
    classify_medical_item = None
    classify_procedure_status = None
    extract_performed_procedures = None
    get_cpt_candidate_sets = None
    get_cpt_codes = None
    infer_documented_procedures = None
    get_icd10_candidate_sets = None
    get_icd10_codes = None
    is_explicitly_performed = None


def lexicon():
    """The clinical_lexicon rule pack: keyword -> concept map, manual insight options, coding terms."""
    from app.rules import packs

    return packs.load_pack("clinical_lexicon")


def master_insights():
    return list(lexicon()["manual_insight_options"])


def __getattr__(name):
    if name == "MASTER_INSIGHTS":
        return master_insights()
    raise AttributeError(name)


def _keyword_pattern(keyword):
    # Starts at a word boundary ("mri" must not match inside "primary"); prefixes such as "smok" still match "smoker".
    return re.compile(r"(?<![a-z0-9])" + re.escape(keyword))


def get_detected_insights(transcript_text):
    text = (transcript_text or "").lower()
    keyword_map = lexicon()["insight_keywords"]
    insights = list(
        dict.fromkeys(value for keyword, value in keyword_map.items()
                      if _keyword_pattern(keyword).search(text) and _has_affirmed_mention(text, keyword))
    )
    return _specific_ckd(_specific_diabetes(insights, text), text)


# A mention is negated when a cue sits in the few words before it, in the same clause
# ("denies chest pain", "no fever or cough"). "History of" is NOT a negation: chronic conditions are active.
_NEGATION_CUE = re.compile(
    r"\b(?:no|not|denies|denied|deny|without|negative for|free of|never had|rules? out|ruled out|family history of|"
    r"at risk (?:of|for)|risk of|screening for|to prevent|(?:mother|father|sister|brother|sibling|grandmother|grandfather)s?\W+(?:has|had))\b"
    r"(?:\W+\w+){0,4}\W*$"
)
_CLAUSE_BREAK = re.compile(r"[.;:!?\n]|\bbut\b|\bhowever\b")
# A new subject after the cue ends it: "mother has asthma and I have asthma" - the second mention is the patient's.
_SUBJECT_SWITCH = re.compile(r"\b(?:i|i'm|i've|he|she|patient|pt)\b")
_SENTENCE_END = re.compile(r"[.!?\n]")


def _has_affirmed_mention(text, keyword):
    """True when at least one mention of `keyword` is not negated within its clause."""
    for match in _keyword_pattern(keyword).finditer(text):
        sentence_end = _SENTENCE_END.search(text, match.end())
        if sentence_end and sentence_end.group() == "?" and sentence_end.start() - match.end() <= 60:
            continue  # a question ("Any chest pain?") is not a finding; the answer decides
        before = text[max(0, match.start() - 80) : match.start()]
        clause = _CLAUSE_BREAK.split(before)[-1]
        cue = _NEGATION_CUE.search(clause)
        if not cue:
            return True
        words_after_cue = clause[cue.start() :].split(None, 1)[1:]  # drop the cue's first word ("mother", "no", ...)
        if words_after_cue and _SUBJECT_SWITCH.search(words_after_cue[0]):
            return True
    return False


DIABETES_WITH_NEUROPATHY = "Type 2 diabetes mellitus with diabetic polyneuropathy"
DIABETES_WITH_HYPERGLYCEMIA = "Type 2 diabetes mellitus with hyperglycemia"
_HYPERGLYCEMIA = re.compile(
    r"\buncontrolled\b|\bpoorly controlled\b|\bhyperglyc|\bhigh (?:blood )?sugars?\b|\bsugars? (?:are|is|have been|has been|running) (?:\w+ )?high\b"
)


def _specific_diabetes(insights, text):
    """Replace the generic diabetes insight with the documented complication (E11.42 / E11.65 rather than E11.9)."""
    if "Diabetes (Type 2)" in insights and "Prediabetes" in insights and not re.search(r"(?<!pre)(?<!pre-)diabet", text):
        insights = [item for item in insights if item != "Diabetes (Type 2)"]  # "pre-diabetes" is not diabetes
    if "Diabetes (Type 2)" not in insights:
        return insights
    specific = []
    if re.search(r"\bneuropath", text):
        specific.append(DIABETES_WITH_NEUROPATHY)
        insights = [item for item in insights if item != "Peripheral Neuropathy"]  # coded once, as the diabetic complication
    if _HYPERGLYCEMIA.search(text):
        specific.append(DIABETES_WITH_HYPERGLYCEMIA)
    if not specific:
        return insights
    position = insights.index("Diabetes (Type 2)")
    return insights[:position] + specific + insights[position + 1 :]


CKD_STAGE_LABELS = {
    "1": "Chronic kidney disease, stage 1",
    "2": "Chronic kidney disease, stage 2 (mild)",
    "3": "Chronic kidney disease, stage 3 unspecified",
    "3a": "Chronic kidney disease, stage 3a",
    "3b": "Chronic kidney disease, stage 3b",
    "4": "Chronic kidney disease, stage 4 (severe)",
    "5": "Chronic kidney disease, stage 5",
    "esrd": "End stage renal disease",
}
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iiia": "3a", "iiib": "3b", "iv": "4", "v": "5"}
_CKD_STAGE = re.compile(
    r"(?:ckd|kidney disease)\W+(?:\w+\W+){0,3}?stage\s*(3a|3b|iiia|iiib|iv|v|iii|ii|i|[1-5])\b"
    r"|stage\s*(3a|3b|iiia|iiib|iv|v|iii|ii|i|[1-5])\s+(?:ckd|chronic kidney|kidney disease)"
)


def _specific_ckd(insights, text):
    """Replace generic CKD with the documented stage (N18.4 rather than N18.9); ESRD is N18.6."""
    if "Chronic Kidney Disease" not in insights:
        return insights
    if re.search(r"\besrd\b|end[- ]stage renal", text):
        stage = "esrd"
    else:
        match = _CKD_STAGE.search(text)
        if not match:
            return insights
        raw = (match.group(1) or match.group(2)).lower()
        stage = _ROMAN.get(raw, raw)
    position = insights.index("Chronic Kidney Disease")
    return insights[:position] + [CKD_STAGE_LABELS[stage]] + insights[position + 1 :]


_ASSESSMENT = re.compile(r"(?is)\bassessment(?:\s*(?:and|&)\s*plan)?\s*:?\s*\n?(.*?)(?=\n\s*(?:plan|objective|subjective)\s*:|\Z)")


def assessment_text(note):
    """The Assessment section of the SOAP note - the clinician's diagnoses, the coder's primary source."""
    match = _ASSESSMENT.search(note or "")
    return match.group(1).strip() if match else ""


# Insight labels shown to clinicians -> wording that matches the official ICD-10-CM description.
def coding_term(item):
    return (lexicon().get("coding_terms") or {}).get(item, item)


def get_record_insights(record):
    """Codable concepts from the transcript, the note's Assessment (diagnoses the clinician documented) and manual picks."""
    transcript_insights = get_detected_insights(record.get("transcript", ""))
    assessment_insights = get_detected_insights(assessment_text(record.get("summary", "")))
    # A staged/specified diagnosis in the note supersedes the generic one from the conversation.
    specific = set(assessment_insights) - set(transcript_insights)
    if specific & set(CKD_STAGE_LABELS.values()):
        transcript_insights = [item for item in transcript_insights if item != "Chronic Kidney Disease"]
    manual_insights = record.get("manual_insights", [])
    return list(
        dict.fromkeys(
            transcript_insights + assessment_insights + [item for item in manual_insights if item != "None"]
            + ["Established Patient Office Visit"]
        )
    )


def is_documented_cpt_candidate(item, documentation):
    """Return True for CPT suggestions that are documented in the note, even if not yet performed."""
    if not documentation or not str(documentation).strip():
        return False
    if "office visit" in str(item).lower():
        return True  # the documented encounter itself is the evidence for the E/M visit
    if not is_explicitly_performed:
        return False
    status = classify_procedure_status(*_procedure_status_inputs(item, documentation)) if classify_procedure_status else "unknown"
    return status in {"performed", "ordered_not_performed", "planned", "recommended", "discussed"}


def is_chest_xray_multi_view_documented(documentation):
    normalized = str(documentation or "").lower()
    mentions_chest_xray = re.search(r"\bchest\s+(?:x\s*[- ]?\s*ray|radiographs?)\b", normalized)
    mentions_views = re.search(r"\b(?:1\s*(?:-|to)\s*2|two|2)\s*[- ]?\s*views?\b", normalized)
    return bool(mentions_chest_xray and mentions_views)


def get_code_suggestions(insights, documentation=None):
    """Return separate ICD/CPT suggestions, using documentation context when supplied."""
    st.session_state.code_generation_error = ""

    if classify_medical_item is None or get_icd10_codes is None or get_cpt_codes is None:
        st.session_state.code_generation_error = (
            "code_matcher.py could not be imported. Keep code_matcher.py either in the "
            "frontend package or in the same directory as this Streamlit file."
        )
        return {"icd10": [], "cpt": []}

    candidates = list(dict.fromkeys(coding_term(str(item).strip()) for item in insights if item and item != "None"))
    if not candidates:
        st.session_state.code_generation_error = "No codable clinical insights were detected."
        return {"icd10": [], "cpt": []}

    icd_items = []
    cpt_items = []
    classification_errors = []

    procedure_terms = (
        "test",
        "x-ray",
        "x ray",
        "scan",
        "mri",
        "ultrasound",
        "blood",
        "cbc",
        "a1c",
        "hba1c",
        "procedure",
        "office visit",
    )

    for item in candidates:
        try:
            item_type = str(classify_medical_item(item) or "").strip().lower()
        except Exception as error:
            classification_errors.append(f"{item}: {error}")
            item_type = ""

        if item.lower().startswith(DIAGNOSIS_PREFIXES):
            icd_items.append(item)
        elif item_type in {"cpt", "hcpcs", "procedure"}:
            cpt_items.append(item)
        elif item_type in {"icd10", "icd-10", "icd", "diagnosis"}:
            icd_items.append(item)
        elif any(term in item.lower() for term in procedure_terms):
            cpt_items.append(item)
        else:
            # Diagnoses, symptoms, and risk factors should be evaluated for ICD-10.
            icd_items.append(item)

    if documentation and infer_documented_procedures:
        cpt_items.extend(infer_documented_procedures(documentation))
    cpt_items = list(dict.fromkeys(cpt_items))

    try:
        if is_chest_xray_multi_view_documented(documentation):
            cpt_items = [item for item in cpt_items if "chest x-ray" not in item.lower() and "chest x ray" not in item.lower()]
            cpt_items.append("Chest x ray 2 views")
        if documentation is not None and get_icd10_candidate_sets and get_cpt_candidate_sets:
            evidence = {item: documentation for item in icd_items}
            icd_details = get_icd10_candidate_sets(icd_items, threshold=80, evidence_by_term=evidence)
            icd_results = [
                {
                    "Extracted Condition": item["term"],
                    "Matched Disease/Injury": item["selected_description"],
                    "ICD-10 Code": item["selected_code"],
                }
                for item in icd_details
                if item["status"] == "suggested"
            ]
            performed_cpt_items = [item for item in cpt_items if is_documented_cpt_candidate(item, documentation)]
            cpt_details = get_cpt_candidate_sets(performed_cpt_items, documentation, threshold=80)
            cpt_results = [
                {
                    "Extracted Procedure": item["term"],
                    "Matched Procedure/Service": item["selected_description"],
                    "CPT/HCPCS Code": item["selected_code"],
                }
                for item in cpt_details
                if item["status"] == "suggested"
            ]
        else:
            icd_results = get_icd10_codes(icd_items, threshold=80) if icd_items else []
            cpt_results = get_cpt_codes(cpt_items, threshold=80) if cpt_items else []
    except Exception as error:
        st.session_state.code_generation_error = f"Code matching failed: {error}"
        return {"icd10": [], "cpt": []}

    if classification_errors:
        st.session_state.code_generation_error = "Some items could not be classified automatically: " + "; ".join(
            classification_errors
        )
    elif not icd_results and not cpt_results:
        st.session_state.code_generation_error = (
            "The matcher loaded correctly, but no entries met the 80% similarity threshold. "
            "Check the terms and code datasets loaded by code_matcher.py."
        )

    return dedupe_code_results({"icd10": icd_results or [], "cpt": cpt_results or []})


def dedupe_code_results(results):
    """One suggestion per code (the same service can be found from two wordings), then ICD-10-CM combination rules."""
    if not isinstance(results, dict):
        return results
    deduped = dict(results)
    for kind, field in (("icd10", "ICD-10 Code"), ("cpt", "CPT/HCPCS Code")):
        seen, kept = set(), []
        for item in results.get(kind) or []:
            code = str(item.get(field) or "").strip().upper() if isinstance(item, dict) else ""
            if code and code in seen:
                continue
            seen.add(code)
            kept.append(item)
        deduped[kind] = kept
    deduped["icd10"] = coding_rules.apply_combinations(deduped.get("icd10") or [])
    return deduped


DIAGNOSIS_PREFIXES = ("aftercare", "presence of", "encounter for", "personal history of", "status post")


def get_backend_code_suggestions(insights, documentation=""):
    """Use the backend coding contract, falling back to the local matcher offline."""
    try:
        procedures = []
        conditions = []
        procedure_terms = (
            "test",
            "x-ray",
            "x ray",
            "scan",
            "mri",
            "ultrasound",
            "blood",
            "cbc",
            "a1c",
            "hba1c",
            "procedure",
            "office visit",
            "therapy",
            "injection",
            "surgery",
            "biopsy",
            "endoscopy",
            "evaluation",
        )
        for item in map(coding_term, insights):
            item_type = str(classify_medical_item(item) or "").lower()
            if item.lower().startswith(DIAGNOSIS_PREFIXES):
                conditions.append(item)  # Z-code wording ("Aftercare following ... surgery") is a diagnosis, not a procedure
            elif item_type in {"cpt", "hcpcs", "procedure"} or any(term in item.lower() for term in procedure_terms):
                procedures.append(item)
            else:
                conditions.append(item)
        site = ct_body_site(documentation)
        if site == "head":
            procedures.append("CT scan of head without contrast")
        elif site == "chest":
            procedures.append("CT scan of chest")
        if is_chest_xray_multi_view_documented(documentation):
            procedures = [item for item in procedures if "chest x-ray" not in item.lower() and "chest x ray" not in item.lower()]
            procedures.append("Chest x ray 2 views")
        return dedupe_code_results(HealthcareApiClient().match_codes(conditions, procedures, documentation))
    except (RuntimeError, requests.exceptions.HTTPError):
        return get_code_suggestions(insights, documentation)


def get_code_results_signature(insights, transcript):
    """Key cached suggestions on both the detected insights and the transcript text."""
    normalized_insights = tuple(str(item).strip() for item in (insights or []) if item and item != "None")
    normalized_transcript = (transcript or "").strip()
    return normalized_insights, normalized_transcript


def filter_billing_eligible_cpt_results(cpt_results, documentation):
    """Keep only API/local CPT candidates explicitly performed in this encounter."""
    billing_eligible_cpt_results = []
    excluded_nonperformed_count = 0
    unverifiable_count = 0

    for candidate in cpt_results or []:
        if not isinstance(candidate, dict):
            unverifiable_count += 1
            continue

        source_procedure = candidate.get("Extracted Procedure")
        if not isinstance(source_procedure, str) or not source_procedure.strip():
            unverifiable_count += 1
            continue

        status_procedure, status_documentation = _procedure_status_inputs(source_procedure, documentation)
        status = classify_procedure_status(status_procedure, status_documentation) if classify_procedure_status else "unknown"
        if status == "unknown":
            unverifiable_count += 1
        elif is_explicitly_performed and is_explicitly_performed(status_procedure, status_documentation):
            billing_eligible_cpt_results.append(candidate)
        else:
            excluded_nonperformed_count += 1

    return (
        billing_eligible_cpt_results,
        excluded_nonperformed_count,
        unverifiable_count,
    )


def _procedure_status_inputs(procedure, documentation):
    status_procedure = re.sub(r"\bwithout\s+contrast\b", "", str(procedure or ""), flags=re.IGNORECASE)
    status_documentation = re.sub(r"\bwithout\s+contrast\b", "", str(documentation or ""), flags=re.IGNORECASE)
    return status_procedure, status_documentation


def prepare_billing_lines(cpt_results, documentation, encounter_date=None, encounter_type=None):
    billing_eligible_cpt_results, excluded_count, unverifiable_count = filter_billing_eligible_cpt_results(
        cpt_results, documentation
    )
    if billing_eligible_cpt_results:
        billing_rows = (
            build_cpt_bill_rows(billing_eligible_cpt_results, encounter_date)
            if encounter_type is None
            else build_cpt_bill_rows(billing_eligible_cpt_results, encounter_date, encounter_type)
        )
    else:
        billing_rows = []
    return billing_eligible_cpt_results, excluded_count, unverifiable_count, billing_rows


def normalize_billing_code(value):
    return re.sub(r"[\s.-]", "", str(value or "").strip()).upper()


def normalize_estimate_quantity(value):
    try:
        quantity = float(value)
    except (TypeError, ValueError, OverflowError):
        return 1
    if not math.isfinite(quantity) or quantity <= 0:
        return 1
    return int(quantity) if quantity.is_integer() else quantity


@st.cache_data(show_spinner=False)
def load_chargemaster_department_map(file_path, sheet_name):
    path = Path(file_path)
    if not path.is_file():
        return {}
    try:
        frame = pd.read_excel(path, sheet_name=sheet_name, header=3, dtype=str, keep_default_na=False, engine="openpyxl")
    except (OSError, ValueError, ImportError):
        return {}
    code_column = next(
        (column for column in frame.columns if re.sub(r"[^a-z0-9]", "", str(column).lower()) in {"cpthcpcs", "cpthcpcscode"}),
        None,
    )
    department_column = next((column for column in frame.columns if str(column).strip().casefold() == "department"), None)
    if code_column is None or department_column is None:
        return {}
    departments = {}
    for _, row in frame.iterrows():
        code = normalize_billing_code(row.get(code_column))
        department = str(row.get(department_column) or "").strip()
        if code and department:
            departments.setdefault(code, department)
    return departments


def select_cpt_results_for_bill(cpt_results, selected_codes):
    selected = {normalize_billing_code(code) for code in selected_codes or []}
    results = []
    included = set()
    for candidate in cpt_results or []:
        if not isinstance(candidate, dict):
            continue
        code = normalize_billing_code(candidate.get("CPT/HCPCS Code"))
        if code in selected and code not in included:
            results.append(candidate)
            included.add(code)
    return results


def build_estimated_hospital_bill(cpt_results, encounter_type):
    candidates_by_code = {}
    for candidate in cpt_results or []:
        if not isinstance(candidate, dict):
            continue
        raw_code = str(candidate.get("CPT/HCPCS Code") or "").strip()
        normalized_code = normalize_billing_code(raw_code)
        if not raw_code or not normalized_code:
            continue
        raw_quantity = candidate.get("quantity", candidate.get("Quantity"))
        quantity_is_explicit = raw_quantity is not None and str(raw_quantity).strip() != ""
        existing = candidates_by_code.get(normalized_code)
        if existing is None:
            candidates_by_code[normalized_code] = {
                **candidate,
                "CPT/HCPCS Code": raw_code,
                "quantity": normalize_estimate_quantity(raw_quantity),
                "quantity_explicit": quantity_is_explicit,
            }
        elif quantity_is_explicit and not existing.get("quantity_explicit"):
            existing["quantity"] = normalize_estimate_quantity(raw_quantity)
            existing["quantity_explicit"] = True

    candidates = list(candidates_by_code.values())
    encounter_key = "IPD" if str(encounter_type).upper() in {"IPD", "INPATIENT"} else "OPD"
    pricing_rows = build_cpt_bill_rows(candidates, encounter_type=encounter_key)
    sheet_name = "IPD Charges" if encounter_key == "IPD" else "OPD Charges"
    chargemaster_path = configured_chargemaster_path()
    departments = load_chargemaster_department_map(
        str(chargemaster_path or PROJECT_ROOT / "Original_Hospital_IPD_OPD_Charges_200_Demo.xlsx"),
        sheet_name,
    )
    table_rows = []
    total = 0.0
    unpriced_codes = []
    for row in pricing_rows:
        code = str(row.get("CPT/HCPCS Code", ""))
        quantity = normalize_estimate_quantity(row.get("Quantity", 1))
        unit_value = row.get("Estimated Rate", "Not available")
        try:
            unit_charge = float(unit_value)
        except (TypeError, ValueError):
            unit_charge = None
        if row.get("Rate Source Status") == "Found" and unit_charge is not None:
            gross_charge = round(quantity * unit_charge, 2)
            total += gross_charge
            pricing_status = "Priced"
            unit_display = f"${unit_charge:,.2f}"
            gross_display = f"${gross_charge:,.2f}"
        else:
            gross_charge = None
            pricing_status = "Unpriced"
            unit_display = "Unpriced"
            gross_display = "Unpriced"
            unpriced_codes.append(code)
        table_rows.append(
            {
                "CPT/HCPCS Code": code,
                "Service Description": row.get("Procedure Description", "Not specified"),
                "Department": (charge_sheet_item(code, encounter_key) or {}).get("department")
                or departments.get(normalize_billing_code(code))
                or (supplemental_item(code) or {}).get("department")
                or "Not specified",
                "Quantity": quantity,
                "Unit Charge": unit_display,
                "Gross Charge": gross_display,
                "Pricing Status": pricing_status,
            }
        )
    return table_rows, round(total, 2), list(dict.fromkeys(unpriced_codes))
