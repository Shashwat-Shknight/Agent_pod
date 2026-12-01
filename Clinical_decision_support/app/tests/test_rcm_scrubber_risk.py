"""Pre-submission scrubber (edit catalog, severity from the rule pack) and the explainable denial-risk model."""

import json
import shutil
from datetime import date, timedelta

from app.rcm import engine as rcm
from app.rcm import risk, scrubber
from app.rules import packs

DOS = date(2026, 11, 20)
TODAY = date(2026, 12, 1)


def benefits(**extra):
    coverage = {"Payer_Name": "Athena Health Insurance", "Plan_Type": "PPO", "Status": "Active", "Member_ID": "ATH1",
                "Annual_Deductible_USD": 0, "Copay_USD": 0, **extra}
    return rcm.plan_benefits(coverage, DOS)


def claim(npi="1000000004", amount=436.0, lines=(("99213", 323.0), ("83036", 113.0))):
    return {"Claim ID": "CLM-1", "Claim Type": "837P", "Claim Amount": amount, "Place of Service": "11",
            "Patient Information": {"Patient Name": "Mateo Quinn", "DOB": "1960-02-02", "Member ID": "ATH1", "Payer": "Athena"},
            "Rendering Provider": {"Name": "Dr. Ruiz", "NPI": npi},
            "Charges": [{"CPT/HCPCS Codes": [code], "Charge Amount ($)": charge} for code, charge in lines]}


def account(service_date=DOS, status="Ready to submit"):
    return {"Account_ID": "ENC-1", "Encounter_ID": "ENC-1", "Patient_ID": "P1", "Service_Date": service_date.isoformat(),
            "Payer": "Athena Health Insurance", "Claim_Status": status}


def lines(*extra):
    return [{"code": "99213", "description": "Visit", "charge": 323.0, "dx": ["E11.65"]},
            {"code": "83036", "description": "HbA1c", "charge": 113.0, "dx": ["E11.65"]}, *extra]


def run(**kwargs):
    kwargs.setdefault("account", account())
    kwargs.setdefault("lines", lines())
    kwargs.setdefault("claims", [claim()])
    kwargs.setdefault("benefits", benefits())
    kwargs.setdefault("dx_codes", ["E11.65"])
    kwargs.setdefault("today", TODAY)
    return scrubber.scrub(**kwargs)


def edits(result):
    return {item["edit"] for item in result["findings"]}


def test_npi_check_digit():
    assert scrubber.npi_valid("1234567893") and scrubber.npi_valid("1000000004")
    assert not scrubber.npi_valid("1234567890") and not scrubber.npi_valid("DEMO-NPI") and not scrubber.npi_valid("")


def test_clean_claim_passes_every_edit():
    result = run()
    assert result["clean"] and result["errors"] == 0 and not edits(result) - {"BUN-001"}


def test_front_end_edits():
    assert "ELIG-001" in edits(run(benefits=benefits(Status="Terminated")))
    assert "ELIG-002" in edits(run(benefits=benefits(Member_ID=""), claims=[{**claim(), "Patient Information": {
        **claim()["Patient Information"], "Member ID": ""}}]))
    assert "PROV-001" in edits(run(claims=[claim(npi="1234567890")]))
    assert "DX-001" in edits(run(dx_codes=[]))
    assert "CHG-002" in edits(run(claims=[claim(amount=999.0)]))


def test_line_edits_name_the_carc_they_prevent():
    result = run(lines=lines({"code": "70551", "description": "MRI", "charge": 3100.0, "dx": ["E11.65"], "auth_required": True},
                             {"code": "80053", "description": "CMP", "charge": 251.0, "dx": ["E11.65"], "units": 2}))
    by_edit = {item["edit"]: item for item in result["findings"]}
    assert by_edit["AUTH-001"]["expected_carc"] == "CO-197" and by_edit["AUTH-001"]["severity"] == "error"
    assert by_edit["NEC-001"]["code"] == "70551" and by_edit["NEC-001"]["expected_carc"] == "CO-50"
    assert by_edit["MUE-001"]["code"] == "80053"
    assert not result["clean"] and set(result["blocking"]) >= {"AUTH-001", "NEC-001", "MUE-001"}


def test_bundled_line_is_informational_and_99024_needs_no_charge():
    result = run(lines=lines({"code": "84132", "charge": 50.0, "dx": ["E11.65"], "bundled": "Included in panel 80053"},
                             {"code": "99024", "charge": 0.0, "dx": ["E11.65"]}))
    assert result["clean"] and "BUN-001" in edits(result) and "CHG-001" not in edits(result)


def test_duplicate_and_timely_filing():
    history = [{"Patient_ID": "P1", "Encounter_ID": "ENC-0", "Service_Date": DOS.isoformat(), "CPT_HCPCS": "83036", "Claim_Status": "Paid"}]
    assert "DUP-001" in edits(run(history=history))
    old = DOS - timedelta(days=200)  # commercial limit is 180 days
    assert "TF-001" in edits(run(account=account(old)))
    near = TODAY - timedelta(days=160)
    assert "TF-002" in edits(run(account=account(near)))


def test_severity_comes_from_the_rule_pack(tmp_path, monkeypatch):
    pack = json.loads(packs.pack_path("claim_edits").read_text(encoding="utf-8"))
    pack["scrubber"]["edits"]["NEC-001"]["severity"] = "warning"
    (tmp_path / "claim_edits.json").write_text(json.dumps(pack), encoding="utf-8")
    shutil.copy(packs.pack_path("rcm_denials"), tmp_path / "rcm_denials.json")
    monkeypatch.setenv("RULES_DIR", str(tmp_path))
    result = run(lines=lines({"code": "93306", "charge": 2100.0, "dx": ["E11.65"]}))
    assert result["clean"] and "NEC-001" in edits(result)


def test_risk_model_is_explainable_and_learns():
    clean = run()
    low = risk.score(lines=lines(), findings=clean["findings"], payer_class="Commercial", payer="Athena Health Insurance")
    assert low["band"] == "Low" and low["probability"] < 0.25
    held = run(lines=lines({"code": "70551", "charge": 3100.0, "dx": ["G43.909"], "auth_required": True}))
    high = risk.score(lines=lines({"code": "70551", "charge": 3100.0, "dx": ["G43.909"], "auth_required": True}),
                      findings=held["findings"], payer_class="Commercial", payer="Athena Health Insurance")
    assert high["band"] == "High" and any("AUTH-001" in factor["factor"] for factor in high["factors"])
    assert high["expected_denied"] > 1500
    history = [{"payer": "Athena Health Insurance", "code": "83036", "denied": True}] * 12 + \
              [{"payer": "Athena Health Insurance", "code": "99213", "denied": False}] * 12
    learned = risk.score(lines=lines(), findings=clean["findings"], payer_class="Commercial", payer="Athena Health Insurance",
                         outcomes=history)
    a1c = next(line for line in learned["lines"] if line["code"] == "83036")
    visit = next(line for line in learned["lines"] if line["code"] == "99213")
    assert a1c["probability"] > visit["probability"] and any("83036 with this payer" in f["factor"] for f in learned["factors"])
    assert risk.score(lines=lines(), payer_class="Self-pay")["probability"] == 0.0


def test_outcomes_come_from_the_ledger_and_the_chart():
    events = [{"type": "remit_partial", "account_id": "A1", "seq": 3, "payload": {"payer": "Athena", "lines": [
        {"code": "93306", "denied": 2100.0}, {"code": "99213", "denied": 0.0}]}}]
    chart = [{"Payer": "Athena", "CPT_HCPCS": "80053", "Claim_Status": "Paid", "Encounter_ID": "E9", "Adjustment_Codes": "CO-45"},
             {"Payer": "Athena", "CPT_HCPCS": "80053", "Claim_Status": "Submitted", "Encounter_ID": "E8"}]
    outcomes = risk.outcomes_from(chart, events)
    assert {(item["code"], item["denied"]) for item in outcomes} == {("93306", True), ("99213", False), ("80053", False)}
