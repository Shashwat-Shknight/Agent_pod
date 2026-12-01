"""The RCM demo portfolio seed: every scenario lands in its intended state, the ledger verifies, and removal is clean."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.services.ehr_json_service as ehr
from app.main import app
from app.rcm import analytics, ledger, worklist
from app.scripts import seed_rcm_demo as seed
from frontend.api_client import HealthcareApiClient


class _Api(HealthcareApiClient):
    def __init__(self):
        super().__init__()
        self._client = TestClient(app)

    def _request(self, method, endpoint, *, json_body=None, params=None):
        response = self._client.request(method, endpoint, json=json_body, params=params)
        response.raise_for_status()
        return response.json()


def _coverage(patient_id, payer, plan, priority="Primary", deductible=1500, copay=30):
    return {"Coverage_ID": f"COV-{patient_id}-{priority}", "Patient_ID": patient_id, "Priority": priority, "Payer_Name": payer,
            "Plan_Type": plan, "Member_ID": f"M-{patient_id}", "Status": "Active", "Effective_Date": "2026-01-01",
            "Termination_Date": "2027-12-31", "Annual_Deductible_USD": deductible, "Copay_USD": copay, "Relationship_to_Subscriber": "Self"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    patients = sorted({scenario[0] for scenario in seed.SCENARIOS})
    insurance = []
    for patient_id in patients:
        if patient_id in {"P200025", "P200027"}:
            insurance += [_coverage(patient_id, "Northstar Medicare Advantage", "Medicare Advantage", deductible=1000, copay=20),
                          _coverage(patient_id, "State Medicaid Plan", "Medicaid", "Secondary", 0, 4)]
        elif patient_id == "P200026":
            insurance.append(_coverage(patient_id, "State Medicaid Plan", "Medicaid", deductible=0, copay=4))
        elif patient_id == "P100026":
            insurance.append(_coverage(patient_id, "Care Gap Health", "PPO", deductible=1000, copay=20))
        else:
            insurance.append(_coverage(patient_id, "Athena Health Insurance", "PPO"))
    payload = {"format": "nuucare-workbook-json-v1", "sheets": {
        "Patient_Master": {"headers": ["Patient_ID", "MRN", "Legal_Name", "DOB"], "records": [
            {"Patient_ID": pid, "MRN": f"MRN-{pid}", "Legal_Name": f"Patient {pid}", "DOB": "1960-01-01"} for pid in patients]},
        "Insurance": {"headers": list(insurance[0]), "records": insurance},
        "Patient_Balance": {"headers": ["Account_ID"], "records": []},
    }}
    monkeypatch.setattr(ehr, "JSON_PATH", tmp_path / "ehr.json")
    ehr._atomic_write(payload)
    return _Api()


def test_demo_portfolio_reaches_every_state_and_verifies(api):
    today = date(2026, 12, 1)
    rows = [seed.build(index, scenario, api, today) for index, scenario in enumerate(seed.SCENARIOS, start=1)]
    status = {row["Account_ID"]: (row["Claim_Status"], row.get("Denial_Status") or "") for row in rows}
    assert status["DEMO-RCM-0001"] == ("Paid", "")
    assert status["DEMO-RCM-0005"] == ("Partially denied", "Open")
    assert status["DEMO-RCM-0006"] == ("Paid", "Overturned")
    assert status["DEMO-RCM-0007"] == ("Partially denied", "Written off")
    assert status["DEMO-RCM-0008"][0] == "Rejected" and status["DEMO-RCM-0009"][0] == "Ready to submit"
    assert status["DEMO-RCM-0010"][0] == "Ready to submit"
    events = ledger.events()
    assert ledger.verify(events)["ok"] and {event["account_id"] for event in events} == set(status)
    assert any(event["type"] == "underpayment_found" for event in events if event["account_id"] == "DEMO-RCM-0004")
    assert rows[2].get("Secondary_Payer") == "State Medicaid Plan"  # COB on the dual-eligible account

    kinds = {item["type"] for item in worklist.build(rows, events, today=today)}
    assert kinds >= {"Denial", "Clearinghouse rejection", "Scrub hold", "Ready to submit", "Underpayment", "Patient balance"}
    metrics = analytics.kpis(rows, events, today=today)
    assert metrics["Clean claim rate %"] and metrics["Initial denial rate % (claims)"] and metrics["Denial overturn rate %"] == 50.0

    for row, scenario in zip(rows, seed.SCENARIOS):
        api.upsert_patient_records(scenario[0], "Patient_Balance", [row], "Account_ID")
    assert seed.remove(api) == {"accounts": 12, "events": len(events)}
    assert ledger.events() == [] and api.get_sheet("Patient_Balance")["records"] == []
