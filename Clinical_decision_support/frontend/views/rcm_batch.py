"""Batch claims & denials: generate and submit claims in batches (837), post a batch remittance (835) with
approvals and denials, then work the denial queue (corrected claim, appeal, write-off)."""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from html import escape

import requests
import streamlit as st

from app.db.settings import use_snowflake
from frontend import denials, rcm, rcm_service
from frontend.claim_generation_page import (
    _claim_information_defaults,
    _split_opd_bill,
    build_ambient_bill,
    build_claim_record,
    validate_supporting_documents,
)
from frontend.claim_generator import determine_encounter_type
from frontend.ocr_service import merge_code_results
from frontend.supporting_documents import attach_document_ids_to_claim, load_document_repository
from frontend.ui.components import badge, card_title, page_title, render_banner, render_html_table, render_tiles
from frontend.ui.data import backend_error_message, record_chart, refresh_ehr_cache
from frontend.ui.shell import render_page
from frontend.ui.state import can, current_user, log_action, save_record
from frontend.views.charge_sheet import render_charge_sheet

FLASH = "rcm_batch_flash"
READY = {"Ready to submit", "Rejected"}
STATUS_TONE = {"Paid": "green", "Accepted": "blue", "Rejected": "red", "Denied": "red", "Partially denied": "amber",
               "Ready to submit": "gray", "Self-pay": "violet"}


# ------------------------------------------------------------------ data helpers
def _records_by_encounter() -> dict[str, dict]:
    return {str(r.get("ehr_encounter_id") or r.get("id")): r for r in st.session_state.get("records", [])}


def _claims() -> list[dict]:
    return st.session_state.setdefault("generated_claim_records", [])


def _claims_for(encounter_id: str) -> list[dict]:
    return [claim for claim in _claims() if str(claim.get("Encounter ID")) == str(encounter_id)]


def _persist_claims(updated: list[dict]):
    by_id = {claim["Claim ID"]: claim for claim in updated}
    claims = _claims()
    claims[:] = [by_id.pop(claim.get("Claim ID"), claim) for claim in claims] + list(by_id.values())
    if use_snowflake():
        from app.db import billing as billing_repo

        for claim in updated:
            billing_repo.save_claim(claim, actor=current_user()["username"])


def generate_claims_for(record: dict) -> list[dict]:
    """Claims for an encounter already sent to RCM, with the claim-form defaults (batch generation)."""
    estimate = record.get("bill_estimate")
    if not isinstance(estimate, dict) or not estimate.get("rows"):
        raise ValueError("the encounter has no released bill; send it to RCM from Billing & RCM first")
    encounter_id = str(record.get("ehr_encounter_id") or record.get("id"))
    source = str(estimate.get("encounter_type") or "OPD")
    bill = build_ambient_bill(record, estimate, merge_code_results(record.get("code_results"), record.get("imported_codes")))
    encounter_type = determine_encounter_type(bill, source)
    split = _split_opd_bill(bill) if encounter_type == "OPD" else {"837I": bill}
    information = _claim_information_defaults(bill, record)
    supporting = validate_supporting_documents(bill, record={**bill.get("patient", {}), **record}, session_state=st.session_state)
    try:
        repository = load_document_repository()
    except Exception:  # noqa: BLE001 - documents are optional for a draft claim
        repository = []
    existing = {claim.get("Claim Type"): claim for claim in _claims_for(encounter_id)}
    generated = []
    for claim_type, part in split.items():
        if not part.get("lines"):
            continue
        claim = build_claim_record(part, source, supporting_documents=supporting, claim_type=claim_type, claim_information=information)
        if claim_type in existing:
            claim["Claim ID"] = existing[claim_type]["Claim ID"]
            claim["Lifecycle"] = list(existing[claim_type].get("Lifecycle") or []) + claim["Lifecycle"]
        claim["Billing Entity"] = "Professional" if claim_type == "837P" else "Facility"
        attach_document_ids_to_claim(claim, repository)
        generated.append(claim)
    if not generated:
        raise ValueError("the released bill has no priced lines")
    _claims()[:] = [c for c in _claims() if not (str(c.get("Encounter ID")) == encounter_id and c.get("Claim Type") in split)]
    _persist_claims(generated)
    return generated


def _x12(value) -> str:
    return re.sub(r"[*~:^]", " ", str(value or "")).strip()


def batch_837(claims: list[dict], corrected: set[str] | None = None, now: datetime | None = None) -> str:
    """One interchange (ISA/IEA) with a functional group per claim format and one transaction per claim."""
    now = now or datetime.now()
    corrected = corrected or set()
    control = now.strftime("%y%m%d%H%M")[-9:]
    out = [f"ISA*00*          *00*          *ZZ*NUUCARE        *ZZ*CLEARINGHOUSE  *{now:%y%m%d}*{now:%H%M}*^*00501*{control}*0*T*:~"]
    groups = 0
    for claim_type, version in (("837P", "005010X222A1"), ("837I", "005010X223A2")):
        group = [claim for claim in claims if claim.get("Claim Type") == claim_type]
        if not group:
            continue
        groups += 1
        out.append(f"GS*HC*NUUCARE*CLEARINGHOUSE*{now:%Y%m%d}*{now:%H%M}*{groups}*X*{version}~")
        for index, claim in enumerate(group, start=1):
            info = claim.get("Patient Information") or {}
            name = str(info.get("Patient Name") or "").split()
            last, first = (name[-1] if name else ""), " ".join(name[:-1])
            frequency = "7" if str(claim.get("Encounter ID")) in corrected else "1"
            place = claim.get("Place of Service") or str(claim.get("Bill Type") or "13")[:2]
            segments = [
                f"ST*837*{index:04d}*{version}~",
                f"BHT*0019*00*{_x12(claim['Claim ID'])}*{now:%Y%m%d}*{now:%H%M}*CH~",
                f"NM1*IL*1*{_x12(last)}*{_x12(first)}****MI*{_x12(info.get('Member ID'))}~",
                f"NM1*PR*2*{_x12(info.get('Payer'))}~",
                f"CLM*{_x12(claim['Claim ID'])}*{float(claim.get('Claim Amount') or 0):.2f}***{_x12(place)}:B:{frequency}*Y*A*Y*Y~",
            ]
            if claim.get("Prior Authorization Number"):
                segments.append(f"REF*G1*{_x12(str(claim['Prior Authorization Number']).split(';')[0])}~")
            dx = [str(code).replace(".", "") for code in claim.get("ICD-10 Codes") or []][:12]
            if dx:
                segments.append("HI*" + "*".join(("ABK:" if i == 0 else "ABF:") + code for i, code in enumerate(dx)) + "~")
            for line_no, charge in enumerate(claim.get("Charges") or [], start=1):
                code = (charge.get("CPT/HCPCS Codes") or [""])[0]
                amount = float(charge.get("Charge Amount ($)") or 0)
                quantity = charge.get("Quantity") or 1
                segments.append(f"LX*{line_no}~")
                if claim_type == "837P":
                    segments.append(f"SV1*HC:{_x12(code)}*{amount:.2f}*UN*{quantity}***1~")
                else:
                    segments.append(f"SV2*{_x12(charge.get('Revenue Code'))}*HC:{_x12(code)}*{amount:.2f}*UN*{quantity}~")
            segments.append(f"SE*{len(segments) + 1}*{index:04d}~")
            out += segments
        out.append(f"GE*{len(group)}*{groups}~")
    out.append(f"IEA*{groups}*{control}~")
    return "\n".join(out) + "\n"


def remittance_csv(results: list[dict]) -> str:
    buffer = io.StringIO()
    fields = ["Account", "MRN", "Patient", "Claim status", "CPT", "Charge", "Allowed", "Primary paid", "Secondary paid",
              "Patient owes", "Decision", "Adjustment codes"]
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for result in results:
        for line in result["adjudication"]["lines"]:
            writer.writerow({
                "Account": result["account"]["Account_ID"], "MRN": result["account"].get("MRN"),
                "Patient": result["account"].get("Patient_Name"), "Claim status": result["account"]["Claim_Status"],
                "CPT": line["code"], "Charge": line["charge"], "Allowed": line["allowed"], "Primary paid": line["payer"],
                "Secondary paid": line.get("secondary", 0.0), "Patient owes": line["patient"],
                "Decision": "Denied" if line["denied"] else "Approved", "Adjustment codes": ";".join(line["carc"]),
            })
    return buffer.getvalue()


def _money(value) -> str:
    return f"${rcm._number(value):,.2f}"


# ------------------------------------------------------------------ actions
def _flash(kind, message):
    st.session_state[FLASH] = (kind, message)


def _submit_batch(selected: list[dict], records: dict):
    submitted, rejected, problems, corrected, sent_claims = [], [], [], set(), []
    for account in selected:
        encounter_id = str(account["Encounter_ID"])
        record = records.get(encounter_id)
        try:
            claims = _claims_for(encounter_id) or (generate_claims_for(record) if record else [])
            if not claims:
                raise ValueError("no claims and no encounter record to generate them from")
            if account.get("Denial_Status") == "Corrected claim sent":
                corrected.add(encounter_id)
            posted, updated = rcm_service.submit_claims(account, claims)
            _persist_claims(updated)
            sent_claims += updated
            (rejected if posted["Claim_Status"] == "Rejected" else submitted).append(encounter_id)
            if record:
                record["rcm_account"] = {**(record.get("rcm_account") or {}), "account_id": posted["Account_ID"], "status": posted["Claim_Status"]}
                save_record(record)
        except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
            problems.append(f"{encounter_id}: {backend_error_message(error)}")
    if sent_claims:
        st.session_state["rcm_batch_837"] = batch_837(sent_claims, corrected)
    log_action("claim.batch_submit", f"{len(submitted)} accepted, {len(rejected)} rejected, {len(problems)} failed")
    refresh_ehr_cache()
    message = f"Batch sent: {len(submitted)} accepted by the payer (277CA)" + (f", {len(rejected)} rejected" if rejected else "")
    _flash("error" if problems and not submitted else "success", message + (" · Not sent: " + "; ".join(problems) if problems else ""))


def _remit_batch(selected: list[dict], records: dict):
    results, problems = [], []
    for account in selected:
        encounter_id = str(account["Encounter_ID"])
        record = records.get(encounter_id)
        if not record:
            problems.append(f"{encounter_id}: encounter record not found in this workspace")
            continue
        try:
            claims = _claims_for(encounter_id)
            posted, updated, adjudication = rcm_service.post_remittance(record, record_chart(record), account, claims)
            _persist_claims(updated)
            if posted["Claim_Status"] in {"Denied", "Partially denied"}:
                posted = denials.add_history(posted, "Denied by payer (835)",
                                             ", ".join(f"{c}: {rcm.carc_text().get(c, '')}" for c in denials.reasons(posted)),
                                             current_user()["username"])
                posted["Denial_Status"] = denials.OPEN
                posted = rcm_service.save_account(posted)
            record["rcm_account"] = {"account_id": posted["Account_ID"], "status": posted["Claim_Status"],
                                     "patient_responsibility": posted["Patient_Responsibility"],
                                     "payer_expected": posted["Payer_Expected_Payment"]}
            record["rcm_status"] = f"Adjudicated · {posted['Claim_Status']}"
            save_record(record)
            results.append({"account": posted, "adjudication": adjudication})
        except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
            problems.append(f"{encounter_id}: {backend_error_message(error)}")
    st.session_state["rcm_batch_835"] = results
    approved = sum(1 for r in results if r["account"]["Claim_Status"] == "Paid")
    log_action("claim.batch_remittance", f"{len(results)} posted, {approved} approved, {len(results) - approved} with denials")
    refresh_ehr_cache()
    _flash("success" if results else "error",
           f"835 batch posted: {approved} approved, {len(results) - approved} with denials" + (" · " + "; ".join(problems) if problems else ""))


def _correct(account, record, auth_number, supporting_dx):
    user = current_user()["username"]
    estimate = record.setdefault("bill_estimate", {})
    fixed, changes = denials.correct_lines(estimate.get("claim_lines") or [], auth_number=auth_number, supporting_dx=supporting_dx)
    if not changes:
        _flash("error", "Nothing was corrected: add the retro-authorization number or a supporting diagnosis that is on the claim.")
        return
    estimate["claim_lines"] = fixed
    save_record(record)
    try:
        generate_claims_for(record)
        row = denials.add_history(account, "Corrected claim (frequency 7)", "; ".join(changes), user)
        row.update({"Claim_Status": "Ready to submit", "Denial_Status": "Corrected claim sent", "Claim_Frequency_Code": "7"})
        rcm_service.save_account(rcm.refresh_account(row))
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        _flash("error", f"Corrected claim not saved: {backend_error_message(error)}")
        return
    log_action("denial.corrected_claim", f"{account['Account_ID']}: {'; '.join(changes)}")
    refresh_ehr_cache()
    _flash("success", f"Corrected claim ready for {account['Account_ID']}: submit it with the next batch (tab 1).")


def _appeal(account, record, auth_number, supporting_dx, letter, corrected_info):
    user = current_user()["username"]
    lines = (record.get("bill_estimate") or {}).get("claim_lines") or []
    outcome, explanation = denials.appeal_outcome(account, lines, auth_number=auth_number, supporting_dx=supporting_dx,
                                                  corrected_info=corrected_info)
    row = denials.add_history(account, "Appeal filed", letter.strip()[:400] or "Appeal letter attached", user)
    try:
        if outcome == "Overturned":
            fixed, changes = denials.correct_lines(lines, auth_number=auth_number, supporting_dx=supporting_dx)
            record["bill_estimate"]["claim_lines"] = fixed
            save_record(record)
            claims = generate_claims_for(record)
            row["Claim_Status"] = "Accepted"  # the appeal decision arrives as a new 835
            posted, updated, _ = rcm_service.post_remittance(record, record_chart(record), row, claims)
            _persist_claims(updated)
            posted = denials.add_history({**posted, "Denial_History": row["Denial_History"]}, "Appeal overturned", explanation, user)
            posted["Denial_Status"] = "Overturned" if posted["Claim_Status"] == "Paid" else denials.OPEN
            rcm_service.save_account(posted)
        else:
            row = denials.add_history(row, "Appeal upheld", explanation, user)
            row["Denial_Status"] = "Upheld"
            rcm_service.save_account(row)
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        _flash("error", f"Appeal not recorded: {backend_error_message(error)}")
        return
    log_action("denial.appeal", f"{account['Account_ID']}: {outcome}")
    refresh_ehr_cache()
    _flash("success" if outcome == "Overturned" else "warning", explanation)


def _write_off(account, reason):
    try:
        rcm_service.save_account(denials.write_off(account, reason, current_user()["username"]))
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        _flash("error", f"Write-off not saved: {backend_error_message(error)}")
        return
    log_action("denial.write_off", f"{account['Account_ID']}: {reason}")
    refresh_ehr_cache()
    _flash("success", f"{account['Account_ID']} written off ({reason}).")


# ------------------------------------------------------------------ page
def _account_table(accounts, records, key, *, show_claims=True):
    options = {}
    rows = []
    for account in accounts:
        encounter_id = str(account["Encounter_ID"])
        claims = _claims_for(encounter_id)
        label = f"{encounter_id} · {account.get('Patient_Name') or ''} · {account.get('MRN') or ''}"
        options[label] = account
        rows.append([
            f"<code>{escape(encounter_id)}</code>",
            escape(str(account.get("Patient_Name") or "")) + f"<br><small>{escape(str(account.get('MRN') or ''))}</small>",
            escape(str(account.get("Payer") or "Self-pay")) + (f"<br><small>2nd: {escape(str(account['Secondary_Payer']))}</small>"
                                                                if account.get("Secondary_Payer") else ""),
            _money(account.get("Charge")),
            _money(account.get("Payer_Expected_Payment")),
            _money(account.get("Secondary_Expected_Payment")),
            _money(account.get("Patient_Responsibility")),
            (", ".join(f"{c.get('Claim Type')}" for c in claims) or ("will generate" if encounter_id in records else "—")) if show_claims else "",
            badge(str(account.get("Claim_Status") or ""), STATUS_TONE.get(str(account.get("Claim_Status")), "gray")),
        ])
    render_html_table(["Encounter", "Patient · MRN", "Payer", "Charges", "Primary expected", "Secondary expected", "Patient",
                       "Claims", "Status"], rows)
    return options


def show_rcm_batch():
    render_page("rcm_batch")
    page_title("Billing & RCM", "Batch Claims & Denials",
               "Submit claims in batches, post remittances with approvals and denials, and work the denial queue")
    flash = st.session_state.pop(FLASH, None)
    if flash:
        getattr(st, flash[0])(flash[1])
    try:
        accounts = [a for a in rcm_service.load_accounts(include_history=False) if a.get("Source") == "NuuCare RCM"]
    except (RuntimeError, requests.exceptions.RequestException) as error:
        st.error(f"Patient accounts are unavailable: {backend_error_message(error)}")
        return
    records = _records_by_encounter()
    summary = denials.queue_summary(accounts)
    ready = [a for a in accounts if a.get("Claim_Status") in READY]
    awaiting = [a for a in accounts if a.get("Claim_Status") == "Accepted"]
    queue = [a for a in accounts if denials.is_open(a)]
    render_tiles([
        ("Ready to submit", len(ready)),
        ("Awaiting 835", len(awaiting)),
        ("Approved (paid)", summary["approved"]),
        ("Denied / partial", summary["denied"]),
        ("Denial rate", f"{summary['denial_rate']:.0%}" if summary["adjudicated"] else "—"),
        ("Open denials", f"{summary['open']} · {_money(summary['open_amount'])}"),
    ])
    can_release = can("RCM Workspace", "Approve")
    submit_tab, remit_tab, denial_tab, sheet_tab = st.tabs(
        [f"1 · Submit batch ({len(ready)})", f"2 · Remittance & approvals ({len(awaiting)})", f"3 · Denial work queue ({len(queue)})",
         "Charge sheet 2025 vs 2026"])

    with submit_tab:
        with st.container(border=True):
            card_title("Claims ready to submit", "Encounters sent to RCM; claims are generated with the claim-form defaults when missing",
                       trailing=badge(f"{len(ready)} ready", "blue" if ready else "gray"))
            if not ready:
                st.caption("Nothing to submit. Send coded encounters to RCM from Billing & RCM; corrected claims also appear here.")
            else:
                options = _account_table(ready, records, "submit")
                chosen = st.multiselect("Select claims for this batch", list(options), default=list(options), key="rcm_batch_submit_pick")
                st.button(f"Submit batch of {len(chosen)} (837)", type="primary", key="rcm_batch_submit",
                          disabled=not chosen or not can_release, on_click=_submit_batch,
                          args=([options[label] for label in chosen], records),
                          help=None if can_release else "Requires RCM Workspace · Approve.")
            if st.session_state.get("rcm_batch_837"):
                st.download_button("Download last 837 batch file (X12, test indicator T)", data=st.session_state["rcm_batch_837"],
                                   file_name=f"837_batch_{datetime.now():%Y%m%d_%H%M}.x12", mime="text/plain",
                                   icon=":material/download:", key="rcm_batch_837_dl")
                st.caption("POC batch file: one interchange, one functional group per claim format (837P / 837I), "
                           "frequency code 7 on corrected claims. Not for production submission.")

    with remit_tab:
        with st.container(border=True):
            card_title("Claims with the payer", "Post the 835 for the batch: each line is approved or denied with a CARC reason",
                       trailing=badge(f"{len(awaiting)} awaiting", "blue" if awaiting else "gray"))
            if not awaiting:
                st.caption("No accepted claims are waiting for a remittance.")
            else:
                options = _account_table(awaiting, records, "remit", show_claims=True)
                chosen = st.multiselect("Select claims to post", list(options), default=list(options), key="rcm_batch_remit_pick")
                st.button(f"Post 835 remittance for {len(chosen)}", type="primary", key="rcm_batch_remit",
                          disabled=not chosen or not can_release, on_click=_remit_batch,
                          args=([options[label] for label in chosen], records))
        results = st.session_state.get("rcm_batch_835") or []
        if results:
            with st.container(border=True):
                approved = [r for r in results if r["account"]["Claim_Status"] == "Paid"]
                card_title("Last remittance batch", f"{len(approved)} approved · {len(results) - len(approved)} with denials")
                render_tiles([
                    ("Charges", _money(sum(r["adjudication"]["totals"]["charge"] for r in results))),
                    ("Primary paid", _money(sum(r["adjudication"]["totals"]["payer"] for r in results))),
                    ("Secondary paid", _money(sum(r["adjudication"]["totals"].get("secondary", 0) for r in results))),
                    ("Patient owes", _money(sum(r["adjudication"]["totals"]["patient"] for r in results))),
                    ("Denied", _money(sum(r["adjudication"]["totals"]["denied"] for r in results))),
                    ("Approval rate", f"{len(approved) / len(results):.0%}"),
                ])
                render_html_table(
                    ["Account", "CPT", "Charge", "Allowed", "Primary", "Secondary", "Patient", "Decision", "Codes"],
                    [[f"<code>{escape(r['account']['Account_ID'])}</code>", f"<code>{escape(line['code'])}</code>",
                      _money(line["charge"]), _money(line["allowed"]), _money(line["payer"]), _money(line.get("secondary")),
                      _money(line["patient"]), badge("Denied" if line["denied"] else "Approved", "red" if line["denied"] else "green"),
                      escape(", ".join(line["carc"]))]
                     for r in results for line in r["adjudication"]["lines"]],
                    ["blocked" if line["denied"] else "" for r in results for line in r["adjudication"]["lines"]],
                )
                st.download_button("Download 835 summary (CSV)", data=remittance_csv(results),
                                   file_name=f"835_summary_{datetime.now():%Y%m%d_%H%M}.csv", mime="text/csv",
                                   icon=":material/download:", key="rcm_batch_835_dl")

    with denial_tab:
        render_banner("How the queue works",
                      "Each denied claim shows the CARC reason and the next best action. Fix and resubmit (corrected claim, "
                      "frequency 7), appeal with evidence, or write off with a reason. Every step is kept in the account history.",
                      icon="&#9432;")
        if not queue:
            st.caption("No open denials.")
        for account in queue:
            encounter_id = str(account["Encounter_ID"])
            record = records.get(encounter_id)
            codes = denials.reasons(account)
            with st.expander(f"{encounter_id} · {account.get('Patient_Name')} · {account.get('Claim_Status')} · "
                             f"{', '.join(codes)} · denied {_money(account.get('Denied_Amount'))}", expanded=len(queue) <= 3):
                st.markdown('<div class="nc-badge-row">' + "".join(badge(f"{c}: {rcm.carc_text().get(c, '')}", "red") for c in codes)
                            + badge(denials.denial_status(account), "amber") + "</div>", unsafe_allow_html=True)
                st.caption(f"Next best action: {account.get('Recommended_Action')}")
                lines = denials.denied_lines(record, account)
                if lines:
                    render_html_table(["CPT", "Service", "Charge", "Reason", "Diagnosis pointers", "Supports it"],
                                      [[f"<code>{escape(line['code'])}</code>", escape(line.get("description", "")), _money(line.get("charge")),
                                        escape(line["carc"]), escape(", ".join(line.get("dx") or [])),
                                        escape(", ".join(denials.supporting_prefixes(line["code"])) or "—")] for line in lines])
                if not record:
                    st.warning("The encounter record is not in this workspace, so only a write-off is possible here.")
                dx_on_claim = rcm_service.diagnosis_codes(record) if record else []
                key = re.sub(r"[^A-Za-z0-9]", "_", encounter_id)
                auth = st.text_input("Retro-authorization number (CO-197)", key=f"den_auth_{key}",
                                     disabled="CO-197" not in codes) if "CO-197" in codes else ""
                support = st.selectbox("Supporting diagnosis on the claim (CO-50)", [""] + dx_on_claim, key=f"den_dx_{key}",
                                       disabled="CO-50" not in codes) if "CO-50" in codes else ""
                info = st.text_input("Corrected claim information (CO-16)", key=f"den_info_{key}") if "CO-16" in codes else ""
                letter = st.text_area("Appeal letter / notes", key=f"den_letter_{key}", height=80,
                                      placeholder="Clinical rationale and the evidence attached")
                reason = st.selectbox("Write-off reason", ["", *denials.WRITE_OFF_REASONS], key=f"den_wo_{key}")
                with st.container(horizontal=True, gap="small"):
                    st.button("Send corrected claim", key=f"den_fix_{key}", type="primary",
                              disabled=not record or not can_release or not (auth or support), on_click=_correct,
                              args=(account, record, auth, support))
                    st.button("File appeal", key=f"den_appeal_{key}", type="secondary",
                              disabled=not record or not can_release or not letter.strip(), on_click=_appeal,
                              args=(account, record, auth, support, letter, info))
                    st.button("Write off", key=f"den_wo_btn_{key}", type="tertiary", disabled=not reason or not can_release,
                              on_click=_write_off, args=(account, reason))
                history = denials.history(account)
                if history:
                    render_html_table(["When", "Action", "Detail", "By"],
                                      [[escape(h.get("at", "")), escape(h.get("action", "")), escape(h.get("detail", "")),
                                        escape(h.get("by", ""))] for h in history])
        closed = [a for a in accounts if a.get("Denial_Status") in denials.CLOSED_STATES | {"Upheld"} and not denials.is_open(a)]
        if closed:
            with st.container(border=True):
                card_title("Resolved denials", "Overturned, written off or upheld")
                render_html_table(["Account", "Patient", "Outcome", "Amount", "Last step"],
                                  [[f"<code>{escape(a['Account_ID'])}</code>", escape(str(a.get("Patient_Name") or "")),
                                    badge(a.get("Denial_Status"), "green" if a.get("Denial_Status") == "Overturned" else "gray"),
                                    _money(a.get("Write_Off_Amount") or a.get("Denied_Amount")),
                                    escape((denials.history(a) or [{}])[-1].get("detail", "")[:120])] for a in closed])

    with sheet_tab:
        render_charge_sheet("rcm_batch_sheet")
