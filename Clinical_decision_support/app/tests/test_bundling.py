"""Bundled billing: panels, NCCI, global surgery, case rates, TEAM, 3-day window, OPPS packaging."""

from datetime import date, timedelta

from frontend import bundling, rcm

DOS = date(2026, 11, 24)


def line(code, charge=100.0, **extra):
    return {"code": code, "description": code, "charge": charge, "units": 1, "dx": ["M17.11"], **extra}


def past(code, days_ago, inpatient=False, dx=("M17.11",), charge=20000.0):
    return {"encounter_id": f"E-{code}", "code": code, "date": DOS - timedelta(days=days_ago), "inpatient": inpatient,
            "discharge": None, "dx": list(dx), "charge": charge, "source": "test"}


def run(lines, **kwargs):
    kwargs.setdefault("service_date", DOS)
    kwargs.setdefault("item_lookup", lambda code: None)
    return bundling.evaluate(lines, **kwargs)


def test_components_are_auto_mapped_to_the_lipid_panel():
    plan = run([line("82465", 50), line("83718", 75), line("84478", 60)])
    assert [l["code"] for l in plan["lines"]] == ["80061"] and plan["lines"][0]["charge"] == 185
    assert plan["replacements"][0]["remove"] == ["82465", "83718", "84478"]


def test_component_billed_with_its_panel_is_bundled():
    plan = run([line("80053", 251), line("84132", 50)])
    potassium = next(l for l in plan["lines"] if l["code"] == "84132")
    assert potassium["bundled"].startswith("Included in panel 80053")


def test_ncci_pair_and_modifier_release():
    plan = run([line("45385", 4950), line("45378", 4001)])
    assert next(l for l in plan["lines"] if l["code"] == "45378")["bundled"]
    released = run([line("45385"), line("45380")], modifiers={"45380": ["XS"]})
    assert not next(l for l in released["lines"] if l["code"] == "45380").get("bundled")


def test_em_with_minor_procedure_needs_modifier_25():
    plan = run([line("99213", 323), line("20610", 420)])
    assert next(l for l in plan["lines"] if l["code"] == "99213")["bundle_rule"] == "Global surgery"
    with_25 = run([line("99213", 323), line("20610", 420)], modifiers={"99213": ["25"]})
    assert not next(l for l in with_25["lines"] if l["code"] == "99213").get("bundled")


def test_post_op_visit_becomes_99024_but_xray_stays_payable():
    plan = run([line("99213", 323), line("73560", 421)], dx_codes=["M17.11"], history=[past("27447", 14)])
    codes = {l["code"]: l for l in plan["lines"]}
    assert "99024" in codes and codes["99024"]["charge"] == 0
    assert not codes["73560"].get("bundled")  # diagnostic radiology is excluded from the global package
    assert any(f["effect"] == "Separately payable" for f in plan["findings"])


def test_unrelated_visit_in_global_period_is_flagged_for_modifier_24():
    plan = run([line("99213", 323)], dx_codes=["J06.9"], history=[past("27447", 14)])
    assert plan["lines"][0]["code"] == "99213" and not plan["lines"][0].get("bundled")


def test_commercial_case_rate_bundles_the_two_week_xray():
    plan = run([line("73560", 421)], payer_name="Athena Health Insurance", history=[past("27447", 14)])
    assert plan["lines"][0]["bundled"] and plan["case_rate"]["role"] == "follow-up" and plan["case_rate"]["day"] == 15


def test_case_rate_anchor_spreads_one_rate_across_the_claim():
    plan = run([line("27447", 30000), line("C1776", 9850)], payer_name="Athena Health Insurance")
    assert round(sum(l["allowed_override"] for l in plan["lines"]), 2) == 24500
    assert plan["case_rate"]["role"] == "anchor"


def test_team_episode_for_medicare_ffs():
    plan = run([line("73560", 421)], payer_class="Medicare", history=[past("27447", 14)])
    assert plan["episode"]["category"] == "LEJR" and plan["episode"]["day"] == 15
    assert not plan["lines"][0].get("bundled")  # paid FFS, counted toward the episode
    after = run([line("73560", 421)], payer_class="Medicare", history=[past("27447", 31)])
    assert after["episode"] is None
    anchor = run([line("27447", 30000)], payer_class="Medicare")
    assert anchor["episode"]["role"] == "anchor" and anchor["episode"]["end"] == DOS + timedelta(days=29)


def test_team_does_not_apply_to_medicare_advantage_or_before_2026():
    assert run([line("73560")], payer_class="Medicare Advantage", history=[past("27447", 14)])["episode"] is None
    assert run([line("27447")], payer_class="Medicare", service_date=date(2025, 12, 1))["episode"] is None


def test_three_day_window_moves_outpatient_diagnostics_to_the_inpatient_claim():
    admission = {**past("27447", -2, inpatient=True), "date": DOS + timedelta(days=2)}
    plan = run([line("71046", 190), line("80048", 190)], payer_class="Medicare", history=[admission])
    assert all(l["bundle_rule"] == "3-day window" for l in plan["lines"])
    assert run([line("71046")], payer_class="Commercial", history=[admission])["lines"][0].get("bundled") is None


def test_opps_packaging_contrast_guidance_and_labs():
    plan = run([line("74177", 3650), line("Q9967", 6), line("80048", 190)], payer_class="Medicare")
    status = {l["code"]: l.get("bundle_rule") for l in plan["lines"]}
    assert status == {"74177": None, "Q9967": "OPPS packaging", "80048": "OPPS packaging"}
    lab_only = run([line("80048", 190), line("83036", 113)], payer_class="Medicare")
    assert not any(l.get("bundled") for l in lab_only["lines"])
    commercial = run([line("74177"), line("Q9967")], payer_class="Commercial")
    assert not any(l.get("bundled") for l in commercial["lines"])


def test_bundled_lines_adjudicate_to_zero_with_co97():
    benefits = rcm.plan_benefits({"Payer_Name": "Athena Health Insurance", "Plan_Type": "PPO", "Status": "Active",
                                  "Annual_Deductible_USD": 0, "Copay_USD": 0}, DOS)
    result = rcm.adjudicate([rcm.ClaimLine("73560", "Knee X-ray", 421.0, ("Z47.1",), bundled="Included in case rate"),
                             rcm.ClaimLine("27447", "TKA", 30000.0, ("M17.11",), allowed_override=24500.0)], benefits)
    xray, tka = result["lines"]
    assert xray["allowed"] == 0 and xray["bundled"] == 421.0 and xray["carc"] == ["CO-97"] and not xray["denied"]
    assert tka["allowed"] == 24500.0 and result["totals"]["bundled"] == 421.0 and result["status"] == "Paid"


def test_history_from_chart_claims_and_records():
    chart = {"records": {"Billing_Claims": [{"Encounter_ID": "ENC1", "CPT_HCPCS": "27447", "Service_Date": "2026-11-10",
                                             "Charge_USD": 30000, "Diagnosis_Pointers": "M17.11"}],
                         "Encounters": [{"Encounter_ID": "ENC1", "Type": "Outpatient Surgery", "Date": "2026-11-10"}]}}
    records = [{"ehr_patient_id": "P1", "ehr_encounter_id": "ENC2", "date": "20/11/2026", "ehr_encounter_type": "Inpatient",
                "bill_estimate": {"claim_lines": [{"code": "99223", "charge": 780, "dx": ["I50.9"]}]}}]
    items = bundling.history_from(chart, records, {"ehr_patient_id": "P1", "ehr_encounter_id": "ENC3"})
    assert [(i["code"], i["inpatient"]) for i in items] == [("27447", False), ("99223", True)]


def test_case_rate_does_not_absorb_unrelated_care():
    plan = run([line("99213", 323), line("80048", 190)], payer_name="Athena Health Insurance", dx_codes=["E11.65"], history=[past("27447", 14)])
    assert not any(l.get("bundled") for l in plan["lines"])
    assert any(f["effect"] == "Outside the case rate (unrelated)" for f in plan["findings"])


def test_related_diagnosis_block():
    assert bundling.related_dx(["M19.90"], ["M17.11"]) and bundling.related_dx(["Z47.1"], ["M17.11"])
    assert not bundling.related_dx(["E11.65"], ["M17.11"]) and bundling.related_dx(["E11.65"], [])
