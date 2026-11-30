"""Payer types and coordination of benefits (primary -> secondary -> patient)."""

from datetime import date

from frontend import rcm

DOS = date(2026, 6, 1)


def benefits(payer, plan, **extra):
    coverage = {"Payer_Name": payer, "Plan_Type": plan, "Status": "Active", "Member_ID": "M1", **extra}
    return rcm.plan_benefits(coverage, DOS)


def lines():
    return [rcm.ClaimLine("99213", "Office visit", 200.0, ("I10",)), rcm.ClaimLine("80053", "Metabolic panel", 100.0, ("I10",))]


def test_new_payer_types_are_recognised():
    assert rcm.payer_class({"Payer_Name": "TRICARE Select"}) == "TRICARE"
    assert rcm.payer_class({"Payer_Name": "Acme Workers Comp Carrier", "Plan_Type": "Workers' Compensation"}) == "Workers' Compensation"
    assert rcm.payer_class({"Payer_Name": "AARP Medicare Supplement Plan G"}) == "Medicare Supplement"
    assert rcm.payer_class({"Payer_Name": "Northstar Medicare Advantage"}) == "Medicare Advantage"


def test_workers_comp_patient_owes_nothing():
    result = rcm.adjudicate(lines(), benefits("Acme Workers Comp Carrier", "Workers' Compensation", Copay_USD=30, Annual_Deductible_USD=500))
    assert result["totals"]["patient"] == 0.0 and result["totals"]["payer"] == result["totals"]["allowed"]


def test_medicaid_secondary_pays_the_cost_share_except_nominal_copay():
    primary = rcm.adjudicate(lines(), benefits("Northstar Medicare Advantage", "Medicare Advantage", Copay_USD=20, Annual_Deductible_USD=0))
    secondary = benefits("State Medicaid Plan", "Medicaid", Copay_USD=4)
    result = rcm.coordinate_benefits(primary, secondary)
    assert result["secondary_rule"] == "medicaid_last_resort"
    assert result["totals"]["patient"] == 4.0  # the patient keeps only the Medicaid nominal copay
    assert result["totals"]["secondary"] == round(primary["totals"]["patient"] - 4.0, 2)
    assert result["totals"]["primary_patient"] == primary["totals"]["patient"]
    assert "OA-23" in result["lines"][1]["carc"]


def test_medigap_pays_coinsurance_not_deductible():
    primary = rcm.adjudicate(lines(), benefits("Medicare Part B", "Medicare"))
    result = rcm.coordinate_benefits(primary, benefits("AARP Medicare Supplement Plan G", "Medicare Supplement"))
    assert result["totals"]["patient"] == primary["totals"]["deductible"]  # Part B deductible stays with the patient
    assert result["totals"]["secondary"] == round(primary["totals"]["coinsurance"] + primary["totals"]["copay"], 2)


def test_commercial_secondary_uses_traditional_cob():
    primary = rcm.adjudicate(lines(), benefits("Athena Health Insurance", "PPO", Copay_USD=30, Annual_Deductible_USD=1500))
    secondary = benefits("BlueCross BlueShield", "PPO", Copay_USD=0, Annual_Deductible_USD=0)
    result = rcm.coordinate_benefits(primary, secondary)
    assert result["secondary_rule"] == "traditional_cob"
    assert 0 < result["totals"]["secondary"] <= primary["totals"]["patient"]
    assert abs(result["totals"]["secondary"] + result["totals"]["patient"] - primary["totals"]["patient"]) < 0.02


def test_inactive_secondary_or_denied_lines_are_not_paid():
    primary = rcm.adjudicate(
        [rcm.ClaimLine("70553", "MRI brain", 2000.0, ("R51.9",), auth_required=True)],
        benefits("Athena Health Insurance", "PPO", Annual_Deductible_USD=1500))
    assert primary["status"] == "Denied"
    result = rcm.coordinate_benefits(primary, benefits("State Medicaid Plan", "Medicaid"))
    assert result["totals"]["secondary"] == 0.0 and result["totals"]["patient"] == 0.0
    inactive = benefits("State Medicaid Plan", "Medicaid", Status="Terminated")
    assert rcm.coordinate_benefits(primary, inactive) is primary


def test_account_carries_secondary_amounts():
    primary = rcm.adjudicate(lines(), benefits("Northstar Medicare Advantage", "Medicare Advantage", Copay_USD=20))
    cob = rcm.coordinate_benefits(primary, benefits("State Medicaid Plan", "Medicaid", Copay_USD=4))
    account = rcm.new_account(patient_id="P1", mrn="MRN1", encounter_id="E1", patient_name="A B", service_date=DOS,
                              benefits=benefits("Northstar Medicare Advantage", "Medicare Advantage"), adjudication=cob, guarantor="A B")
    assert account["Secondary_Payer"] == "State Medicaid Plan"
    assert account["Secondary_Expected_Payment"] == cob["totals"]["secondary"]
    assert account["Patient_Responsibility"] == cob["totals"]["patient"]
