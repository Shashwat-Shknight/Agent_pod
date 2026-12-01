"""RCM persistence: eligibility snapshots, patient accounts and remittance, saved to the EHR in Snowflake.

Sheets written (EHR.SHEETS, one row per encounter):
  Payer_Plan_Benefits  - the 271 benefits snapshot and accumulators before/after adjudication
  Patient_Balance      - the patient account: charges, allowed, adjustments, cost share, payments, aging
  Billing_Claims       - one line per adjudicated CPT (Source = "NuuCare RCM")
  Encounters           - primary diagnosis and status of the visit once it is coded and billed
Claims themselves stay in BILLING.CLAIMS; their JSON carries the submission and remittance history.

Every status change goes through the claim state machine (app.rcm.lifecycle) and is written to the
hash-chained RCM ledger (BILLING.RCM_EVENTS). Submission is gated by the scrubber (app.rcm.scrubber);
the 277CA and 835 are real X12 documents, and posting reads the parsed 835 (app.rcm.remit), which also
finds payments below contract.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.rcm import engine as rcm
from app.rcm import ledger, lifecycle, pricing, remit, risk, scrubber, x12
from app.rcm.gateway import REJECTION_ENTITY, get_gateway
from frontend.api_client import HealthcareApiClient
from frontend.ehr_chart import primary_coverage, secondary_coverage
from frontend.orders_service import service_date

MAX_POINTERS = 4  # 837P allows four diagnosis pointers per service line


def _money(value: Any) -> float:
    return rcm._number(value)


def patient_name(record: dict[str, Any], chart: dict[str, Any] | None) -> str:
    patient = (chart or {}).get("patient") or {}
    return str(patient.get("Legal_Name") or record.get("name") or "")


def diagnosis_codes(record: dict[str, Any]) -> list[str]:
    """Diagnoses that may go on a claim: only those the certified coder accepted, in matcher order."""
    codes = []
    for item in (record.get("code_results") or {}).get("icd10", []) or []:
        code = str((item or {}).get("ICD-10 Code") or "").strip().upper()
        decision = ((record.get("code_decisions") or {}).get(f"ICD:{code}") or {}).get("status")
        if code and decision == "Accepted" and code not in codes:
            codes.append(code)
    return codes


def benefit_rows(client: HealthcareApiClient | None = None) -> list[dict[str, Any]]:
    try:
        return (client or HealthcareApiClient()).get_sheet("Payer_Plan_Benefits").get("records", [])
    except Exception:  # noqa: BLE001 - benefits fall back to chart history when the sheet is unreachable
        return []


def encounter_benefits(record: dict[str, Any], chart: dict[str, Any] | None,
                       rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    coverage = primary_coverage(chart) if chart else {}
    dos = service_date(record)
    encounter_id = str(record.get("ehr_encounter_id") or record.get("id") or "")
    rows = [row for row in (rows or []) if str(row.get("Encounter_ID")) != encounter_id]
    accumulators = rcm.accumulators_from(rows, str(coverage.get("Member_ID") or ""), dos.year)
    prior = 0.0 if accumulators else rcm.history_liability(
        chart, str(record.get("ehr_patient_id") or ""), dos.year, exclude_encounter=encounter_id)
    return get_gateway().eligibility(coverage, dos, prior_liability=prior, accumulators=accumulators)


def encounter_secondary_benefits(record: dict[str, Any], chart: dict[str, Any] | None) -> dict[str, Any] | None:
    """Benefits of the secondary plan on the date of service (271), or None when there is no secondary."""
    coverage = secondary_coverage(chart) if chart else {}
    if not coverage.get("Payer_Name"):
        return None
    return get_gateway().eligibility(coverage, service_date(record))


def claim_lines(priced_rows: list[dict[str, Any]], order_lines: list[dict[str, Any]], dx_codes: list[str]) -> list[dict[str, Any]]:
    """Serializable claim lines with diagnosis pointers and authorization numbers.

    Ordered tests point at the diagnoses that justified them; the visit and other services point at
    the encounter's diagnoses (up to four, primary first).
    """
    by_code = {line["code"]: line for line in order_lines}
    lines = []
    for row in priced_rows:
        code = str(row.get("CPT/HCPCS Code") or "").strip()
        order = by_code.get(code) or {}
        # A pointer must reference a diagnosis on the claim (837 HI segment): problem-list codes that
        # were not addressed in this visit cannot be billed, so they never become pointers.
        pointers = [code_ for code_ in order.get("linked_dx") or [] if code_ in dx_codes] or dx_codes
        quantity = rcm._number(row.get("Quantity"), 1.0) or 1.0
        lines.append({
            "code": code,
            "description": str(row.get("Service Description") or order.get("service") or ""),
            "charge": _money(row.get("Gross Charge")),
            "units": quantity,
            "dx": list(dict.fromkeys(pointers))[:MAX_POINTERS],
            "auth_required": bool(order.get("prior_auth_required")),
            "auth_number": str(order.get("auth_number") or ""),
            "order_id": str(order.get("order_id") or ""),
        })
    return lines


def adjudicate_lines(lines: list[dict[str, Any]], benefits: dict[str, Any], dx_codes: list[str],
                     secondary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Primary payer adjudication, then the secondary payer (coordination of benefits) when there is one."""
    claim = [rcm.ClaimLine(line["code"], line["description"], line["charge"], tuple(line.get("dx") or ()),
                           bool(line.get("auth_required")), str(line.get("auth_number") or ""), line.get("units") or 1.0,
                           str(line.get("bundled") or ""), line.get("allowed_override"), package=str(line.get("package") or ""))
             for line in lines]
    primary = get_gateway().remittance(claim, benefits, primary_dx=dx_codes[0] if dx_codes else "")
    return rcm.coordinate_benefits(primary, secondary) if secondary else primary


def save_send_to_rcm(record: dict[str, Any], chart: dict[str, Any] | None, benefits: dict[str, Any],
                     adjudication: dict[str, Any], *, collected_at_visit: float = 0.0,
                     client: HealthcareApiClient | None = None, actor: str = "system",
                     pricing_choice: dict[str, Any] | None = None) -> dict[str, Any]:
    """Persist the benefits snapshot, open the patient account and stamp the encounter's diagnosis.

    ``pricing_choice`` (app.rcm.pricing.selection) records how the encounter was priced - item by item, a hospital
    package, a payer package rate or a patient election - on the ledger event."""
    client = client or HealthcareApiClient()
    patient_id = str(record.get("ehr_patient_id") or "")
    encounter_id = str(record.get("ehr_encounter_id") or record.get("id") or "")
    if not patient_id or not encounter_id:
        raise ValueError("The encounter must be linked to an EHR patient and encounter before it is billed.")
    mrn = str(record.get("mrn") or ((chart or {}).get("patient") or {}).get("MRN") or "")
    name = patient_name(record, chart)
    coverage = primary_coverage(chart) if chart else {}
    guarantor = rcm.guarantor_name(name, coverage)
    account = rcm.new_account(
        patient_id=patient_id, mrn=mrn, encounter_id=encounter_id, patient_name=name,
        service_date=service_date(record), benefits=benefits, adjudication=adjudication, guarantor=guarantor,
        collected_at_visit=collected_at_visit,
    )
    existing = next((row for row in client.get_sheet("Patient_Balance").get("records", [])
                     if str(row.get("Account_ID")) == encounter_id), None)
    if existing and str(existing.get("Claim_Status") or "") not in {"Ready to submit", "Rejected", "Draft", ""}:
        raise ValueError(
            f"Account {encounter_id} is already {existing.get('Claim_Status')} with the payer; "
            "a corrected claim is needed to change it, so the posted account was left unchanged."
        )
    if existing:  # re-sending before submission keeps payments already posted
        for field in ("Patient_Payments", "Financial_Assistance", "Claim_IDs", "Denial_Status", "Denial_History"):
            account[field] = existing.get(field) or account.get(field)
        if not collected_at_visit:
            account["Patient_Paid_At_Discharge"] = existing.get("Patient_Paid_At_Discharge") or 0.0
        account = rcm.refresh_account(account)
    origin = existing or {"Account_ID": encounter_id, "Encounter_ID": encounter_id, "Patient_ID": patient_id, "Claim_Status": ""}
    event = "sent_self_pay" if account["Claim_Status"] == "Self-pay" else "sent_to_rcm"
    totals = adjudication.get("totals") or {}
    account, spec = lifecycle.advance(account, event, actor=actor, before=origin, record=False, payload={
        "service_date": account.get("Service_Date"), "payer": benefits.get("payer"), "payer_class": benefits.get("payer_class"),
        "charge": totals.get("charge"), "allowed": totals.get("allowed"), "payer_expected": totals.get("payer"),
        "secondary_expected": totals.get("secondary", 0.0), "patient": totals.get("patient"), "expected_denied": totals.get("denied"),
        "bundled": totals.get("bundled", 0.0), "codes": [line.get("code") for line in adjudication.get("lines") or []],
        "resend": bool(existing),
        "pricing": {key: pricing_choice.get(key) for key in (
            "option", "kind", "label", "packages", "recommended", "followed_recommendation", "patient", "itemized_patient",
            "patient_saves", "election", "pack_version")} if pricing_choice else None})
    client.upsert_patient_records(patient_id, "Patient_Balance", [account], "Account_ID")
    lifecycle.write(account, spec)
    client.upsert_patient_records(patient_id, "Payer_Plan_Benefits", [rcm.benefits_row(
        benefits, patient_id=patient_id, mrn=mrn, encounter_id=encounter_id, guarantor=guarantor, account=account)],
        "Benefit_Key")
    dx_codes = diagnosis_codes(record)
    primary = next((item for item in (record.get("code_results") or {}).get("icd10", [])
                    if str(item.get("ICD-10 Code") or "").upper() == (dx_codes[0] if dx_codes else "")), {})
    client.upsert_patient_records(patient_id, "Encounters", [{
        "Encounter_ID": encounter_id,
        "MRN": mrn,
        "Status": "Coded - sent to billing",
        "Primary_Diagnosis_Code": dx_codes[0] if dx_codes else None,
        "Primary_Diagnosis": primary.get("Matched Disease/Injury") or None,
        "Secondary_Diagnosis_Codes": ";".join(dx_codes[1:]),
    }], "Encounter_ID")
    return account


def load_accounts(include_history: bool = True, client: HealthcareApiClient | None = None,
                  today: date | None = None) -> list[dict[str, Any]]:
    """Patient accounts from Patient_Balance, plus accounts derived from the chart's claim history."""
    client = client or HealthcareApiClient()
    today = today or date.today()
    accounts = [rcm.refresh_account(row, today) for row in client.get_sheet("Patient_Balance").get("records", [])]
    if include_history:
        known = {row.get("Encounter_ID") for row in accounts}
        patients = {str(row.get("Patient_ID")): row for row in client.get_sheet("Patient_Master").get("records", [])}
        claims = client.get_sheet("Billing_Claims").get("records", [])
        accounts += [row for row in rcm.accounts_from_chart_claims(claims, patients, today) if row.get("Encounter_ID") not in known]
    return accounts


def save_account(account: dict[str, Any], client: HealthcareApiClient | None = None) -> dict[str, Any]:
    if account.get("Source") != "NuuCare RCM":
        raise ValueError("Accounts from the chart's claim history are read-only here.")
    client = client or HealthcareApiClient()
    saved = client.upsert_patient_records(str(account["Patient_ID"]), "Patient_Balance", [account], "Account_ID")
    return saved[0] if saved else account


def billing_history(chart: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The patient's billed lines from the chart (duplicate-claim edit)."""
    return [row for row in ((chart or {}).get("records") or {}).get("Billing_Claims") or [] if isinstance(row, dict)]


def remittance_lines(client: HealthcareApiClient | None = None) -> list[dict[str, Any]]:
    """Allowed vs charge per payer and service from posted 835s and paid chart claims (payer evidence for pricing)."""
    try:
        rows = (client or HealthcareApiClient()).get_sheet("Billing_Claims").get("records", [])
    except Exception:  # noqa: BLE001 - pricing falls back to the contract without remittance history
        rows = []
    try:
        events = ledger.events()
    except Exception:  # noqa: BLE001
        events = []
    return pricing.remittance_lines(rows, events)


def remittance_outcomes(client: HealthcareApiClient | None = None) -> list[dict[str, Any]]:
    """Adjudicated line outcomes across all patients: what the risk model learns from."""
    try:
        rows = (client or HealthcareApiClient()).get_sheet("Billing_Claims").get("records", [])
    except Exception:  # noqa: BLE001 - the model falls back to its priors without history
        rows = []
    try:
        events = ledger.events()
    except Exception:  # noqa: BLE001
        events = []
    return risk.outcomes_from(rows, events)


def scrub_account(record: dict[str, Any], chart: dict[str, Any] | None, account: dict[str, Any] | None,
                  claims: list[dict[str, Any]] | None = None, *, actor: str = "system", record_event: bool = False,
                  benefits: dict[str, Any] | None = None, outcomes: list[dict[str, Any]] | None = None,
                  today: date | None = None) -> dict[str, Any]:
    """Run the scrubber and the denial-risk model for an encounter's claim; optionally log it to the ledger."""
    estimate = record.get("bill_estimate") or {}
    encounter_id = str(record.get("ehr_encounter_id") or record.get("id") or "")
    account = account or {"Account_ID": encounter_id, "Encounter_ID": encounter_id, "Patient_ID": record.get("ehr_patient_id"),
                          "Service_Date": service_date(record).isoformat(), "Claim_Status": ""}
    benefits = benefits or encounter_benefits(record, chart, benefit_rows())
    lines = estimate.get("claim_lines") or []
    dx_codes = diagnosis_codes(record)
    result = scrubber.scrub(account=account, lines=lines, claims=claims or [], benefits=benefits, dx_codes=dx_codes,
                            history=billing_history(chart), today=today)
    result["risk"] = risk.score(lines=lines, findings=result["findings"], payer_class=benefits.get("payer_class", "Commercial"),
                                payer=benefits.get("payer", ""), outcomes=remittance_outcomes() if outcomes is None else outcomes)
    if record_event and lifecycle.allowed(account, "scrubbed"):
        compact = [{key: item.get(key) for key in ("edit", "severity", "code", "title", "owner", "fix", "root_cause", "expected_carc")}
                   for item in result["findings"]]
        lifecycle.advance(account, "scrubbed", actor=actor, payload={
            "clean": result["clean"], "errors": result["errors"], "warnings": result["warnings"], "findings": compact,
            "risk": result["risk"]["probability"], "risk_band": result["risk"]["band"], "pack_version": result["pack_version"]})
    return result


def submit_claims(account: dict[str, Any], claims: list[dict[str, Any]], *, client: HealthcareApiClient | None = None,
                  now: datetime | None = None, actor: str = "system", scrub: dict[str, Any] | None = None,
                  override_reason: str = "") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Send the encounter's claims to the clearinghouse (837) and read its 277CA acknowledgment.

    A scrub with errors blocks submission unless an authorized user gives an override reason (ledgered)."""
    now = now or datetime.now()
    if str(account.get("Claim_Status") or "") not in lifecycle.SUBMITTABLE:
        raise ValueError(f"Account {account.get('Account_ID')} is already {account.get('Claim_Status')}; it cannot be submitted again.")
    if not claims:
        raise ValueError("Generate the claims for this encounter before submitting them.")
    pending: list[dict[str, Any]] = []
    row = dict(account)
    if scrub is not None and not scrub.get("clean"):
        titles = "; ".join(f"{item['edit']} {item['title']}" for item in scrub["findings"] if item["severity"] == "error")
        if not override_reason.strip():
            raise ValueError(f"The scrubber blocked submission ({scrub.get('errors')} error(s): {titles}). "
                             "Fix them, or release with an override reason.")
        row, spec = lifecycle.advance(row, "scrub_override", actor=actor, detail=override_reason.strip(), record=False,
                                      payload={"reason": override_reason.strip(), "blocking": scrub.get("blocking") or []})
        pending.append(spec)
    gateway = get_gateway()
    results = []
    for claim in claims:
        accepted, problems = gateway.acknowledge(claim)
        info = claim.get("Patient Information") or {}
        results.append({"claim_id": claim["Claim ID"], "accepted": accepted, "problems": problems,
                        "entity": REJECTION_ENTITY.get(problems[0], "PR") if problems else "",
                        "amount": rcm._number(claim.get("Claim Amount") or claim.get("Total Facility Amount")),
                        "patient_name": info.get("Patient Name") or account.get("Patient_Name") or "",
                        "member_id": info.get("Member ID") or "", "service_date": account.get("Service_Date")})
    batch_id = f"B{now:%y%m%d%H%M%S}"
    provider = (claims[0].get("Rendering Provider") or claims[0].get("Provider Information") or {}) if claims else {}
    acknowledgment = x12.build_277ca(results, batch_id=batch_id, provider_npi=str((provider or {}).get("NPI") or ""), now=now)
    statuses = {item["claim_id"]: item for item in x12.parse_277ca(acknowledgment)["claims"]}
    stamp = now.strftime("%Y-%m-%d %H:%M")
    updated, rejected = [], []
    for claim in claims:
        ack = statuses.get(claim["Claim ID"], {})
        history = list(claim.get("Lifecycle") or [])
        history.append({"at": stamp, "event": "Submitted (837 to clearinghouse)"})
        if ack.get("status") == "Rejected":
            rejected.append(claim["Claim ID"])
            history.append({"at": stamp, "event": f"277CA rejected ({ack.get('category')}:{ack.get('status_code')}): {ack.get('message')}"})
            status = "Rejected"
        else:
            history.append({"at": stamp, "event": f"277CA accepted by payer · payer claim {ack.get('payer_claim_number', '')}"})
            status = "Accepted"
        updated.append({**claim, "Status": status, "Lifecycle": history, "Submitted At": stamp,
                        "Acknowledgment (X12 277CA)": acknowledgment, "Payer Claim Number": ack.get("payer_claim_number", "")})
    row["Claim_IDs"] = ";".join(claim["Claim ID"] for claim in claims)
    frequency = "7" if str(account.get("Denial_Status") or "") == "Corrected claim sent" else "1"
    row, spec = lifecycle.advance(row, "submitted", actor=actor, record=False, payload={
        "batch_id": batch_id, "claim_ids": [claim["Claim ID"] for claim in claims],
        "claim_types": [claim.get("Claim Type") for claim in claims], "frequency": frequency,
        "charge": rcm.money(sum(item["amount"] for item in results)), "service_date": account.get("Service_Date"),
        "scrub_clean": None if scrub is None else bool(scrub.get("clean")),
        "risk": None if scrub is None else (scrub.get("risk") or {}).get("probability")})
    pending.append(spec)
    row, spec = lifecycle.advance(row, "ack_rejected" if rejected else "ack_accepted", actor="clearinghouse (277CA)", record=False,
                                  payload={"batch_id": batch_id, "rejected": rejected,
                                           "problems": sorted({p for item in results for p in item["problems"]}),
                                           "payer_claim_numbers": {cid: item.get("payer_claim_number", "") for cid, item in statuses.items()}})
    pending.append(spec)
    row = rcm.refresh_account(row)
    save_account(row, client)
    for spec in pending:
        lifecycle.write(row, spec)
    return row, updated


def post_remittance(record: dict[str, Any], chart: dict[str, Any] | None, account: dict[str, Any],
                    claims: list[dict[str, Any]], *, client: HealthcareApiClient | None = None,
                    today: date | None = None, actor: str = "system",
                    mode: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Receive and post the payer's 835 for every claim of the encounter: build (simulated payer), parse,
    post from the parsed document, compare with the contract, move accumulators, statement the patient."""
    client = client or HealthcareApiClient()
    today = today or date.today()
    if str(account.get("Claim_Status") or "") != "Accepted":
        # Idempotent: a remittance is posted once, after the payer accepted the claim.
        raise ValueError(f"Account {account.get('Account_ID')} is {account.get('Claim_Status')}; a remittance needs an accepted claim.")
    estimate = record.get("bill_estimate") or {}
    lines = estimate.get("claim_lines") or []
    if not lines:
        raise ValueError("This encounter was sent to RCM before line-level adjudication existed; send it to RCM again.")
    dx_codes = diagnosis_codes(record)
    rows = benefit_rows(client)
    benefits = encounter_benefits(record, chart, rows)
    secondary = encounter_secondary_benefits(record, chart)
    provider = (claims[0].get("Rendering Provider") or claims[0].get("Provider Information") or {}) if claims else {}
    cycle = remit.run(lines, benefits, primary_dx=dx_codes[0] if dx_codes else "", secondary_benefits=secondary, claims=claims,
                      account=account, gateway=get_gateway(mode), payee_npi=str((provider or {}).get("NPI") or ""))
    if not cycle["balanced"]:
        raise ValueError("The 835 does not balance and was not posted: " + "; ".join(cycle["problems"][:3]))
    adjudication = cycle["posted"]
    adjudication.update(era=cycle["era"], variances=cycle["variances"], underpaid=cycle["underpaid"], simulation=cycle["simulation"])
    posted = rcm.post_remittance(account, adjudication, today)
    event = {"Paid": "remit_paid", "Partially denied": "remit_partial", "Denied": "remit_denied"}.get(posted["Claim_Status"], "remit_partial")
    totals = adjudication["totals"]
    posted, remit_spec = lifecycle.advance(posted, event, actor="payer (835)", before=account, record=False, payload={
        "payer": benefits.get("payer"), "payer_class": benefits.get("payer_class"), "trace": adjudication.get("trace"),
        "secondary_payer": adjudication.get("secondary_payer", ""), "charge": totals["charge"], "allowed": totals["allowed"],
        "paid": totals["payer"], "secondary_paid": totals.get("secondary", 0.0), "patient": totals["patient"],
        "denied": totals["denied"], "contractual": totals["contractual"], "service_date": account.get("Service_Date"),
        "denial_codes": sorted({code for line in adjudication["denied_lines"] for code in line["carc"]}),
        "lines": [{key: line.get(key) for key in ("code", "charge", "allowed", "payer", "secondary", "patient", "denied", "carc")}
                  for line in adjudication["lines"]],
        "simulation": cycle["simulation"].get("mode"), "balanced": cycle["balanced"]})
    pending = [remit_spec]
    if cycle["variances"]:
        posted, spec = lifecycle.advance(posted, "underpayment_found", actor="payment integrity", record=False, payload={
            "underpaid": cycle["underpaid"], "payer_shortfall": cycle["payer_shortfall"], "payer": benefits.get("payer"),
            "lines": [{key: item.get(key) for key in ("code", "kind", "expected_allowed", "paid_allowed", "expected_paid", "paid", "variance")}
                      for item in cycle["variances"]]})
        pending.append(spec)
    save_account(posted, client)
    for spec in pending:
        lifecycle.write(posted, spec)
    patient_id = str(account["Patient_ID"])
    encounter_id = str(account["Encounter_ID"])
    coverage = primary_coverage(chart) if chart else {}
    snapshot = rcm.benefits_row(benefits, patient_id=patient_id, mrn=str(account.get("MRN") or ""),
                                encounter_id=encounter_id, guarantor=str(account.get("Guarantor") or ""), account=posted)
    snapshot["Deductible_Met_After"] = rcm.money(benefits["deductible_met"] + adjudication["totals"]["deductible"])
    # The primary plan's accumulators move by the primary's cost share (before any secondary payment).
    snapshot["OOP_Met_After"] = rcm.money(benefits["oop_met"] + adjudication["totals"].get("primary_patient", adjudication["totals"]["patient"]))
    client.upsert_patient_records(patient_id, "Payer_Plan_Benefits", [snapshot], "Benefit_Key")

    by_code = {line["code"]: line for line in adjudication["lines"]}
    updated_claims, claim_rows = [], []
    for claim in claims:
        codes = [code for code in claim.get("CPT/HCPCS Codes") or []]
        claim_lines_ = [by_code[code] for code in codes if code in by_code]
        paid = rcm.money(sum(line["payer"] for line in claim_lines_))
        denied = [line for line in claim_lines_ if line["denied"]]
        status = "Denied" if claim_lines_ and len(denied) == len(claim_lines_) else "Partially denied" if denied else "Paid"
        history = list(claim.get("Lifecycle") or [])
        history.append({"at": today.isoformat(), "event": f"835 remittance posted: {status}, payer paid ${paid:,.2f}"})
        updated_claims.append({
            **claim, "Status": status, "Lifecycle": history,
            "Remittance": {
                "Payer Claim Control Number": next((line.get("payer_claim_number") for line in claim_lines_
                                                    if line.get("payer_claim_number")), rcm.control_number(claim["Claim ID"])),
                "Adjudication Date": today.isoformat(),
                "Paid Amount": paid,
                "Patient Responsibility": rcm.money(sum(line["patient"] for line in claim_lines_)),
                "Lines": claim_lines_,
                "EFT Trace": adjudication.get("trace", ""),
                "ERA (X12 835)": adjudication["era"]["primary"],
                "Secondary ERA (X12 835)": adjudication["era"].get("secondary", ""),
                "Variances": [item for item in adjudication.get("variances") or [] if item["code"] in codes],
            },
        })
        for line in claim_lines_:
            claim_rows.append({
                "Claim_ID": f"{claim['Claim ID']}:{line['code']}",
                "Encounter_ID": encounter_id,
                "MRN": account.get("MRN") or "",
                "Service_Date": account.get("Service_Date") or "",
                "CPT_HCPCS": line["code"],
                "Description": line["description"],
                "Units": 1,
                "Charge_USD": line["charge"],
                "Allowed_USD": line["allowed"],
                "Contractual_Adjustment_USD": rcm.money(line["contractual"] + line["denied"]),
                "Payment_USD": line["payer"],
                "Secondary_Payment_USD": line.get("secondary", 0.0),
                "Secondary_Payer": adjudication.get("secondary_payer") or "",
                "Patient_Balance_USD": line["patient"],
                "Payer": coverage.get("Payer_Name") or "",
                "Claim_Status": "Denied" if line["denied"] else "Paid",
                "Adjustment_Codes": ";".join(line["carc"]),
                "Diagnosis_Pointers": ";".join(line["dx"]),
                "Authorization_Number": line.get("auth_number") or "",
                "Currency": "USD",
                "Source": "NuuCare RCM",
            })
    if claim_rows:
        client.upsert_patient_records(patient_id, "Billing_Claims", claim_rows, "Claim_ID")
    client.upsert_patient_records(patient_id, "Encounters", [{"Encounter_ID": encounter_id, "Status": f"Billed - {posted['Claim_Status']}"}],
                                  "Encounter_ID")
    return posted, updated_claims, adjudication


# ---------------------------------------------------------------- denial work & payments (ledgered)
def record_event(account: dict[str, Any], event: str, *, actor: str = "system", detail: str = "",
                 payload: dict[str, Any] | None = None, client: HealthcareApiClient | None = None,
                 save: bool = True, before: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply a lifecycle event to an account, save it, then write the event to the ledger.

    ``before`` is the account as it was before the caller changed other fields (e.g. a write-off amount),
    so the transition is validated against the real starting status."""
    row, spec = lifecycle.advance(account, event, actor=actor, detail=detail, payload=payload, before=before, record=False)
    row = rcm.refresh_account(row)
    if save:
        row = save_account(row, client)
    lifecycle.write(row, spec)
    return row


def post_payment(account: dict[str, Any], amount: float, *, kind: str = "payment", actor: str = "system",
                 client: HealthcareApiClient | None = None) -> dict[str, Any]:
    """Patient payment, point-of-service payment or financial assistance: posted and ledgered."""
    updated = rcm.apply_payment(account, amount, kind=kind)
    event = "financial_assistance" if kind == "assistance" else "patient_payment"
    return record_event(updated, event, actor=actor, before=account, client=client,
                        detail=f"${amount:,.2f} {kind}", payload={"amount": rcm.money(amount), "kind": kind,
                                                                   "balance_after": updated.get("Delta_Patient_Balance")})


def account_events(account_id: str) -> list[dict[str, Any]]:
    try:
        return ledger.events(account_id)
    except Exception:  # noqa: BLE001 - the screens show the account without its ledger when it is unreachable
        return []


def ledger_events() -> list[dict[str, Any]]:
    """Every ledger event (all accounts), oldest first; empty when the ledger is unreachable."""
    try:
        return ledger.events()
    except Exception:  # noqa: BLE001
        return []
