"""Package pricing end to end on a temporary JSON EHR store: compare -> choose -> adjudicate -> patient account -> ledger."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.services.ehr_json_service as ehr
from app.main import app
from app.rcm import ledger, pricing
from frontend import rcm_service
from frontend.api_client import HealthcareApiClient

DOS = date(2026, 12, 2)


class _Api(HealthcareApiClient):
    def __init__(self):
        super().__init__()
        self._client = TestClient(app)

    def _request(self, method, endpoint, *, json_body=None, params=None):
        response = self._client.request(method, endpoint, json=json_body, params=params)
        response.raise_for_status()
        return response.json()


@pytest.fixture
def api(tmp_path, monkeypatch):
    payload = {"format": "nuucare-workbook-json-v1", "sheets": {
        "Patient_Master": {"headers": ["Patient_ID", "MRN", "Legal_Name", "DOB"], "records": [
            {"Patient_ID": "P1", "MRN": "MRN1", "Legal_Name": "Pat Selfpay", "DOB": "1970-05-01"},
            {"Patient_ID": "P2", "MRN": "MRN2", "Legal_Name": "Ina Athena", "DOB": "1980-02-01"}]},
        "Insurance": {"headers": ["Coverage_ID", "Patient_ID", "Priority", "Payer_Name", "Member_ID", "Plan_Type", "Status",
                                  "Effective_Date", "Termination_Date", "Annual_Deductible_USD", "Copay_USD"], "records": [
            {"Coverage_ID": "COV2", "Patient_ID": "P2", "Priority": "Primary", "Payer_Name": "Athena Health Insurance", "Member_ID": "ATH2",
             "Plan_Type": "PPO", "Status": "Active", "Effective_Date": "2026-01-01", "Termination_Date": "2027-12-31",
             "Annual_Deductible_USD": 1500, "Copay_USD": 20}]},
        "Encounters": {"headers": ["Encounter_ID", "Patient_ID", "Date", "Status"], "records": []},
        "Billing_Claims": {"headers": ["Claim_ID"], "records": []},
        "Patient_Balance": {"headers": ["Account_ID"], "records": []},
    }}
    monkeypatch.setattr(ehr, "JSON_PATH", tmp_path / "ehr.json")
    ehr._atomic_write(payload)
    return _Api()


def _record(patient_id, encounter_id, dx):
    return {"id": encounter_id, "ehr_encounter_id": encounter_id, "ehr_patient_id": patient_id, "mrn": f"MRN{patient_id[-1]}",
            "name": "Test", "date": DOS.strftime("%d/%m/%Y"), "status": "Approved",
            "code_results": {"icd10": [{"ICD-10 Code": dx, "Matched Disease/Injury": "demo"}]},
            "code_decisions": {f"ICD:{dx}": {"status": "Accepted"}}}


def _lines(codes, dx):
    prices = {"99213": 323.0, "83036": 113.0, "80053": 251.0, "82043": 97.0, "36415": 26.0, "73721": 3027.0}
    return [{"code": code, "description": code, "charge": prices[code], "dx": [dx], "units": 1} for code in codes]


def test_self_pay_package_reaches_the_account_and_the_ledger(api):
    record = _record("P1", "ENC-PKG-1", "E11.9")
    chart = api.get_patient_chart("P1")
    benefits = rcm_service.encounter_benefits(record, chart, rcm_service.benefit_rows(api))
    lines = _lines(["99213", "83036", "80053", "82043", "36415"], "E11.9")
    result = pricing.compare(lines, benefits=benefits, service_date=DOS)
    assert result["recommended"] == "package:PKG-DM-CARE"
    priced, plan, secondary = pricing.apply(result, result["recommended"], lines, benefits)
    expected = rcm_service.adjudicate_lines(priced, plan, ["E11.9"], secondary)
    assert expected["totals"]["patient"] == pytest.approx(245.0)
    choice = pricing.selection(result, result["recommended"], actor="biller")
    account = rcm_service.save_send_to_rcm(record, chart, plan, expected, client=api, actor="biller", pricing_choice=choice)
    assert account["Claim_Status"] == "Self-pay" and account["Patient_Responsibility"] == pytest.approx(245.0)
    events = [event for event in ledger.events() if event["account_id"] == "ENC-PKG-1"]
    assert events[-1]["type"] == "sent_self_pay" and events[-1]["payload"]["pricing"]["packages"] == ["PKG-DM-CARE"]
    assert events[-1]["payload"]["pricing"]["patient_saves"] == pytest.approx(241.0) and ledger.verify(events)["ok"]


def test_patient_election_bills_the_package_and_keeps_the_plan_out(api):
    record = _record("P2", "ENC-PKG-2", "M17.11")
    chart = api.get_patient_chart("P2")
    benefits = rcm_service.encounter_benefits(record, chart, rcm_service.benefit_rows(api))
    lines = _lines(["73721", "99213"], "M17.11")
    result = pricing.compare(lines, benefits=benefits, service_date=DOS)
    assert result["recommended"] == "itemized" and result["patient_choice"] == "election:PKG-KNEE-MRI"
    priced, plan, secondary = pricing.apply(result, result["patient_choice"], lines, benefits)
    assert plan["payer_class"] == "Self-pay" and secondary is None
    expected = rcm_service.adjudicate_lines(priced, plan, ["M17.11"], secondary)
    choice = pricing.selection(result, result["patient_choice"], actor="biller", attested=True)
    account = rcm_service.save_send_to_rcm(record, chart, plan, expected, client=api, actor="biller", pricing_choice=choice)
    assert account["Claim_Status"] == "Self-pay" and account["Patient_Responsibility"] == pytest.approx(975.0)
    event = [event for event in ledger.events() if event["account_id"] == "ENC-PKG-2"][-1]
    assert event["payload"]["pricing"]["kind"] == "election" and event["payload"]["pricing"]["election"]["attested"] is True
    assert event["payload"]["pricing"]["election"]["citation"] == "45 CFR 164.522(a)(1)(vi)"
    # the plan's accumulators do not move: the next quote still sees the full deductible
    assert rcm_service.encounter_benefits({**record, "id": "ENC-NEXT", "ehr_encounter_id": "ENC-NEXT"}, chart,
                                          rcm_service.benefit_rows(api))["remaining_deductible"] == 1500
