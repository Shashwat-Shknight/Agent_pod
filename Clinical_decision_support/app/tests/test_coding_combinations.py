"""ICD-10-CM combination codes, CKD staging, word-boundary keywords and assessment-driven insights."""

from frontend import coding_rules
from frontend.encounter_pipeline import assessment_text, dedupe_code_results, get_detected_insights, get_record_insights


def item(code, term=""):
    return {"Extracted Condition": term or code, "Matched Disease/Injury": term or code, "ICD-10 Code": code}


def codes(items):
    return [entry["ICD-10 Code"] for entry in items]


def test_hypertension_with_ckd_uses_i12_and_keeps_the_stage():
    result = coding_rules.apply_combinations([item("I10"), item("N18.4")])
    assert codes(result) == ["I12.9", "N18.4"]
    assert "I.C.9.a.2" in result[0]["Combination Rule"]


def test_hypertension_with_ckd_stage_5_uses_i12_0():
    assert codes(coding_rules.apply_combinations([item("I10"), item("N18.5")])) == ["I12.0", "N18.5"]


def test_hypertension_heart_failure_and_ckd_use_i13():
    assert codes(coding_rules.apply_combinations([item("I10"), item("I50.9"), item("N18.30")])) == ["I13.0", "I50.9", "N18.30"]
    assert codes(coding_rules.apply_combinations([item("I10"), item("I50.22"), item("N18.6")]))[0] == "I13.2"


def test_hypertension_with_heart_failure_uses_i11_0():
    assert codes(coding_rules.apply_combinations([item("I10"), item("I50.9")])) == ["I11.0", "I50.9"]


def test_type_2_diabetes_with_ckd_uses_e11_22_and_drops_unspecified():
    assert codes(coding_rules.apply_combinations([item("E11.9"), item("N18.9"), item("N18.31")])) == ["E11.22", "N18.31"]
    assert codes(coding_rules.apply_combinations([item("E11.9"), item("E11.65")])) == ["E11.65"]


def test_no_rule_leaves_codes_unchanged():
    assert codes(coding_rules.apply_combinations([item("I10"), item("E78.5")])) == ["I10", "E78.5"]


def test_dedupe_applies_combinations():
    result = dedupe_code_results({"icd10": [item("I10"), item("I10"), item("N18.4")], "cpt": []})
    assert codes(result["icd10"]) == ["I12.9", "N18.4"]


def test_ckd_stage_and_esrd_are_specific():
    assert "Chronic kidney disease, stage 4 (severe)" in get_detected_insights("She has chronic kidney disease stage 4.")
    assert "Chronic kidney disease, stage 3a" in get_detected_insights("CKD stage 3a, stable creatinine.")
    assert "End stage renal disease" in get_detected_insights("Known ESRD on dialysis.")
    assert "Chronic Kidney Disease" in get_detected_insights("History of kidney disease.")


def test_keywords_start_at_a_word_boundary():
    assert "MRI" not in get_detected_insights("Primary care follow-up.")
    assert "Prediabetes" in get_detected_insights("Labs show prediabetes.")
    assert "Diabetes (Type 2)" not in get_detected_insights("Labs show pre-diabetes.")


def test_diabetic_neuropathy_is_coded_once():
    insights = get_detected_insights("Type 2 diabetes with neuropathy in both feet.")
    assert "Type 2 diabetes mellitus with diabetic polyneuropathy" in insights and "Peripheral Neuropathy" not in insights


def test_assessment_diagnoses_are_codable():
    note = "Subjective: follow-up.\nAssessment:\n1. Hypertension\n2. CKD stage 3b\nPlan: continue lisinopril."
    assert "CKD stage 3b" in assessment_text(note)
    insights = get_record_insights({"transcript": "Doctor: how is your kidney disease?", "summary": note})
    assert "Chronic kidney disease, stage 3b" in insights and "Chronic Kidney Disease" not in insights
    assert "Hypertension" in insights
