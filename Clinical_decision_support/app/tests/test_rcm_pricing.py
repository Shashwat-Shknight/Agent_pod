"""Smart bundled billing: item vs package pricing, compliance by payer, patient election, AGB cap, evidence, explanation."""

from datetime import date, timedelta

import pytest

from app.rcm import engine as rcm
from app.rcm import pricing

DOS = date(2026, 11, 23)
PRICES = {"99212": 221, "99213": 323, "99396": 300, "83036": 113, "82947": 45, "36415": 26, "80053": 251, "80061": 221,
          "85025": 159, "73721": 3027, "45378": 4001}


def lines(*codes, dx="E11.9"):
    return [{"code": code, "description": f"Service {code}", "charge": float(PRICES[code]), "dx": [dx]} for code in codes]


def coverage(payer, plan, deductible=1000, copay=20):
    return {"Payer_Name": payer, "Plan_Type": plan, "Member_ID": "M-1", "Status": "Active", "Effective_Date": "2026-01-01",
            "Termination_Date": "2027-12-31", "Annual_Deductible_USD": deductible, "Copay_USD": copay}


def benefits(cov=None):
    return rcm.plan_benefits(cov, DOS)


def option(result, kind):
    return next(item for item in result["options"] if item["kind"] == kind)


def test_self_pay_diabetes_visit_gets_the_package_price():
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=benefits(), service_date=DOS)
    itemized = option(result, "itemized")
    assert itemized["patient"] == pytest.approx(304.20)  # 60% discounted cash price of $507 gross
    assert result["recommended"] == "package:PKG-DM-CARE"
    best = pricing.option_by_id(result, result["recommended"])
    assert best["patient"] == 245.0 and best["compliant"] and best["gfe"]["dispute_at"] == 645.0
    assert result["savings"]["patient"] == pytest.approx(59.20)
    assert {line["package"] for line in best["lines"]} == {"PKG-DM-CARE"}
    assert all(check["ok"] for check in best["checks"])
    assert "saves $59.20" in result["summary"]


def test_itemized_wins_when_it_is_cheaper_than_the_package():
    result = pricing.compare(lines("99212", "83036"), benefits=benefits(), service_date=DOS)
    assert result["recommended"] == "itemized"
    assert option(result, "itemized")["patient"] == pytest.approx(200.40)
    assert "lower than the Diabetes care visit package" in result["summary"]


def test_package_needs_every_required_service():
    result = pricing.compare(lines("99213", "82947"), benefits=benefits(), service_date=DOS)
    package = next(item for item in result["packages"] if item["id"] == "PKG-DM-CARE")
    assert not package["applicable"] and package["missing"] == ["HbA1c"]
    assert next(check for check in package["checks"] if check["rule"] == "PRC-001")["ok"] is False
    assert result["recommended"] == "itemized"


def test_contracted_package_rate_is_mandatory_and_blocks_unbundling():
    plan = benefits(coverage("Summit Commercial", "HMO", deductible=500, copay=0))
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=plan, service_date=DOS)
    best = pricing.option_by_id(result, result["recommended"])
    assert best["kind"] == "payer_package" and best["mandatory"] and best["allowed"] == pytest.approx(230.0)
    itemized = option(result, "itemized")
    assert not itemized["compliant"] and any(check["rule"] == "PRC-007" and not check["ok"] for check in itemized["checks"])
    assert best["patient"] < itemized["patient"]  # deductible applies to $230 instead of the per-service allowed
    assert "one package rate" in result["summary"]


def test_government_payers_never_use_hospital_packages():
    plan = benefits(coverage("Northstar Medicare Advantage", "Medicare Advantage"))
    result = pricing.compare(lines("99213", "83036", "82947"), benefits=plan, service_date=DOS)
    assert [item["kind"] for item in result["options"]] == ["itemized"] and result["recommended"] == "itemized"
    package = next(item for item in result["packages"] if item["id"] == "PKG-DM-CARE")
    assert package["applicable"] and not package["payer_check"]["ok"] and "1320a-7a" in package["payer_check"]["detail"]
    assert result["patient_choice"] is None  # no election for Medicare enrollees


def test_insured_patient_may_elect_a_cheaper_cash_package():
    plan = benefits(coverage("Athena Health Insurance", "PPO", deductible=1000, copay=20))
    result = pricing.compare(lines("73721", "99213", dx="M17.11"), benefits=plan, service_date=DOS)
    assert result["recommended"] == "itemized"  # billing the plan stays the default
    choice = pricing.option_by_id(result, result["patient_choice"])
    assert choice["kind"] == "election" and choice["requires_election"] and choice["patient"] == 975.0
    assert choice["patient_saves"] >= 25 and choice["gfe"]
    assert any("deductible" in note for note in choice["notes"])
    claim_lines, plan_used, secondary = pricing.apply(result, choice["id"], lines("73721", "99213", dx="M17.11"), plan)
    assert plan_used["payer_class"] == "Self-pay" and secondary is None
    assert sum(line["allowed_override"] for line in claim_lines) == pytest.approx(975.0)


def test_care_gap_prices_the_knee_mri_as_a_contracted_package():
    plan = benefits(coverage("Care Gap Health", "PPO"))
    result = pricing.compare(lines("73721", "99213", dx="M17.11"), benefits=plan, service_date=DOS)
    best = pricing.option_by_id(result, result["recommended"])
    assert best["kind"] == "payer_package" and best["allowed"] == pytest.approx(720.0)


def test_financial_assistance_caps_every_option_at_agb():
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=benefits(), service_date=DOS, fap_eligible=True)
    cap = round(507 * 0.36, 2)
    assert result["agb_cap"] == cap
    assert all(item["patient"] <= cap for item in result["options"])
    assert pricing.option_by_id(result, result["recommended"])["patient"] == cap


def test_frequency_window_uses_the_patients_package_history():
    history = [{"package": "PKG-DM-CARE", "date": DOS - timedelta(days=30)}]
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=benefits(), service_date=DOS, package_history=history)
    package = next(item for item in result["packages"] if item["id"] == "PKG-DM-CARE")
    assert not package["applicable"] and result["recommended"] == "itemized"
    older = [{"package": "PKG-DM-CARE", "date": DOS - timedelta(days=120)}]
    assert pricing.compare(lines("99213", "83036"), benefits=benefits(), service_date=DOS,
                           package_history=older)["packages"][0]["applicable"]


def test_search_finds_the_cheapest_mix_of_packages():
    result = pricing.compare(lines("99396", "80053", "80061", "85025", "73721", dx="Z00.00"), benefits=benefits(), service_date=DOS, age=45)
    best = pricing.option_by_id(result, result["recommended"])
    assert set(best["packages"]) == {"PKG-WELL-ADULT", "PKG-KNEE-MRI"} and best["patient"] == 1300.0
    colon = pricing.compare(lines("45378", "99213", "83036"), benefits=benefits(), service_date=DOS)
    pick = pricing.option_by_id(colon, colon["recommended"])
    assert pick["packages"] == ["PKG-COLONOSCOPY"] and pick["patient"] == pytest.approx(1895 + 113 * 0.6)


def test_age_band_blocks_the_wrong_wellness_package():
    result = pricing.compare(lines("99396", "80053", "80061", "85025"), benefits=benefits(), service_date=DOS, age=70)
    package = next(item for item in result["packages"] if item["id"] == "PKG-WELL-ADULT")
    assert not package["applicable"] and any(check["rule"] == "PRC-003" and not check["ok"] for check in package["checks"])


def test_payer_evidence_learns_allowed_rates_from_835s():
    plan = benefits(coverage("Athena Health Insurance", "PPO"))
    events = [{"type": "remit_paid", "account_id": f"A{n}", "at": "2026-10-0{n}T10:00:00",
               "payload": {"payer": "Athena Health Insurance", "lines": [{"code": "73721", "charge": 3027.0, "allowed": 1500.0, "denied": 0.0,
                                                                         "carc": ["CO-45"]}]}} for n in (1, 2, 3)]
    rows = [{"Encounter_ID": "E9", "CPT_HCPCS": "99213", "Charge_USD": 323, "Contractual_Adjustment_USD": 108, "Claim_Status": "Paid",
             "Payer": "Athena Health Insurance", "Service_Date": "2026-09-01"}]
    remits = pricing.remittance_lines(rows, events)
    assert len(remits) == 4
    history = [{"code": "99213", "date": DOS - timedelta(days=40), "source": "EHR claim"}]
    result = pricing.compare(lines("73721", "99213", dx="M17.11"), benefits=plan, service_date=DOS, history=history, remittances=remits)
    mri = next(item for item in result["evidence"]["remittance"] if item["code"] == "73721")
    assert mri["remits"] == 3 and mri["observed_rate"] == pytest.approx(0.4955, abs=1e-4) and mri["variance"] < 0
    assert "underpayment" in result["evidence"]["remittance_summary"]
    assert result["evidence"]["claims"][0]["days_ago"] == 40
    assert result["evidence"]["eligibility"]["status"] == "Active"


def test_selected_package_flows_through_adjudication_with_its_own_adjustment_code():
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=benefits(), service_date=DOS)
    claim_lines, plan, _ = pricing.apply(result, result["recommended"], lines("99213", "83036", "82947", "36415"), benefits())
    claim = [rcm.ClaimLine(line["code"], line["description"], line["charge"], tuple(line["dx"]), allowed_override=line.get("allowed_override"),
                           package=line.get("package", "")) for line in claim_lines]
    adjudication = rcm.adjudicate(claim, plan)
    assert adjudication["totals"]["patient"] == pytest.approx(245.0)
    assert all("PKG" in line["carc"] for line in adjudication["lines"])
    saved = pricing.selection(result, result["recommended"], actor="biller")
    assert saved["packages"] == ["PKG-DM-CARE"] and saved["patient_saves"] == pytest.approx(59.20) and saved["followed_recommendation"]


def test_explanation_is_fact_checked_with_a_template_fallback():
    result = pricing.compare(lines("99213", "83036", "82947", "36415"), benefits=benefits(), service_date=DOS)
    good = pricing.explain(result, llm=lambda *a, **k: "You pay $245.00 for this visit [F1]. Billed one by one it would be $304.20 [F2].")
    assert good["ai"] and good["plain"].startswith("You pay $245.00") and "[F" not in good["plain"]
    invented = pricing.explain(result, llm=lambda *a, **k: "You pay $99.00 today [F1]. That is a great deal [F2].")
    assert not invented["ai"] and "withheld" in invented["problem"] and "$245.00" in invented["plain"]

    def down(*args, **kwargs):
        raise TimeoutError("LLM down")
    fallback = pricing.explain(result, llm=down)
    assert not fallback["ai"] and fallback["guard"]["ok"] and "TimeoutError" in fallback["problem"]
    assert "GOOD FAITH ESTIMATE" in pricing.gfe_text(result, patient="Test Patient")


def test_catalog_lists_every_package_with_reference_prices():
    rows = pricing.catalog(lambda code: {"price_2026": PRICES.get(code, 0)})
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) >= {"PKG-DM-CARE", "PKG-COLONOSCOPY", "PKG-KNEE-MRI"}
    assert by_id["PKG-KNEE-MRI"]["reference_gross"] == 3027 and by_id["PKG-KNEE-MRI"]["reference_cash"] == pytest.approx(1816.20)
    assert any(rate["payer_match"] == "care gap" for rate in by_id["PKG-KNEE-MRI"]["payer_rates"])


def test_payer_package_claim_remits_balanced_without_false_underpayment():
    from datetime import datetime

    from app.rcm import remit
    from app.rcm.gateway import SimulatedPayerGateway

    plan = benefits(coverage("Summit Commercial", "HMO", deductible=500, copay=0))
    claim = lines("99213", "83036", "82947", "36415")
    result = pricing.compare(claim, benefits=plan, service_date=DOS)
    priced, plan_used, _ = pricing.apply(result, result["recommended"], claim, plan)
    cycle = remit.run(priced, plan_used, primary_dx="E11.9", account={"Account_ID": "PKG-1", "Patient_Name": "Kwame Quinn",
                                                                       "Service_Date": DOS.isoformat()},
                      gateway=SimulatedPayerGateway(), now=datetime(2026, 12, 2, 9, 0))
    assert cycle["balanced"] and not cycle["variances"]
    assert cycle["posted"]["totals"]["allowed"] == pytest.approx(230.0)
    assert cycle["parsed"]["primary"]["claims"][0]["lines"][0]["code"] == "99213"
