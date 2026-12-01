r"""Demo revenue-cycle portfolio for the RCM Command Center (idempotent, removable).

    .venv\Scripts\python -m app.scripts.seed_rcm_demo            # dry run: print the 12 scenarios
    .venv\Scripts\python -m app.scripts.seed_rcm_demo --apply    # (re)write them, dated relative to today
    .venv\Scripts\python -m app.scripts.seed_rcm_demo --remove   # delete every DEMO-RCM account and its ledger events

Twelve encounters for existing demo patients (commercial, Medicare Advantage + Medicaid, Medicaid), each driven
through the real RCM engine: expected adjudication, scrubber, 837/277CA, the simulated payer's 835 (built, parsed
and posted), payment-variance checks, appeals and write-offs. Every step is written to the hash-chained ledger
with a back-dated timestamp, so charge lag, days to payment, aging and deadlines are realistic.

Only RCM data is written: Patient_Balance rows (Account_ID DEMO-RCM-####) and their ledger events. Encounters,
clinical notes and claims are not touched. Removing ledger events is an administrative cleanup of synthetic
data; the application itself never deletes from the ledger.
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from typing import Any

from app.db.settings import use_snowflake
from app.rcm import denials, ledger, lifecycle, remit, scrubber
from app.rcm import engine as rcm
from app.rcm.gateway import SimulatedPayerGateway

PREFIX = "DEMO-RCM-"
NPI = "1000000004"
DESCRIPTIONS = {"99213": "Office visit, established, low MDM", "99214": "Office visit, established, moderate MDM",
                "99215": "Office visit, established, high MDM", "83036": "Hemoglobin A1c", "80053": "Comprehensive metabolic panel",
                "80061": "Lipid panel", "84443": "Thyroid stimulating hormone (TSH)", "82306": "Vitamin D, 25-hydroxy",
                "84153": "Prostate specific antigen (PSA)", "70551": "MRI brain without contrast", "93000": "Electrocardiogram, 12-lead"}
CHARGES = {"99213": 323.0, "99214": 485.0, "99215": 650.0, "83036": 113.0, "80053": 251.0, "80061": 185.0, "84443": 169.0,
           "82306": 160.0, "84153": 120.0, "70551": 3100.0, "93000": 150.0}

# (patient, days since service, [(code, dx)], story, note)
SCENARIOS: list[tuple[str, int, list[tuple[str, str]], str, str]] = [
    ("P100001", 46, [("99213", "E11.65"), ("83036", "E11.65")], "paid", "Clean claim, paid per contract"),
    ("P100026", 39, [("99214", "I10"), ("80053", "I10")], "paid", "Clean claim, paid per contract"),
    ("P200025", 35, [("99213", "E11.65"), ("83036", "E11.65")], "paid", "Dual eligible: Medicare Advantage, then Medicaid (COB)"),
    ("P100003", 31, [("99213", "E11.65"), ("80061", "E78.5")], "underpaid", "Paid below contract (stale fee schedule)"),
    ("P100004", 27, [("99213", "E11.65"), ("84443", "E11.65")], "denied_open", "TSH without a supporting diagnosis: CO-50, open"),
    ("P100005", 50, [("99214", "G43.909"), ("70551", "G43.909")], "auth_overturned", "MRI without auth: CO-197, appeal won"),
    ("P200027", 58, [("99213", "E11.65"), ("82306", "E11.65")], "denied_writeoff", "Vitamin D: CO-50, appeal upheld, written off"),
    ("P100006", 12, [("99213", "J06.9")], "rejected", "Clearinghouse rejection: subscriber not found"),
    ("P100007", 6, [("99213", "E11.65"), ("84153", "E11.65")], "scrub_hold", "Held by the scrubber (PSA, NEC-001)"),
    ("P100008", 160, [("99214", "I10"), ("93000", "R07.9")], "ready_late", "Never submitted: close to timely filing"),
    ("P100009", 80, [("99215", "E11.65"), ("80053", "E11.65"), ("83036", "E11.65")], "patient_balance", "Deductible balance past due"),
    ("P200026", 22, [("99213", "J45.909")], "paid", "Medicaid, paid per contract"),
]


def _at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour, 0))


def _coverage(api, patient_id: str) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    chart = api.get_patient_chart(patient_id)
    rows = [row for row in (chart.get("records") or {}).get("Insurance") or [] if isinstance(row, dict)]
    primary = next((row for row in rows if str(row.get("Priority")).lower() == "primary"), rows[0] if rows else {})
    secondary = next((row for row in rows if str(row.get("Priority")).lower() == "secondary"), None)
    return primary, secondary, chart.get("patient") or {}


def _lines(items: list[tuple[str, str]], story: str) -> list[dict[str, Any]]:
    out = []
    for code, dx in items:
        line = {"code": code, "description": DESCRIPTIONS[code], "charge": CHARGES[code], "units": 1, "dx": [dx]}
        if code == "70551":
            line["auth_required"] = True
        out.append(line)
    return out


def _claims(account_id: str, lines: list[dict[str, Any]], patient: dict[str, Any], member_id: str, payer: str) -> list[dict[str, Any]]:
    claims = []
    for claim_type, mine in (("837P", [l for l in lines if l["code"].startswith("992")]), ("837I", [l for l in lines if not l["code"].startswith("992")])):
        if not mine:
            continue
        claims.append({
            "Claim ID": f"CLM-{account_id[-4:]}{claim_type[-1]}", "Claim Type": claim_type, "Encounter ID": account_id,
            "CPT/HCPCS Codes": [line["code"] for line in mine], "Place of Service": "11", "Bill Type": "131",
            "Claim Amount": round(sum(line["charge"] for line in mine), 2),
            "Charges": [{"CPT/HCPCS Codes": [line["code"]], "Charge Amount ($)": line["charge"], "Quantity": 1} for line in mine],
            "Patient Information": {"Patient Name": patient.get("Legal_Name", ""), "DOB": str(patient.get("DOB") or "")[:10],
                                    "Member ID": member_id, "Payer": payer},
            "Rendering Provider": {"Name": "Dr. Elena Ruiz", "NPI": NPI},
        })
    return claims


def _remit_payload(benefits, posted, cycle, service_date):
    totals = posted["totals"]
    return {"payer": benefits["payer"], "payer_class": benefits["payer_class"], "trace": posted.get("trace"),
            "secondary_payer": posted.get("secondary_payer", ""), "charge": totals["charge"], "allowed": totals["allowed"],
            "paid": totals["payer"], "secondary_paid": totals.get("secondary", 0.0), "patient": totals["patient"],
            "denied": totals["denied"], "contractual": totals["contractual"], "service_date": service_date,
            "denial_codes": sorted({code for line in posted["denied_lines"] for code in line["carc"]}),
            "lines": [{key: line.get(key) for key in ("code", "charge", "allowed", "payer", "secondary", "patient", "denied", "carc")}
                      for line in posted["lines"]],
            "simulation": cycle["simulation"].get("mode"), "balanced": cycle["balanced"], "seed": "RCM demo"}


def _history(row: dict[str, Any], when: datetime, action: str, detail: str, user: str = "demo.biller") -> dict[str, Any]:
    entries = denials.history(row) + [{"at": when.strftime("%Y-%m-%d %H:%M"), "action": action, "detail": detail, "by": user}]
    return {**row, "Denial_History": json.dumps(entries)}


def build(index: int, scenario, api, today: date) -> dict[str, Any]:
    patient_id, days, items, story, note = scenario
    account_id = f"{PREFIX}{index:04d}"
    primary, secondary_coverage, patient = _coverage(api, patient_id)
    dos = today - timedelta(days=days)
    benefits = rcm.plan_benefits(primary, dos)
    secondary = rcm.plan_benefits(secondary_coverage, dos) if secondary_coverage else None
    lines = _lines(items, story)
    expected = remit.coordinate(rcm.adjudicate(remit.to_claim_lines(lines), benefits, primary_dx=items[0][1]), secondary)
    row = rcm.new_account(patient_id=patient_id, mrn=str(patient.get("MRN") or ""), encounter_id=account_id,
                          patient_name=str(patient.get("Legal_Name") or ""), service_date=dos, benefits=benefits, adjudication=expected,
                          guarantor=str(patient.get("Legal_Name") or ""))
    row.update({"Source": "NuuCare RCM", "Demo_Scenario": note})
    origin = {"Account_ID": account_id, "Encounter_ID": account_id, "Patient_ID": patient_id, "Claim_Status": ""}
    row, _ = lifecycle.advance(row, "sent_to_rcm", actor="demo.coder", before=origin, at=_at(dos + timedelta(days=1), 9), payload={
        "service_date": dos.isoformat(), "payer": benefits["payer"], "payer_class": benefits["payer_class"],
        "charge": expected["totals"]["charge"], "payer_expected": expected["totals"]["payer"], "codes": [l["code"] for l in lines], "seed": "RCM demo"})
    if story == "ready_late":
        return {**row, "Claim_IDs": ""}
    submit_day = dos + timedelta(days=2)
    claims = _claims(account_id, lines, patient, benefits["member_id"], benefits["payer"])
    scrub = scrubber.scrub(account=row, lines=lines, claims=claims, benefits=benefits, dx_codes=[dx for _, dx in items], today=submit_day)
    row, _ = lifecycle.advance(row, "scrubbed", actor="demo.biller", at=_at(submit_day, 10), payload={
        "clean": scrub["clean"], "errors": scrub["errors"], "warnings": scrub["warnings"],
        "findings": [{key: item.get(key) for key in ("edit", "severity", "code", "title", "owner", "fix", "root_cause", "expected_carc")}
                     for item in scrub["findings"]], "seed": "RCM demo"})
    if story == "scrub_hold":
        return row
    if not scrub["clean"]:
        reason = {"denied_open": "Ordered for fatigue work-up; will appeal if denied",
                  "auth_overturned": "Urgent imaging; retro-authorization requested from the payer",
                  "denied_writeoff": "Physician requested despite the LCD; patient informed"}.get(story, "Released by supervisor")
        row, _ = lifecycle.advance(row, "scrub_override", actor="demo.supervisor", detail=reason, at=_at(submit_day, 10),
                                   payload={"reason": reason, "blocking": scrub["blocking"], "seed": "RCM demo"})
    row["Claim_IDs"] = ";".join(claim["Claim ID"] for claim in claims)
    row, _ = lifecycle.advance(row, "submitted", actor="demo.biller", at=_at(submit_day, 11), payload={
        "claim_ids": [claim["Claim ID"] for claim in claims], "claim_types": [claim["Claim Type"] for claim in claims],
        "frequency": "1", "charge": expected["totals"]["charge"], "service_date": dos.isoformat(), "scrub_clean": scrub["clean"], "seed": "RCM demo"})
    if story == "rejected":
        row, _ = lifecycle.advance(row, "ack_rejected", actor="clearinghouse (277CA)", at=_at(submit_day, 13), payload={
            "rejected": [claim["Claim ID"] for claim in claims], "problems": ["subscriber/member ID not found at payer"], "seed": "RCM demo"})
        return rcm.refresh_account(row, today)
    row, _ = lifecycle.advance(row, "ack_accepted", actor="clearinghouse (277CA)", at=_at(submit_day, 13), payload={"seed": "RCM demo"})

    def post(current, lines_now, when, mode):
        cycle = remit.run(lines_now, benefits, primary_dx=items[0][1], secondary_benefits=secondary, claims=claims, account=current,
                          gateway=SimulatedPayerGateway(mode), payee_npi=NPI, now=_at(when, 11))
        posted = cycle["posted"]
        updated = rcm.post_remittance(current, posted, when)
        event = {"Paid": "remit_paid", "Partially denied": "remit_partial", "Denied": "remit_denied"}[updated["Claim_Status"]]
        updated, _ = lifecycle.advance(updated, event, actor="payer (835)", before=current, at=_at(when, 11),
                                       payload=_remit_payload(benefits, posted, cycle, dos.isoformat()))
        if cycle["variances"]:
            updated, _ = lifecycle.advance(updated, "underpayment_found", actor="payment integrity", at=_at(when, 11), payload={
                "underpaid": cycle["underpaid"], "payer_shortfall": cycle["payer_shortfall"], "payer": benefits["payer"],
                "lines": [{key: item.get(key) for key in ("code", "kind", "expected_allowed", "paid_allowed", "expected_paid", "paid", "variance")}
                          for item in cycle["variances"]], "seed": "RCM demo"})
        return updated

    remit_day = submit_day + timedelta(days=14)
    row = post(row, lines, remit_day, "realistic" if story == "underpaid" else "contract")
    if row["Claim_Status"] in {"Denied", "Partially denied"}:
        row = _history(row, _at(remit_day, 11), "Denied by payer (835)", row.get("Denial_Reasons", ""), "payer")
    if story == "auth_overturned":
        appeal_day, decided = remit_day + timedelta(days=6), remit_day + timedelta(days=15)
        row = _history(row, _at(appeal_day, 15), "Appeal filed", "[AI draft (fact-checked)] Retro-authorization AUTH-DEMO-6 attached")
        row, _ = lifecycle.advance(row, "appeal_filed", actor="demo.biller", at=_at(appeal_day, 15),
                                   payload={"letter_source": "AI draft (fact-checked)", "fact_checked": True, "codes": ["CO-197"], "seed": "RCM demo"})
        row = _history(row, _at(decided, 10), "Appeal overturned", "Retro-authorization AUTH-DEMO-6 accepted", "payer")
        row, _ = lifecycle.advance(row, "appeal_overturned", actor="payer (appeal decision)", at=_at(decided, 10),
                                   detail="Retro-authorization accepted", payload={"seed": "RCM demo"})
        fixed = [{**line, "auth_number": "AUTH-DEMO-6"} if line.get("auth_required") else line for line in lines]
        row = post(row, fixed, decided + timedelta(days=5), "contract")
    elif story == "denied_writeoff":
        appeal_day, decided = remit_day + timedelta(days=6), remit_day + timedelta(days=15)
        row = _history(row, _at(appeal_day, 15), "Appeal filed", "[Template from the fact sheet] Medical-necessity appeal")
        row, _ = lifecycle.advance(row, "appeal_filed", actor="demo.biller", at=_at(appeal_day, 15),
                                   payload={"letter_source": "Template from the fact sheet", "codes": ["CO-50"], "seed": "RCM demo"})
        row = _history(row, _at(decided, 10), "Appeal upheld", "No supporting diagnosis on the claim", "payer")
        row, _ = lifecycle.advance(row, "appeal_upheld", actor="payer (appeal decision)", at=_at(decided, 10), payload={"seed": "RCM demo"})
        before = dict(row)
        row = denials.write_off(row, denials.WRITE_OFF_REASONS[1], "demo.manager")
        row, _ = lifecycle.advance(row, "written_off", actor="demo.manager", before=before, at=_at(decided + timedelta(days=2), 16),
                                   detail=denials.WRITE_OFF_REASONS[1], payload={"amount": row.get("Write_Off_Amount"), "seed": "RCM demo"})
    elif story == "patient_balance":
        paid_day = today - timedelta(days=10)
        before = dict(row)
        row = rcm.apply_payment(row, 50.0, kind="payment", today=paid_day)
        row, _ = lifecycle.advance(row, "patient_payment", actor="patient portal", before=before, at=_at(paid_day, 18),
                                   payload={"amount": 50.0, "kind": "payment", "seed": "RCM demo"})
    return rcm.refresh_account(row, today)


def remove(api) -> dict[str, int]:
    removed_rows = 0
    for patient_id in sorted({scenario[0] for scenario in SCENARIOS}):
        rows = (api.get_patient_chart(patient_id).get("records") or {}).get("Patient_Balance") or []
        keep = [row for row in rows if not str(row.get("Account_ID") or "").startswith(PREFIX)]
        if len(keep) != len(rows):
            api.replace_patient_records(patient_id, "Patient_Balance", keep)
            removed_rows += len(rows) - len(keep)
    if use_snowflake():
        from app.db import client

        events = client.execute("DELETE FROM BILLING.RCM_EVENTS WHERE ACCOUNT_ID LIKE %s", (PREFIX + "%",))
    else:
        path = ledger.ledger_path()
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        keep = [line for line in lines if f'"account_id": "{PREFIX}' not in line and f'"account_id":"{PREFIX}' not in line]
        events = len(lines) - len(keep)
        if events:
            path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    return {"accounts": removed_rows, "events": int(events or 0)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the demo portfolio (replaces an earlier one)")
    parser.add_argument("--remove", action="store_true", help="delete the demo portfolio")
    args = parser.parse_args(argv)
    for index, (patient_id, days, items, story, note) in enumerate(SCENARIOS, start=1):
        print(f"  {PREFIX}{index:04d}  {patient_id}  DOS -{days:>3}d  {'+'.join(code for code, _ in items):<22} {note}")
    if not (args.apply or args.remove):
        print("Dry run. Add --apply to write these accounts and their ledger events, or --remove to delete them.")
        return 0
    from frontend.api_client import HealthcareApiClient

    api = HealthcareApiClient()
    print("Removed:", remove(api))
    if args.remove:
        return 0
    today = date.today()
    for index, scenario in enumerate(SCENARIOS, start=1):
        row = build(index, scenario, api, today)
        api.upsert_patient_records(scenario[0], "Patient_Balance", [row], "Account_ID")
        print(f"  {row['Account_ID']}: {row['Claim_Status']:<17} {row.get('Denial_Status') or '':<12} balance ${row.get('Delta_Patient_Balance', 0):,.2f}")
    print("Verify:", ledger.verify())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
