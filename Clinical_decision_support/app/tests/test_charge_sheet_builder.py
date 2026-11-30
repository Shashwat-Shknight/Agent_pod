"""Charge sheet code validation: every code on the 1,000-item sheet must be real and current."""

from app.scripts import build_charge_sheet_2026 as builder
from app.scripts import hospital_cdm_catalog as catalog

HCPCS, _ = builder._hcpcs_reference()


def test_active_hcpcs_with_matching_description_passes():
    result, official, problem = builder._check_code("J2405", "Ondansetron Injection, Per 1 mg", HCPCS)
    assert not problem and "ondansetron" in official.lower() and result.startswith("Verified")


def test_terminated_hcpcs_is_rejected():
    assert "terminated" in builder._check_code("J3370", "Vancomycin Injection, 500 mg", HCPCS)[2]
    assert "terminated" in builder._check_code("G6015", "IMRT Delivery", HCPCS)[2]


def test_wrong_description_is_rejected():
    assert "does not match" in builder._check_code("J2405", "Morphine Sulfate Injection, Up to 10 mg", HCPCS)[2]


def test_unknown_or_deleted_codes_are_rejected():
    assert "not in the CMS HCPCS file" in builder._check_code("J0001", "Made Up Drug, 1 mg", HCPCS)[2]
    # J9999 is real (unclassified antineoplastic drugs): a mismatched description is still rejected
    assert "does not match" in builder._check_code("J9999", "Made Up Drug, 1 mg", HCPCS)[2]
    assert "deleted CPT" in builder._check_code("99201", "New Patient Visit Level 1", HCPCS)[2]
    assert "deleted CPT" in builder._check_code("49585", "Umbilical Hernia Repair", HCPCS)[2]


def test_catalogue_is_valid_unique_and_reserve_is_known():
    keys = [entry[0] for department in catalog.DEPARTMENTS for entry in department[5]]
    assert len(keys) == len(set(keys))
    assert catalog.RESERVE <= set(keys)
    problems = [builder._check_code("" if key.startswith("#") else key, entry[1], HCPCS)[2]
                for department in catalog.DEPARTMENTS for entry in department[5] for key in [entry[0]]]
    assert not [p for p in problems if p]
    published = len(keys) - len(catalog.RESERVE)
    assert published == 916  # + 84 carried-over items = 1,000 on the 2026 sheet
