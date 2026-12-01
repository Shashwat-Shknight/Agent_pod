r"""Demo history for bundled billing: a knee replacement two weeks ago for one Athena patient (idempotent).

    .venv\Scripts\python -m app.scripts.seed_bundling_demo            # dry run
    .venv\Scripts\python -m app.scripts.seed_bundling_demo --apply    # write through the API

Then open a new consultation for that patient (e.g. a post-op visit with a knee X-ray): Billing & RCM shows the
visit mapped to 99024 (global surgery) and the X-ray paid inside the Athena LEJR case rate (CO-97).
Re-run with --days-ago N to move the surgery date (the case-rate window is 30 days, the global period 90).
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta

from frontend.api_client import HealthcareApiClient

PATIENT_ID, MRN = "P200002", "MRN200002"
ENCOUNTER_ID = "ENC900000001"


def rows(days_ago: int) -> tuple[dict, list[dict]]:
    when = (date.today() - timedelta(days=days_ago)).isoformat() + "T00:00:00"
    encounter = {
        "Encounter_ID": ENCOUNTER_ID, "Patient_ID": PATIENT_ID, "MRN": MRN, "Date": when, "Discharge_Date": when,
        "Type": "Outpatient Surgery", "Department": "Orthopedics", "Provider": "Dr. Elena Ruiz", "Facility": "NuuCare Demo",
        "Status": "Completed", "Primary_Diagnosis_Code": "M17.11", "Primary_Diagnosis": "Unilateral primary osteoarthritis, right knee",
        "Source": "NuuCare demo (bundling)",
    }
    claims = [
        {"Claim_ID": f"DEMO-{ENCOUNTER_ID}:{code}", "Patient_ID": PATIENT_ID, "Encounter_ID": ENCOUNTER_ID, "MRN": MRN, "Service_Date": when,
         "CPT_HCPCS": code, "Description": description, "Units": 1, "Charge_USD": charge, "Allowed_USD": allowed,
         "Contractual_Adjustment_USD": round(charge - allowed, 2), "Payment_USD": allowed,
         "Patient_Balance_USD": 0, "Payer": "Athena Health Insurance", "Claim_Status": "Paid", "Diagnosis_Pointers": "M17.11",
         "Adjustment_Codes": "CO-45", "Currency": "USD", "Source": "NuuCare demo (bundling)"}
        for code, description, charge, allowed in (
            ("27447", "Total knee arthroplasty", 30000.0, 18800.0),
            ("C1776", "Joint device (implantable)", 9850.0, 5700.0),
        )
    ]
    return encounter, claims


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--days-ago", type=int, default=14)
    args = parser.parse_args(argv)
    encounter, claims = rows(args.days_ago)
    print(f"{PATIENT_ID} ({MRN}): outpatient knee replacement 27447 on {encounter['Date'][:10]} (Athena LEJR case rate $24,500)")
    if not args.apply:
        print("Dry run. Add --apply to write the encounter and 2 claim lines.")
        return 0
    client = HealthcareApiClient()
    client.upsert_patient_records(PATIENT_ID, "Encounters", [encounter], "Encounter_ID")
    client.upsert_patient_records(PATIENT_ID, "Billing_Claims", claims, "Claim_ID")
    print("Written: 1 encounter, 2 claim lines.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
