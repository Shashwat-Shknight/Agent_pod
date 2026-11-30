"""Denial work queue (corrected claim, appeal, write-off) and the 837 batch file."""

from datetime import datetime

from frontend import denials


def account(**extra):
    return {"Account_ID": "E1", "Encounter_ID": "E1", "Patient_ID": "P1", "Claim_Status": "Denied", "Denied_Amount": 900.0,
            "Patient_Responsibility": 0.0, **extra}


MRI = {"code": "70553", "description": "MRI brain", "charge": 900.0, "dx": ["R51.9"], "auth_required": True, "auth_number": ""}
A1C = {"code": "83036", "description": "HbA1c", "charge": 60.0, "dx": ["I10"], "auth_required": False, "auth_number": ""}


def test_denial_queue_and_history():
    row = account(Denial_Reasons="CO-197")
    assert denials.is_open(row) and denials.denial_status(row) == "Open"
    row = denials.add_history(row, "Denied by payer (835)", "CO-197", "coder1")
    assert denials.history(row)[0]["action"] == "Denied by payer (835)"


def test_corrected_claim_adds_authorization_and_supporting_diagnosis():
    fixed, changes = denials.correct_lines([MRI, A1C], auth_number="AUTH123", supporting_dx="E11.65")
    assert fixed[0]["auth_number"] == "AUTH123"
    assert fixed[1]["dx"][0] == "E11.65" and len(changes) == 2


def test_appeal_is_overturned_only_with_the_right_evidence():
    row = account(Denial_Reasons="CO-197")
    assert denials.appeal_outcome(row, [MRI])[0] == "Upheld"
    assert denials.appeal_outcome(row, [MRI], auth_number="RETRO-9")[0] == "Overturned"
    necessity = account(Denial_Reasons="CO-50")
    assert denials.appeal_outcome(necessity, [A1C], supporting_dx="I10")[0] == "Upheld"  # I10 does not support HbA1c
    assert denials.appeal_outcome(necessity, [A1C], supporting_dx="E11.9")[0] == "Overturned"
    assert denials.appeal_outcome(account(Denial_Reasons="CO-27"), [A1C])[0] == "Upheld"


def test_write_off_closes_the_denial():
    row = denials.write_off(account(Denial_Reasons="CO-197"), denials.WRITE_OFF_REASONS[0], "rcm1")
    assert row["Denial_Status"] == "Written off" and row["Write_Off_Amount"] == 900.0
    assert not denials.is_open(row)
    summary = denials.queue_summary([row, account(Denial_Reasons="CO-50"), account(Claim_Status="Paid")])
    assert summary["denied"] == 2 and summary["approved"] == 1 and summary["open"] == 1 and summary["written_off"] == 900.0


def test_batch_837_has_one_interchange_and_frequency_7_for_corrected_claims():
    from frontend.views.rcm_batch import batch_837

    claims = [
        {"Claim ID": "CLM-A", "Encounter ID": "E1", "Claim Type": "837P", "Claim Amount": 150.0, "Place of Service": "11",
         "Patient Information": {"Patient Name": "Ana Maria Lopez", "Member ID": "M1", "Payer": "Athena"},
         "ICD-10 Codes": ["E11.65", "I10"], "Charges": [{"CPT/HCPCS Codes": ["99213"], "Charge Amount ($)": 150.0, "Quantity": 1}]},
        {"Claim ID": "CLM-B", "Encounter ID": "E2", "Claim Type": "837I", "Claim Amount": 60.0, "Bill Type": "131",
         "Patient Information": {"Patient Name": "Bo Chen", "Member ID": "M2", "Payer": "Care Gap"},
         "ICD-10 Codes": ["E11.9"], "Charges": [{"CPT/HCPCS Codes": ["83036"], "Charge Amount ($)": 60.0, "Revenue Code": "0301"}]},
    ]
    text = batch_837(claims, corrected={"E2"}, now=datetime(2026, 11, 30, 9, 15))
    assert text.count("ISA*") == 1 and text.count("IEA*") == 1 and text.count("GS*HC") == 2
    assert "NM1*IL*1*Lopez*Ana Maria****MI*M1~" in text
    assert "CLM*CLM-A*150.00***11:B:1" in text and "CLM*CLM-B*60.00***13:B:7" in text
    assert "HI*ABK:E1165*ABF:I10~" in text and "SV2*0301*HC:83036*60.00*UN*1~" in text
