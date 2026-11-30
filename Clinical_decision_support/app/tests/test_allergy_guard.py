"""Deterministic allergy guard on CDS output and on the review-screen medication check."""

from app.agent import allergy_guard, grounding

PASSAGES = {
    1: "Thiazide diuretics such as hydrochlorothiazide lower blood pressure and are first-line therapy for hypertension.",
    2: "Amoxicillin is first-line therapy for acute bacterial sinusitis in adults.",
}


def test_allergies_are_read_from_the_history_line_and_phrases():
    assert allergy_guard.allergies_from_text("Allergies: Sulfa drugs; Penicillin\nBP 140/90") == ["Sulfa drugs", "Penicillin"]
    assert allergy_guard.allergies_from_text("Allergies: none recorded (NKDA)") == []
    assert "penicillin" in allergy_guard.allergies_from_text("Patient is allergic to penicillin (rash).")


def test_allergen_keys_and_levels():
    assert allergy_guard.allergen_key("Sulfa drugs") == "sulfa"
    assert allergy_guard.allergen_key("Sulfonamide antibiotics") == "sulfa"
    avoid, caution, note = allergy_guard.agents_for("Sulfa drugs")
    assert "sulfamethoxazole" in avoid and "hydrochlorothiazide" in caution and note
    assert allergy_guard.agents_for("Latex") == (["latex"], [], "")


def test_warning_clauses_are_not_suggestions():
    assert allergy_guard.conflicts("Add a DPP-4 inhibitor (avoid sulfonylureas given the sulfa allergy)", ["Sulfa drugs"]) == []
    hit = allergy_guard.conflicts("Start a thiazide diuretic for blood pressure", ["Sulfa drugs"])
    assert hit[0]["agent"] == "thiazide" and hit[0]["level"] == "caution"


def test_related_class_is_kept_with_an_alert_and_false_reassurance_is_removed():
    answer = ("Recommendation\n1. **Add thiazide**: add a thiazide diuretic such as hydrochlorothiazide to lower blood pressure [P1]\n\n"
              "Reasoning\nBP above goal.\n\nSafety Note\nNone of the recommended agents contain sulfa. Monitor potassium.")
    text, report = grounding.verify(answer, PASSAGES, ["Sulfa drugs"])
    assert report["verified"] == 1 and report["allergy_alerts"][0]["action"] == "kept with alert"
    safety = text.split("Safety Note", 1)[1]
    assert "Allergy guard" in safety and "None of the recommended agents contain sulfa" not in safety
    assert "Monitor potassium" in safety


def test_same_class_agent_is_withheld():
    answer = "Recommendation\n1. **Treat sinusitis**: amoxicillin first-line therapy for acute bacterial sinusitis [P2]\n"
    text, report = grounding.verify(answer, PASSAGES, ["Penicillin"])
    assert report["verified"] == 0 and report["withheld"] == 1 and report["abstained"]
    assert "allergic to Penicillin" in report["withheld_items"][0]["reason"]
    assert "withheld" in text.split("Safety Note", 1)[1]


def test_no_allergies_changes_nothing():
    answer = "Recommendation\n1. **Treat sinusitis**: amoxicillin first-line therapy for acute bacterial sinusitis [P2]\n"
    _, report = grounding.verify(answer, PASSAGES, [])
    assert report["verified"] == 1 and report["allergy_alerts"] == []


def test_review_screen_flags_related_class_in_amber():
    from frontend.ehr_chart import medication_safety_checks

    chart = {"patient": {"Patient_ID": "P1"},
             "records": {"Allergies": [{"Substance": "Sulfa drugs", "Category": "Drug", "Clinical_Status": "Active"}]}}
    related = medication_safety_checks(chart, "Start hydrochlorothiazide 12.5 mg daily.")
    assert related[0][1] == "Review" and "hydrochlorothiazide" in related[0][3]
    strong = medication_safety_checks(chart, "Start Bactrim DS twice daily.")
    assert strong[0][1] == "Attention"
