"""RCM API (/rcm/*) on a temporary JSON EHR store."""

from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

import app.services.ehr_json_service as ehr
from app import llm_client
from app.main import app
from app.rcm import engine as rcm
from app.rcm import lifecycle, remit
from app.rcm.gateway import SimulatedPayerGateway


@pytest.fixture
def client(tmp_path, monkeypatch):
    payload = {"format": "nuucare-workbook-json-v1", "sheets": {
        "Patient_Master": {"headers": ["Patient_ID", "MRN", "Legal_Name"], "records": [
            {"Patient_ID": "P1", "MRN": "MRN1", "Legal_Name": "Mateo Quinn"}]},
        "Patient_Balance": {"headers": ["Account_ID"], "records": [
            {"Account_ID": "ENC-1", "Encounter_ID": "ENC-1", "Patient_ID": "P1", "Patient_Name": "Mateo Quinn", "Payer": "Athena Health Insurance",
             "Plan_Type": "PPO", "Service_Date": "2026-11-20", "Claim_Status": "Denied", "Denial_Status": "Open", "Denial_Reasons": "CO-197",
             "Denied_Amount": 3100.0, "Charge": 3100.0, "Insurance_Adjudication_Date": "2026-11-28", "Source": "NuuCare RCM"}]},
        "Billing_Claims": {"headers": ["Claim_ID"], "records": []},
    }}
    monkeypatch.setattr(ehr, "JSON_PATH", tmp_path / "ehr.json")
    ehr._atomic_write(payload)
    return TestClient(app)


def test_health_and_catalogs(client):
    health = client.get("/rcm/health").json()
    assert set(health["packs"]) >= {"rcm_policy", "claim_edits", "rcm_denials"} and health["ledger"]["ok"]
    codes = {row["code"]: row for row in client.get("/rcm/catalog/carc").json()["codes"]}
    assert codes["CO-197"]["root_cause"] == "Authorization" and not codes["CO-45"]["denial"]
    assert "AUTH-001" in client.get("/rcm/catalog/edits").json()["edits"]


def test_scrub_endpoint_returns_findings_and_risk(client):
    body = {"account": {"Account_ID": "X1", "Service_Date": date.today().isoformat(), "Payer": "Athena Health Insurance"},
            "benefits": {"payer": "Athena Health Insurance", "payer_class": "Commercial", "eligibility_status": "Active", "member_id": "M1"},
            "dx_codes": ["E11.65"],
            "lines": [{"code": "70551", "charge": 3100, "dx": ["E11.65"], "auth_required": True}]}
    result = client.post("/rcm/scrub", json=body).json()
    assert not result["clean"] and set(result["blocking"]) == {"AUTH-001", "NEC-001"} and result["risk"]["band"] == "High"
    assert client.post("/rcm/scrub", json={"lines": "nope"}).status_code == 422


def test_x12_parsers(client):
    benefits = rcm.plan_benefits({"Payer_Name": "Athena Health Insurance", "Plan_Type": "PPO", "Status": "Active", "Member_ID": "M1"},
                                 date(2026, 11, 20))
    cycle = remit.run([{"code": "99213", "charge": 323.0, "dx": ["E11.65"]}], benefits, primary_dx="E11.65",
                      account={"Account_ID": "X1", "Patient_Name": "Mateo Quinn", "Service_Date": "2026-11-20"},
                      gateway=SimulatedPayerGateway(), now=datetime(2026, 12, 1, 9, 0))
    parsed = client.post("/rcm/x12/835/parse", json={"text": cycle["era"]["primary"]}).json()
    assert parsed["balanced"] and parsed["claims"][0]["lines"][0]["code"] == "99213"
    assert client.post("/rcm/x12/835/parse", json={"text": "hello"}).status_code == 422


def test_ledger_kpis_worklist_and_analytics(client):
    assert client.get("/rcm/ledger/ENC-1").status_code == 404
    row = {"Account_ID": "ENC-1", "Encounter_ID": "ENC-1", "Patient_ID": "P1", "Claim_Status": "Accepted"}
    lifecycle.advance(row, "remit_denied", payload={"payer": "Athena Health Insurance", "charge": 3100.0, "denied": 3100.0,
                                                    "denial_codes": ["CO-197"],
                                                    "lines": [{"code": "70551", "denied": 3100.0, "carc": ["CO-197"]}]})
    chain = client.get("/rcm/ledger/ENC-1").json()
    assert chain["verification"]["ok"] and chain["events"][0]["type"] == "remit_denied"
    kpis = client.get("/rcm/kpis").json()["kpis"]
    assert kpis["Initial denial rate % (claims)"] == 100.0 and kpis["Denied $ (open + closed)"] == 3100.0
    queue = client.get("/rcm/worklist").json()
    assert queue["items"][0]["type"] == "Denial" and queue["items"][0]["root_cause"] == "Authorization"
    analytics = client.get("/rcm/denials/analytics").json()
    assert analytics["root_cause"][0]["root_cause"] == "Authorization" and analytics["lines"] == 1


def test_appeal_draft_falls_back_without_llm_and_guard_checks_edits(client, monkeypatch):
    def offline(*args, **kwargs):
        raise ConnectionError("no gateway in tests")

    monkeypatch.setattr(llm_client, "call_llm", offline)
    body = {"account": {"Account_ID": "ENC-1", "Patient_Name": "Mateo Quinn", "Payer": "Athena Health Insurance",
                        "Service_Date": "2026-11-20", "Insurance_Adjudication_Date": "2026-11-28"},
            "denied_lines": [{"code": "70551", "description": "MRI brain", "charge": 3100.0, "carc": "CO-197", "dx": ["G43.909"]}],
            "auth_number": "AUTH-9", "payer_class": "Commercial"}
    draft = client.post("/rcm/appeals/draft", json=body).json()
    assert not draft["ai"] and "AUTH-9" in draft["letter"] and draft["guard"]["ok"]
    edited = draft["letter"] + "\n\nWe also request payment of $50,000.00."
    report = client.post("/rcm/appeals/guard", json={"letter": edited, "facts": draft["facts"]}).json()
    assert not report["ok"] and report["unsupported_amounts"] == ["50,000.00"]


def test_package_catalog_and_pricing_endpoints(client, monkeypatch):
    catalog = client.get("/rcm/catalog/packages").json()
    assert {row["id"] for row in catalog["packages"]} >= {"PKG-DM-CARE", "PKG-KNEE-MRI"} and "PRC-007" in catalog["rules"]
    body = {"lines": [{"code": "99213", "charge": 323}, {"code": "83036", "charge": 113}, {"code": "82947", "charge": 45},
                      {"code": "36415", "charge": 26}], "dx_codes": ["E11.9"], "service_date": "2026-11-23"}
    self_pay = client.post("/rcm/pricing/compare", json=body).json()
    assert self_pay["payer_class"] == "Self-pay" and self_pay["recommended"] == "package:PKG-DM-CARE"
    summit = client.post("/rcm/pricing/compare", json={**body, "coverage": {
        "Payer_Name": "Summit Commercial", "Plan_Type": "HMO", "Status": "Active", "Annual_Deductible_USD": 500, "Copay_USD": 0}}).json()
    assert summit["recommended"].startswith("payer_package:") and summit["evidence"]["eligibility"]["status"] == "Active"
    monkeypatch.setattr(llm_client, "call_llm", lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("down")))
    explained = client.post("/rcm/pricing/explain", json={"result": self_pay}).json()
    assert not explained["ai"] and "$245.00" in explained["plain"]
    assert client.post("/rcm/pricing/compare", json={"lines": []}).status_code == 422
    assert client.post("/rcm/pricing/compare", json={"lines": [{"code": "ZZZZZ"}]}).status_code == 422
