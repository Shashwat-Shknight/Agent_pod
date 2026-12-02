"""Medication & RTBC, Prior Authorization and Knowledge Base pages."""

from html import escape

import requests
import streamlit as st

from frontend import prior_auth as pa
from frontend.api_client import HealthcareApiClient
from frontend.clinical_text import guideline_passages
from frontend.ehr_chart import chart_rows, format_date, is_active_row, medication_safety_checks, primary_coverage
from frontend.ui.components import badge, card_title, page_title, render_banner, render_checklist, render_html_table, render_tiles
from frontend.ui.data import (
    BACKEND_ERRORS,
    backend_error_message,
    fetch_ehr_patients,
    fetch_patient_chart,
    patient_option_label,
    record_patient_id,
    refresh_ehr_cache,
)
from frontend.ui.shell import render_page
from frontend.ui.state import can, log_action


def _select_ehr_patient(key):
    """Pick an EHR patient, defaulting to the current consultation's patient."""
    patients = fetch_ehr_patients()
    if patients is None:
        render_banner("EHR backend unavailable", "Start the FastAPI backend with: python -m app", tone="warn", icon="&#9888;")
        return None, {}
    options = {patient_option_label(p): str(p.get("patient_id")) for p in patients}
    labels = list(options)
    current_id = record_patient_id(st.session_state.current_record)
    default = next((index for index, value in enumerate(options.values()) if value == current_id), 0)
    if not labels:
        st.info("No EHR patients are available.")
        return None, {}
    label = st.selectbox("Patient", labels, index=default, key=key)
    patient_id = options[label]
    return patient_id, fetch_patient_chart(patient_id)


def show_medications():
    render_page("medications")
    page_title(
        "MEDICATION & RTBC",
        "Medication Review & Real-Time Benefit Check",
        "Active medications, allergy cross-checks and coverage context",
    )
    patient_id, chart = _select_ehr_patient("meds_patient")
    if not patient_id or not chart:
        return
    record = st.session_state.current_record if record_patient_id(st.session_state.current_record) == patient_id else None
    plan_text = f"{(record or {}).get('recommendations', '')}\n{(record or {}).get('summary', '')}"
    left, right = st.columns([6.4, 3.6], gap="medium")
    with left:
        with st.container(border=True):
            medications = chart_rows(chart, "Medications")
            card_title("Medication List", f"{sum(is_active_row(row) for row in medications)} active · from EHR MedicationRequest")
            if medications:
                render_html_table(
                    ["Medication", "Dose", "Route", "Frequency", "Indication", "Prescriber", "Status"],
                    [
                        [
                            escape(str(row.get("Medication", ""))),
                            escape(str(row.get("Dose", ""))),
                            escape(str(row.get("Route", ""))),
                            escape(str(row.get("Frequency", ""))),
                            escape(str(row.get("Indication_ICD_10", ""))),
                            escape(str(row.get("Prescriber", ""))),
                            badge(row.get("Status") or "—", "green" if is_active_row(row) else "gray"),
                        ]
                        for row in medications
                    ],
                )
            else:
                st.caption("No medications recorded.")
        with st.container(border=True):
            allergies = chart_rows(chart, "Allergies")
            card_title("Allergies & Intolerances", f"{len(allergies)} recorded")
            if allergies:
                render_html_table(
                    ["Substance", "Category", "Reaction", "Severity", "Status"],
                    [
                        [
                            escape(str(row.get("Substance", ""))),
                            escape(str(row.get("Category", ""))),
                            escape(str(row.get("Reaction", ""))),
                            escape(str(row.get("Severity", ""))),
                            badge(row.get("Clinical_Status") or "—", "red" if is_active_row(row) else "gray"),
                        ]
                        for row in allergies
                    ],
                )
            else:
                st.caption("No known drug allergies.")
    with right:
        with st.container(border=True):
            card_title("Medication Safety", "Deterministic checks")
            render_checklist(medication_safety_checks(chart, plan_text), "No checks available.")
        with st.container(border=True):
            coverage = primary_coverage(chart)
            card_title("Pharmacy Benefit", coverage.get("Payer_Name") or "No coverage on file")
            if coverage:
                render_tiles(
                    [
                        ("Plan", coverage.get("Plan_Type") or "—"),
                        ("Member ID", coverage.get("Member_ID") or "—"),
                        ("Copay", f"${coverage.get('Copay_USD')}" if coverage.get("Copay_USD") is not None else "—"),
                        (
                            "Deductible",
                            f"${coverage.get('Annual_Deductible_USD'):,}"
                            if isinstance(coverage.get("Annual_Deductible_USD"), (int, float))
                            else "—",
                        ),
                    ]
                )
            render_banner(
                "Real-time benefit check feed not connected",
                "Formulary tier, prior-auth flags and alternatives require a payer RTBC integration; plan copay is shown from the EHR coverage record.",
                icon="&#9432;",
            )


def prior_auth_rule(code):
    return pa.prior_auth_rule(code)


def _pa_flash(kind, message):
    st.session_state["pa_flash"] = (kind, message)


def _pa_save(patient_id, row):
    try:
        HealthcareApiClient().upsert_patient_records(patient_id, "Prior_Authorizations", [row], "PA_ID")
    except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
        _pa_flash("error", f"Authorization {row.get('PA_ID')} was not saved: {backend_error_message(error)}")
        return False
    refresh_ehr_cache()
    return True


def _pa_resubmit(patient_id, row, dx_key, note_key):
    updated = dict(row)
    extra_dx = [code.strip().upper() for code in str(st.session_state.get(dx_key) or "").replace(",", ";").split(";") if code.strip()]
    if extra_dx:
        merged = [code for code in dict.fromkeys([*str(row.get("Diagnosis_Codes") or "").split(";"), *extra_dx]) if code]
        updated["Diagnosis_Codes"] = ";".join(merged)
    note = str(st.session_state.get(note_key) or "").strip()
    if note:
        updated["Clinical_Justification"] = f"{row.get('Clinical_Justification') or ''} | Additional information: {note}".strip(" |")
    decided = pa.submit(updated)
    if _pa_save(patient_id, decided):
        log_action("prior_auth.resubmit", f"{decided['PA_ID']}: {decided['Status']}")
        _pa_flash("success", f"{decided['PA_ID']} resubmitted: {decided['Status']}"
                  + (f" · auth {decided['Auth_Number']}" if decided.get("Auth_Number") else ""))


def _pa_decide(patient_id, row, status_key, auth_key, reason_key):
    try:
        decided = pa.record_decision(row, st.session_state.get(status_key), auth_number=st.session_state.get(auth_key) or "",
                                     reason=st.session_state.get(reason_key) or "")
    except ValueError as error:
        _pa_flash("error", str(error))
        return
    if _pa_save(patient_id, decided):
        log_action("prior_auth.decision", f"{decided['PA_ID']}: {decided['Status']}")
        _pa_flash("success", f"{decided['PA_ID']}: {decided['Status']} recorded")


def _render_authorization_requests(patient_id, chart):
    requests_ = chart_rows(chart, "Prior_Authorizations")
    with st.container(border=True):
        card_title("Authorization requests", "Created automatically when an order needs payer approval · ePA (X12 278)")
        flash = st.session_state.pop("pa_flash", None)
        if flash:
            getattr(st, flash[0])(flash[1])
        if not requests_:
            st.caption("No authorization requests for this patient. They appear when a gated study is ordered.")
            return
        tones = {pa.APPROVED: "green", pa.PENDED: "amber", pa.SUBMITTED: "blue", pa.DENIED: "red", pa.REQUIRED: "amber"}
        render_html_table(
            ["Request", "Encounter", "Service", "Diagnoses", "Status", "Auth number", "Valid through", "Determination"],
            [[
                f"<code>{escape(str(row.get('PA_ID') or ''))}</code>",
                escape(str(row.get("Encounter_ID") or "")),
                escape(str(row.get("Service") or "")) + f"<br><small>CPT {escape(str(row.get('CPT_HCPCS') or ''))}</small>",
                escape(str(row.get("Diagnosis_Codes") or "—")),
                badge(row.get("Status") or "", tones.get(row.get("Status"), "gray")),
                escape(str(row.get("Auth_Number") or "—")),
                escape(str(row.get("Valid_Through") or "—")),
                escape(str(row.get("Determination_Reason") or "")),
            ] for row in requests_],
        )
        open_requests = [row for row in requests_ if row.get("Status") in {pa.PENDED, pa.REQUIRED, pa.DENIED}]
        if not open_requests or not can("RCM Workspace", "Edit"):
            return
        with st.expander(f"Work {len(open_requests)} open request(s)"):
            for row in open_requests:
                key = f"pa_{row.get('PA_ID')}"
                st.markdown(f"**{escape(str(row.get('PA_ID')))} · {escape(str(row.get('Service')))}** — {escape(str(row.get('Status')))}")
                left, right = st.columns(2, gap="medium")
                with left:
                    st.text_input("Add supporting diagnosis codes", key=f"{key}_dx", placeholder="e.g. G43.909")
                    st.text_area("Additional clinical information", key=f"{key}_note", height=80)
                    st.button("Resubmit to payer", key=f"{key}_resubmit", type="primary",
                              on_click=_pa_resubmit, args=(patient_id, row, f"{key}_dx", f"{key}_note"))
                with right:
                    st.selectbox("Payer decision received", [pa.APPROVED, pa.DENIED, pa.PENDED], key=f"{key}_status")
                    st.text_input("Authorization number", key=f"{key}_auth")
                    st.text_input("Reason / reference", key=f"{key}_reason")
                    st.button("Record decision", key=f"{key}_decide",
                              on_click=_pa_decide, args=(patient_id, row, f"{key}_status", f"{key}_auth", f"{key}_reason"))


def show_prior_auth():
    render_page("prior_auth")
    page_title(
        "PRIOR AUTHORIZATION",
        "Prior Authorization Queue",
        "Orders screened against a demo prior-auth rule set (advanced imaging, nuclear medicine, sleep studies)",
    )
    patient_id, chart = _select_ehr_patient("pa_patient")
    if not patient_id or not chart:
        return
    coverage = primary_coverage(chart)
    orders = [
        {
            "source": "EHR order",
            "date": row.get("Order_Date"),
            "code": row.get("CPT_HCPCS"),
            "description": row.get("Order_Description"),
            "status": row.get("Status"),
        }
        for row in chart_rows(chart, "Orders_Procedures")
    ]
    record = st.session_state.current_record if record_patient_id(st.session_state.current_record) == patient_id else None
    for item in ((record or {}).get("code_results") or {}).get("cpt", []):
        orders.append(
            {
                "source": "Current encounter",
                "date": (record or {}).get("date"),
                "code": item.get("CPT/HCPCS Code"),
                "description": item.get("Matched Procedure/Service"),
                "status": "Coded",
            }
        )
    rows, flagged = [], 0
    for order in orders:
        rule = pa.requirement(order["code"], coverage).get("category") if prior_auth_rule(order["code"]) else None
        flagged += bool(rule)
        rows.append(
            [
                escape(order["source"]),
                escape(format_date(order["date"])),
                f"<code>{escape(str(order['code'] or ''))}</code>",
                escape(str(order["description"] or "")),
                escape(str(order["status"] or "")),
                badge(f"PA likely · {rule}", "amber") if rule else badge("No PA expected", "green"),
            ]
        )
    render_tiles(
        [
            ("Payer", coverage.get("Payer_Name") or "—"),
            ("Plan", coverage.get("Plan_Type") or "—"),
            ("Orders screened", len(orders)),
            ("PA likely", flagged),
        ]
    )
    _render_authorization_requests(patient_id, chart)
    with st.container(border=True):
        card_title(
            "Orders & Services", "Rule set is a demo screen, not a payer policy — confirm with the payer before scheduling"
        )
        if rows:
            render_html_table(["Source", "Date", "CPT", "Description", "Status", "Prior auth"], rows)
        else:
            st.caption("No orders on file for this patient.")


def _kb_manifest():
    import json

    from app.core.config import KNOWLEDGE_BASE_DIR

    try:
        return json.loads((KNOWLEDGE_BASE_DIR / "kb_manifest.json").read_text(encoding="utf-8")), KNOWLEDGE_BASE_DIR
    except (OSError, ValueError):
        return {}, KNOWLEDGE_BASE_DIR


def _render_kb_sources():
    """Every source the CDS can cite: who publishes it, how much is indexed, the license and the link."""
    manifest, folder = _kb_manifest()
    sources = manifest.get("sources") or {}
    if not isinstance(sources, dict) or not sources:
        return
    with st.container(border=True):
        total = sum(int(info.get("passages") or 0) for info in sources.values())
        card_title("Sources in the knowledge base", f"Version {manifest.get('version', '?')} · {len(sources)} sources · "
                   f"{total:,} open-source passages plus Harrison's",
                   trailing=badge("Cited or silent", "green"))
        rows = []
        for name, info in sources.items():
            link = info.get("website") or ""
            license_text = str(info.get("license") or "")
            tone = "amber" if "non-commercial" in license_text.lower() or "copyright" in license_text.lower() else "green"
            rows.append([
                f"<b>{escape(str(info.get('label') or name))}</b><br><small>{escape(str(info.get('publisher') or ''))}</small>",
                str(info.get("documents") or "—"), f"{int(info.get('passages') or 0):,}" if info.get("passages") else "—",
                badge(license_text[:60] or "—", tone),
                f'<a href="{escape(link)}" target="_blank">{escape(link[:60])}</a>' if link.startswith("http") else escape(str(info.get("file") or "")),
            ])
        render_html_table(["Source", "Documents", "Passages", "License", "Link"], rows)
        catalog = folder / "KB_Source_Catalog.xlsx"
        if catalog.exists():
            st.download_button("Download the catalog of every document with its link (.xlsx)", data=catalog.read_bytes(),
                               file_name="KB_Source_Catalog.xlsx", icon=":material/download:", key="kb_catalog_dl",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        documents = sorted((folder / "open_sources" / "documents").glob("*.docx"))
        if documents:
            with st.expander(f"Read the sources as Word documents ({len(documents)} files)"):
                columns = st.columns(2)
                for index, path in enumerate(documents):
                    columns[index % 2].download_button(
                        path.stem.replace("_", " "), data=path.read_bytes(), file_name=path.name, icon=":material/description:",
                        key=f"kb_doc_{path.stem}", use_container_width=True,
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        st.caption("Amber licenses need care outside an internal demo: Harrison's is a copyrighted textbook and StatPearls is "
                   "CC BY-NC-ND (non-commercial). Everything else is U.S. Government public domain or CC BY / CC0.")


def show_knowledge_base():
    render_page("knowledge_base")
    page_title(
        "KNOWLEDGE BASE", "Clinical Guideline Search",
        "Harrison's plus open sources: StatPearls, PMC guidelines, CDC, USPSTF, CMS coverage, MedlinePlus, FDA labels, MED-RT",
    )
    _render_kb_sources()
    with st.container(border=True):
        query_col, k_col, go_col = st.columns([6.5, 1.5, 2], vertical_alignment="bottom")
        query = query_col.text_input("Query", placeholder="e.g. community-acquired pneumonia severity assessment", key="kb_query")
        top_k = k_col.number_input("Results", min_value=1, max_value=20, value=5, key="kb_top_k")
        if go_col.button("Search", type="primary", width="stretch", disabled=not query.strip(), key="kb_search"):
            try:
                with st.spinner("Searching the knowledge base..."):
                    st.session_state.kb_results = HealthcareApiClient().retrieve_knowledge(query.strip(), int(top_k))
            except BACKEND_ERRORS as error:
                st.error(f"Knowledge-base search failed: {error}")
    result = st.session_state.kb_results
    if result:
        passages = guideline_passages(result.get("context"))
        st.markdown(
            f'<div class="nc-meta">{len(passages)} passage(s) for “{escape(result.get("query", ""))}”</div>',
            unsafe_allow_html=True,
        )
        if not passages:
            st.info(result.get("context") or "No results.")
        for passage in passages:
            with st.container(border=True):
                st.markdown(
                    f'<div class="nc-rec-source" style="margin:0 0 .3rem">§ {escape(passage["source"])}</div><div class="nc-rec-body" style="color:var(--text)">{escape(passage["text"])}</div>',
                    unsafe_allow_html=True,
                )
