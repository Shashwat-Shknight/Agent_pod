"""AI appeal-letter agent: fact sheet, guard against invented facts, template fallback."""

from app.rcm import appeals

ACCOUNT = {"Account_ID": "ENC-9", "Patient_Name": "Keiko Alvarez", "Payer": "Athena Health Insurance", "Claim_IDs": "CLM-AB12",
           "Service_Date": "2026-11-20", "Insurance_Adjudication_Date": "2026-11-28"}
DENIED = [{"code": "93306", "description": "Echocardiogram", "charge": 2100.0, "carc": "CO-50", "dx": ["E11.65"]}]
RECORD = {
    "name": "Keiko Alvarez", "status": "Approved", "signed_by": "Dr. Elena Ruiz", "approval_date": "2026-11-20",
    "summary": "Subjective:\nShort of breath on exertion.\n\nObjective:\nBP 150/92.\n\nAssessment:\nNew exertional dyspnea with a "
               "murmur; rule out structural heart disease.\n\nPlan:\nTransthoracic echocardiogram.",
    "code_results": {"icd10": [{"ICD-10 Code": "R06.00", "Matched Disease/Injury": "Dyspnea, unspecified"}]},
    "code_decisions": {"ICD:R06.00": {"status": "Accepted"}},
    "diagnostic_orders": [{"name": "Echocardiogram", "cpts": ["93306"], "reasons": ["exertional dyspnea with murmur"],
                           "ordered_by": "Dr. Elena Ruiz"}],
}


def facts(**extra):
    return appeals.fact_sheet(account=ACCOUNT, denied_lines=DENIED, record=RECORD, member_id="ATH77", payer_class="Commercial",
                              **extra)


def test_fact_sheet_gathers_claim_denial_clinical_and_policy_facts():
    sheet = facts(supporting_dx="R06.00")
    kinds = {fact["kind"] for fact in sheet}
    assert kinds >= {"claim", "denial", "clinical", "evidence", "policy"}
    text = " ".join(fact["text"] for fact in sheet)
    assert "CO-50" in text and "$2,100.00" in text and "R06.00" in text and "exertional dyspnea" in text
    assert "appeal window" in text and [fact["id"] for fact in sheet] == [f"F{n}" for n in range(1, len(sheet) + 1)]


def test_grounded_ai_letter_is_accepted():
    sheet = facts()
    denial = next(fact for fact in sheet if "was denied with CO-50" in fact["text"])
    clinical = next(fact for fact in sheet if fact["text"].startswith("Signed note, assessment"))

    def llm(prompt, system_prompt=None, temperature=None):
        assert "Use ONLY the numbered facts" in system_prompt and denial["id"] in prompt
        return (f"Re: Appeal for CPT 93306\n\nWe appeal the denial of CPT 93306, billed $2,100.00 [{denial['id']}]. "
                f"The signed note documents new exertional dyspnea with a murmur [{clinical['id']}].\n\nSincerely,\n{appeals.SIGNATURE}")

    result = appeals.draft(sheet, payer="Athena Health Insurance", llm=llm)
    assert result["ai"] and result["source"] == "AI draft (fact-checked)" and result["guard"]["ok"]


def test_invented_facts_are_caught_and_the_template_is_used():
    sheet = facts()
    for invented in ("CPT 93307 was also performed [F1]. Denied [F2].",          # a code that is not on file
                     "The charge was $9,999.00 [F1]. Denied [F2].",              # an amount that is not on file
                     "Per 42 CFR 411.15 this is covered [F1]. Denied [F2].",     # a regulation that is not on file
                     "Service on 03 Mar 2026 [F1]. Denied [F2].",                # a date that is not on file
                     "Denied [F99]. Appeal [F2]."):                              # a fact that does not exist
        result = appeals.draft(sheet, payer="Athena", llm=lambda *args, text=invented, **kwargs: text)
        assert not result["ai"] and result["problem"].startswith("AI draft withheld")
        assert result["guard"]["ok"]  # the template it falls back to passes its own guard


def test_llm_outage_falls_back_to_the_template():
    def broken(*args, **kwargs):
        raise ConnectionError("gateway down")

    result = appeals.draft(facts(auth_number="AUTH-55"), payer="Athena", llm=broken)
    assert not result["ai"] and "AI unavailable" in result["problem"] and "AUTH-55" in result["letter"]
    assert "Revenue Cycle Department" in result["letter"]


def test_guard_reports_uncited_numbers():
    report = appeals.guard("The service cost $2,100.00. Denied with CO-50 [F3].", facts())
    assert report["uncited_sentences"] == ["The service cost $2,100.00."]
