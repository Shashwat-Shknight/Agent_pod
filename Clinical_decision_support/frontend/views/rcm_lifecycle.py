"""Claim lifecycle card: scrub, submit (837 -> 277CA), post remittance (835), then the patient statement.

Shows the pre-submission check (scrubber + denial risk), the account's ledger timeline with its hash-chain
verification, and the X12 277CA / 835 documents exchanged with the payer."""

from html import escape

import requests
import streamlit as st

from app.db.settings import use_snowflake
from app.rcm import ledger as rcm_ledger
from frontend import rcm, rcm_service
from frontend.api_client import HealthcareApiClient
from frontend.ui.components import badge, card_title, render_banner, render_html_table, render_tiles
from frontend.ui.data import backend_error_message, record_chart, refresh_ehr_cache
from frontend.ui.state import can, current_user, go_to, log_action, save_record

STEPS = ("Generated", "Submitted", "Accepted", "Adjudicated", "Statement", "Closed")
FLASH_KEY = "rcm_lifecycle_flash"


def account_for(encounter_id):
    rows = HealthcareApiClient().get_sheet("Patient_Balance").get("records", [])
    row = next((row for row in rows if str(row.get("Account_ID")) == str(encounter_id)), None)
    return rcm.refresh_account(row) if row else None


def _step_index(account):
    status = account.get("Claim_Status")
    balance = rcm._number(account.get("Delta_Patient_Balance"))
    if status in {"Ready to submit", "Draft"}:
        return 0
    if status == "Rejected":
        return 1
    if status in {"Submitted", "Accepted"}:
        return 2
    if status in {"Paid", "Partially denied", "Denied", "Self-pay"}:
        if balance <= 0.004 and account.get("Statement_Date"):
            return 5
        return 4 if account.get("Statement_Date") else 3
    return 0


def _save_claims(updated, claims):
    by_id = {claim["Claim ID"]: claim for claim in updated}
    claims[:] = [by_id.get(claim.get("Claim ID"), claim) for claim in claims]
    if use_snowflake():
        from app.db import billing as billing_repo

        for claim in updated:
            billing_repo.save_claim(claim, actor=current_user()["username"])


def _submit(record, account, selected_claims, claims, override_key=""):
    user = current_user()["username"]
    override = str(st.session_state.get(override_key) or "") if override_key else ""
    try:
        scrub = rcm_service.scrub_account(record, record_chart(record), account, selected_claims, actor=user,
                                          record_event=True) if record else None
        posted, updated = rcm_service.submit_claims(account, selected_claims, actor=user, scrub=scrub, override_reason=override)
        _save_claims(updated, claims)
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        st.session_state[FLASH_KEY] = ("error", f"Claims were not submitted: {backend_error_message(error)}")
        return
    if record:
        record["rcm_account"] = {**(record.get("rcm_account") or {}), "account_id": posted["Account_ID"], "status": posted["Claim_Status"]}
        save_record(record)
    log_action("claim.submit", f"{posted['Account_ID']}: {', '.join(claim['Claim ID'] for claim in updated)} -> {posted['Claim_Status']}")
    refresh_ehr_cache()
    st.session_state[FLASH_KEY] = (
        ("error", "Clearinghouse rejected the claim (277CA): see the lifecycle below, fix it and resubmit.")
        if posted["Claim_Status"] == "Rejected"
        else ("success", "Claims accepted by the payer (277CA). Post the remittance when the 835 arrives.")
    )


def _remit(record, account, selected_claims, claims):
    try:
        posted, updated, adjudication = rcm_service.post_remittance(record, record_chart(record), account, selected_claims,
                                                                    actor=current_user()["username"],
                                                                    mode=st.session_state.get("rcm_payer_mode"))
        _save_claims(updated, claims)
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        st.session_state[FLASH_KEY] = ("error", f"Remittance was not posted: {backend_error_message(error)}")
        return
    record["rcm_account"] = {
        "account_id": posted["Account_ID"], "status": posted["Claim_Status"],
        "patient_responsibility": posted["Patient_Responsibility"], "payer_expected": posted["Payer_Expected_Payment"],
    }
    record["rcm_status"] = f"Adjudicated · {posted['Claim_Status']}"
    save_record(record)
    totals = adjudication["totals"]
    log_action("claim.remittance", f"{posted['Account_ID']}: {posted['Claim_Status']} · payer ${totals['payer']:,.2f} · patient ${totals['patient']:,.2f}")
    refresh_ehr_cache()
    message = f"835 posted: {posted['Claim_Status']} · payer paid ${totals['payer']:,.2f} · patient owes ${posted['Delta_Patient_Balance']:,.2f}"
    if adjudication.get("underpaid"):
        message += f" · ${adjudication['underpaid']:,.2f} allowed below contract (underpayment queued)"
    if posted.get("Statement_Date"):
        message += f" · statement {posted['Statement_Date']}, due {posted['Payment_Due_Date']}"
    st.session_state[FLASH_KEY] = ("success", message)


def _render_precheck(record, account, selected_claims):
    try:
        scrub = rcm_service.scrub_account(record, record_chart(record), account, selected_claims)
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        st.caption(f"Pre-submission check unavailable: {backend_error_message(error)}")
        return
    risk = scrub["risk"]
    tone = "ok" if scrub["clean"] and not scrub["warnings"] else "warn" if scrub["clean"] else "danger"
    render_banner(
        "Pre-submission check: " + ("clean" if scrub["clean"] and not scrub["warnings"] else
                                    f"{scrub['warnings']} warning(s)" if scrub["clean"] else f"{scrub['errors']} error(s) hold this claim"),
        f"Denial risk {risk['band']} ({risk['probability']:.0%}) · {risk['summary']} · claim_edits {scrub['pack_version']}",
        tone=tone, icon="&#10003;" if tone == "ok" else "&#9888;",
        trailing=badge(f"Risk {risk['probability']:.0%}", {"Low": "green", "Medium": "amber", "High": "red"}.get(risk["band"], "gray")))
    issues = [item for item in scrub["findings"] if item["severity"] in {"error", "warning"}]
    if issues:
        render_html_table(["Edit", "Severity", "Code", "Finding", "Fix", "Owner", "Prevents"],
                          [[f"<code>{escape(item['edit'])}</code>", badge(item["severity"].upper(), "red" if item["severity"] == "error" else "amber"),
                            escape(item["code"] or "claim"), escape(item["message"]), escape(item["fix"]), escape(item["owner"]),
                            escape(item["expected_carc"])] for item in issues],
                          ["blocked" if item["severity"] == "error" else "" for item in issues])


def _render_ledger(account):
    events = rcm_service.account_events(str(account.get("Account_ID") or ""))
    if not events:
        return
    check = rcm_ledger.verify(events)
    st.markdown(f'<div class="nc-label" style="margin-top:.6rem">RCM ledger · {len(events)} events · '
                + ("hash chain verified" if check["ok"] else "HASH CHAIN BROKEN: " + escape(check["broken"][0]["reason"]))
                + "</div>", unsafe_allow_html=True)
    render_html_table(
        ["#", "When", "Event", "Status", "By", "Detail"],
        [[str(event.get("seq")), escape(str(event.get("at", "")).replace("T", " ")), escape(event.get("label") or event.get("type", "")),
          escape(f"{event.get('from_status') or '(new)'} → {event.get('to_status')}" if event.get("from_status") != event.get("to_status")
                 else str(event.get("to_status") or "")),
          escape(str(event.get("actor") or "")), escape(str(event.get("detail") or "")[:140])] for event in events],
    )


def _render_documents(selected_claims, encounter_id):
    docs = []
    for claim in selected_claims:
        if claim.get("Acknowledgment (X12 277CA)"):
            docs.append(("277CA", claim["Claim ID"], claim["Acknowledgment (X12 277CA)"]))
        remittance = claim.get("Remittance") or {}
        if remittance.get("ERA (X12 835)"):
            docs.append(("835", claim["Claim ID"], remittance["ERA (X12 835)"]))
        if remittance.get("Secondary ERA (X12 835)"):
            docs.append(("835 secondary", claim["Claim ID"], remittance["Secondary ERA (X12 835)"]))
    if not docs:
        return
    seen = set()
    with st.container(horizontal=True, gap="small"):
        for kind, claim_id, text in docs:
            if (kind, text) in seen:
                continue
            seen.add((kind, text))
            st.download_button(f"{kind} · {claim_id}", data=text, file_name=f"{kind.replace(' ', '_')}_{claim_id}.x12", mime="text/plain",
                               icon=":material/download:", key=f"rcm_doc_{encounter_id}_{kind}_{claim_id}")


def render_claim_lifecycle(record, encounter_id, selected_claims, claims):
    with st.container(border=True):
        flash = st.session_state.pop(FLASH_KEY, None)
        try:
            account = account_for(encounter_id)
        except (RuntimeError, requests.exceptions.RequestException) as error:
            card_title("Revenue cycle")
            st.error(f"Patient accounts are unavailable: {backend_error_message(error)}")
            return
        status = (account or {}).get("Claim_Status") or "No account"
        card_title(
            "Revenue cycle",
            "Submit (837) → payer acknowledgement (277CA) → remittance (835) → patient statement → payment",
            trailing=badge(status, {"Paid": "green", "Accepted": "blue", "Rejected": "red", "Denied": "red",
                                    "Partially denied": "amber"}.get(status, "gray")),
        )
        if flash:
            getattr(st, flash[0])(flash[1])
        if account is None:
            st.info("No patient account for this encounter yet. Send it to RCM from Billing & RCM to open one.")
            return
        current = _step_index(account)
        st.markdown(
            '<div class="nc-badge-row">' + "".join(
                badge(("✓ " if index < current else "● " if index == current else "") + step,
                      "green" if index < current else "blue" if index == current else "gray")
                for index, step in enumerate(STEPS)) + "</div>",
            unsafe_allow_html=True,
        )
        render_tiles([
            ("Charges", f"${rcm._number(account.get('Charge')):,.2f}"),
            ("Allowed", f"${rcm._number(account.get('Allowed_Amount')):,.2f}"),
            ("Payer paid" if account.get("Insurance_Adjudication_Date") else "Payer expected",
             f"${rcm._number(account.get('Payer_Paid') or account.get('Payer_Expected_Payment')):,.2f}"),
            ("Secondary paid" if account.get("Insurance_Adjudication_Date") else "Secondary expected",
             f"${rcm._number(account.get('Secondary_Paid') or account.get('Secondary_Expected_Payment')):,.2f}"
             + (f" · {account['Secondary_Payer']}" if account.get("Secondary_Payer") else "")),
            ("Patient responsibility", f"${rcm._number(account.get('Patient_Responsibility')):,.2f}"),
            ("Patient balance", f"${rcm._number(account.get('Delta_Patient_Balance')):,.2f}"),
            ("Aging", account.get("Aging_Bucket") or "—"),
        ])
        st.caption(f"Next step: {account.get('Recommended_Action')}")
        if account.get("Denial_Reasons"):
            codes = str(account["Denial_Reasons"]).split(";")
            render_banner("Denied lines: " + ", ".join(codes), " · ".join(f"{code}: {rcm.carc_text().get(code, '')}" for code in codes),
                          tone="danger", icon="&#9888;")
        if account.get("Claim_Status") in {"Ready to submit", "Rejected"} and record:
            _render_precheck(record, account, selected_claims)
        _render_ledger(account)
        _render_documents(selected_claims, encounter_id)
        for claim in selected_claims:
            remittance = claim.get("Remittance") or {}
            if remittance.get("Lines"):
                st.markdown(f'<div class="nc-label" style="margin-top:.6rem">835 · {escape(claim["Claim ID"])} · '
                            f'{escape(remittance.get("Payer Claim Control Number", ""))}</div>', unsafe_allow_html=True)
                render_html_table(
                    ["CPT", "Charge", "Allowed", "Primary paid", "Secondary paid", "Patient", "Adjustment codes"],
                    [[f"<code>{escape(line['code'])}</code>", f"${line['charge']:,.2f}", f"${line['allowed']:,.2f}",
                      f"${line['payer']:,.2f}", f"${line.get('secondary', 0.0):,.2f}", f"${line['patient']:,.2f}",
                      escape(", ".join(line["carc"]))]
                     for line in remittance["Lines"]],
                )
        if account.get("Claim_Status") == "Self-pay":
            st.info("Self-pay encounter: there is no insurance to bill, so no payer claim is submitted. "
                    "The patient statement was issued with the uninsured discount; record payments on Patient A/R.")
            st.button("Open Patient A/R", key=f"rcm_open_ar_{encounter_id}", type="primary", on_click=go_to, args=("rcm_ar",))
            return
        can_release = can("RCM Workspace", "Approve")
        override_key = f"rcm_override_{encounter_id}"
        if account["Claim_Status"] in {"Ready to submit", "Rejected"}:
            st.text_input("Override reason (releases a claim the scrubber holds; recorded in the ledger)", key=override_key,
                          disabled=not can_release, placeholder="Only when the payer has confirmed coverage or an ABN is signed")
        with st.container(horizontal=True, gap="small"):
            st.button(
                "Submit claims to payer (837)", key=f"rcm_submit_{encounter_id}", type="primary",
                disabled=not can_release or account["Claim_Status"] not in {"Ready to submit", "Rejected"},
                on_click=_submit, args=(record, account, selected_claims, claims, override_key),
                help=None if can_release else "Requires RCM Workspace · Approve.",
            )
            st.button(
                "Post payer remittance (835)", key=f"rcm_remit_{encounter_id}", type="secondary",
                disabled=not can_release or account["Claim_Status"] != "Accepted" or not record,
                on_click=_remit, args=(record, account, selected_claims, claims),
                help="Simulated payer adjudication using the contract and the member's benefits.",
            )
            st.button("Open Patient A/R", key=f"rcm_open_ar_{encounter_id}", type="tertiary", on_click=go_to, args=("rcm_ar",))
        st.caption("Account, benefits and adjudicated claim lines are saved in Snowflake "
                   "(EHR sheets Patient_Balance, Payer_Plan_Benefits, Billing_Claims and BILLING.CLAIMS).")
