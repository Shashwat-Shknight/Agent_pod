"""Add secondary coverage to a few demo patients so coordination of benefits can be shown (idempotent).

    .venv\\Scripts\\python -m app.scripts.seed_payer_mix          # dry run: prints what would change
    .venv\\Scripts\\python -m app.scripts.seed_payer_mix --apply  # writes Insurance rows through the API

Scenarios (synthetic):
  * Medicare Advantage members who are also Medicaid eligible (dual eligible): Medicaid is secondary
  * Commercial members also covered on a spouse's plan: BlueCross BlueShield PPO is secondary
  * Commercial members who are military retirees' family: TRICARE Select is secondary to other insurance
Each secondary row has a fixed Coverage_ID (COV9 + patient number), so re-running changes nothing.
"""

from __future__ import annotations

import sys

from frontend.api_client import HealthcareApiClient

PLANS = (
    # (match primary payer, how many patients, secondary payer, plan type, deductible, copay, relationship)
    ("Northstar Medicare Advantage", 3, "State Medicaid Plan", "Medicaid", 0, 4, "Self"),
    ("Athena Health Insurance", 3, "BlueCross BlueShield", "PPO", 500, 0, "Spouse"),
    ("Care Gap Health", 2, "TRICARE Select", "TRICARE", 150, 0, "Spouse"),
)


def secondary_rows(insurance: list[dict]) -> list[dict]:
    primaries = sorted((row for row in insurance if str(row.get("Priority")).lower() == "primary"), key=lambda row: str(row["Patient_ID"]))
    has_secondary = {str(row["Patient_ID"]) for row in insurance if str(row.get("Priority")).lower() == "secondary"}
    rows = []
    for payer, count, secondary, plan, deductible, copay, relationship in PLANS:
        picked = [row for row in primaries if row.get("Payer_Name") == payer][-count:]  # the last patients of each payer
        for row in picked:
            number = str(row["Patient_ID"]).lstrip("P")
            rows.append({
                "Coverage_ID": f"COV9{number}",
                "Patient_ID": row["Patient_ID"],
                "Priority": "Secondary",
                "Payer_Name": secondary,
                "Member_ID": f"{secondary.split()[0][:4].upper()}-{number}",
                "Group_Number": f"{secondary.split()[0][:4].upper()}-GRP-2026",
                "Relationship_to_Subscriber": relationship,
                "Effective_Date": "2026-01-01T00:00:00",
                "Termination_Date": "2026-12-31T00:00:00",
                "Status": "Active",
                "Plan_Type": plan,
                "Assigned_PCP": row.get("Assigned_PCP"),
                "Annual_Deductible_USD": deductible,
                "Copay_USD": copay,
                "_exists": str(row["Patient_ID"]) in has_secondary,
            })
    return rows


def main(argv: list[str]) -> int:
    client = HealthcareApiClient()
    rows = secondary_rows(client.get_sheet("Insurance").get("records", []))
    apply = "--apply" in argv
    for row in rows:
        state = "exists" if row.pop("_exists") else ("adding" if apply else "would add")
        print(f"{row['Patient_ID']}: secondary {row['Payer_Name']} ({row['Plan_Type']}) - {state}")
        if apply:
            client.upsert_patient_records(str(row["Patient_ID"]), "Insurance", [row], "Coverage_ID")
    print(f"{len(rows)} secondary coverage row(s) {'written' if apply else 'planned (dry run; add --apply)'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
