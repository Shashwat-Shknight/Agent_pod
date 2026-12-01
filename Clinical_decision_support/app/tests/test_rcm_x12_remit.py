"""X12 277CA and 835: build, parse, balance; ERA posting and payment-variance detection."""

from datetime import date, datetime

from app.rcm import engine as rcm
from app.rcm import remit, x12
from app.rcm.gateway import SimulatedPayerGateway

DOS = date(2026, 11, 20)
NOW = datetime(2026, 12, 1, 10, 30)
PRIMARY = {"Payer_Name": "Athena Health Insurance", "Plan_Type": "PPO", "Status": "Active", "Annual_Deductible_USD": 500,
           "Copay_USD": 30, "Member_ID": "ATH123"}
MEDICAID = {"Payer_Name": "State Medicaid", "Plan_Type": "Medicaid", "Status": "Active", "Member_ID": "MCD9", "Copay_USD": 4}
LINES = [
    {"code": "99213", "description": "Office visit", "charge": 323.0, "dx": ["E11.65"]},
    {"code": "80061", "description": "Lipid panel", "charge": 185.0, "dx": ["E11.65"]},
    {"code": "93306", "description": "Echo", "charge": 2100.0, "dx": ["E11.65"]},                         # no supporting dx: CO-50
    {"code": "70551", "description": "MRI brain", "charge": 3100.0, "dx": ["G43.909"], "auth_required": True},  # no auth: CO-197
    {"code": "84132", "description": "Potassium", "charge": 50.0, "dx": ["E11.65"], "bundled": "Included in panel 80053"},
]
ACCOUNT = {"Account_ID": "ENC-T1", "Patient_Name": "Mateo Quinn", "Service_Date": DOS.isoformat()}
CLAIMS = [{"Claim ID": "CLM-P1", "Claim Type": "837P", "CPT/HCPCS Codes": ["99213"], "Place of Service": "11"},
          {"Claim ID": "CLM-I1", "Claim Type": "837I", "CPT/HCPCS Codes": ["80061", "93306", "70551", "84132"], "Bill Type": "131"}]


def cycle(mode="contract", secondary=False):
    return remit.run(LINES, rcm.plan_benefits(PRIMARY, DOS), primary_dx="E11.65",
                     secondary_benefits=rcm.plan_benefits(MEDICAID, DOS) if secondary else None, claims=CLAIMS, account=ACCOUNT,
                     gateway=SimulatedPayerGateway(mode), payee_npi="1999999984", now=NOW)


def test_posting_from_the_835_equals_the_payer_decision():
    for secondary in (False, True):
        result = cycle(secondary=secondary)
        actual, posted = result["actual"]["totals"], result["posted"]["totals"]
        assert result["balanced"] and not result["problems"]
        assert all(abs(actual[key] - posted[key]) < 0.005 for key in actual if key in posted)
        assert result["posted"]["status"] == "Partially denied" and posted["denied"] == 5200.0
        codes = {line["code"]: line["carc"] for line in result["posted"]["lines"]}
        assert codes["93306"] == ["CO-50"] and codes["70551"] == ["CO-197"] and codes["84132"] == ["CO-97"]
        assert result["variances"] == []  # contract mode pays exactly per contract
    assert result["posted"]["secondary_payer"] == "State Medicaid" and result["era"]["secondary"]


def test_835_structure_and_balancing():
    text = cycle()["era"]["primary"]
    assert text.startswith("ISA*") and "ST*835*0001~" in text and "005010X221A1" in text
    parsed = x12.parse_835(text)
    assert parsed["payer"] == "Athena Health Insurance" and parsed["trace"].startswith("EFT")
    assert [claim["claim_id"] for claim in parsed["claims"]] == ["CLM-P1", "CLM-I1"]
    assert parsed["claims"][0]["lines"][0]["allowed"] is not None and parsed["balanced"]
    echo = next(line for claim in parsed["claims"] for line in claim["lines"] if line["code"] == "93306")
    assert echo["paid"] == 0 and echo["remarks"] == ["N115"]  # LCD remark code travels with the CO-50 denial
    tampered = text.replace("SVC*HC:99213*323.00*", "SVC*HC:99213*323.00*1", 1)
    assert not x12.parse_835(tampered)["balanced"]


def test_realistic_payer_underpayment_is_caught():
    result = cycle(mode="realistic")
    assert result["balanced"]
    found = {item["code"]: item for item in result["variances"]}
    assert set(found) == {"99213", "80061"}  # this payer's stale fee schedule hits these two services
    assert all(item["kind"] == "Underpayment" and item["variance"] < 0 for item in found.values())
    assert result["underpaid"] == round(-sum(item["variance"] for item in found.values()), 2) > 0


def test_277ca_round_trip():
    text = x12.build_277ca([
        {"claim_id": "CLM-P1", "accepted": True, "amount": 323, "patient_name": "Mateo Quinn", "member_id": "ATH123", "service_date": DOS},
        {"claim_id": "CLM-I1", "accepted": False, "problems": ["subscriber/member ID"], "entity": "IL", "amount": 5435},
    ], batch_id="B1", provider_npi="1999999984", now=NOW)
    parsed = x12.parse_277ca(text)
    assert parsed["accepted"] == 1 and parsed["rejected"] == 1
    accepted, rejected = parsed["claims"]
    assert accepted["status"] == "Accepted" and accepted["payer_claim_number"].startswith("PCN")
    assert rejected["status"] == "Rejected" and rejected["category"] == "A3" and rejected["entity"] == "IL"
    assert "subscriber/member ID" in rejected["message"]


def test_clearinghouse_rejects_an_invalid_npi():
    gateway = SimulatedPayerGateway()
    good = {"Patient Information": {"Member ID": "M1", "Payer": "Athena"}, "ICD-10 Codes": ["E11.65"],
            "Rendering Provider": {"NPI": "1000000004"}}
    assert gateway.acknowledge(good) == (True, [])
    accepted, problems = gateway.acknowledge({**good, "Rendering Provider": {"NPI": "1234567890"}})
    assert not accepted and problems == ["rendering provider NPI"]
