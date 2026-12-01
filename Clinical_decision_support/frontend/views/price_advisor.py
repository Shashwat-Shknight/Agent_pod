"""Package & Price Advisor: quote a visit before it happens.

Pick a patient and the planned services (or start from a package). The advisor runs the patient's 271 eligibility,
the CMS bundling rules and the package comparison, and shows the lowest compliant price for that coverage, the payer
evidence behind it, and a good faith estimate for self-pay patients (45 CFR 149.610).
"""

from __future__ import annotations

from datetime import date
from html import escape

import requests
import streamlit as st

from app.rcm import bundling
from app.rcm import engine as rcm
from app.rcm import pricing as rcm_pricing
from frontend import rcm_service
from frontend.chargemaster import charge_sheet_catalog
from frontend.ui.components import badge, card_title, page_title, render_banner, render_html_table, render_tiles
from frontend.ui.data import backend_error_message, fetch_ehr_patients, fetch_patient_chart
from frontend.ui.shell import render_page
from frontend.views.pricing_card import render_pricing_card

BUILD_OWN = "(choose services myself)"


@st.cache_data(ttl=120, show_spinner=False)
def _remittance_lines():
    return rcm_service.remittance_lines()


@st.cache_data(ttl=300, show_spinner=False)
def _catalog(setting: str):
    return charge_sheet_catalog(setting)


def _prefill(package_name: str, packages: dict, by_code: dict) -> None:
    """Start from a package: its typical services (else the first choice of each required group) and diagnosis."""
    spec = next((spec for spec in packages.values() if spec["name"] == package_name), None)
    if not spec:
        return
    codes = [code for code in spec.get("typical_services") or [] if code in by_code] or [
        code for group in spec.get("required") or [] for code in group.get("any", [])[:1] if code in by_code]
    st.session_state["advisor_services"] = codes
    st.session_state["advisor_dx"] = ", ".join(spec.get("typical_dx") or [])


def _age(chart, served: date):
    born = rcm.parse_date(str(((chart or {}).get("patient") or {}).get("DOB") or "").split("T")[0])
    return None if not born else served.year - born.year - ((served.month, served.day) < (born.month, born.day))


def _package_history(patient_id: str):
    sold = []
    for other in st.session_state.get("records") or []:
        if str(other.get("ehr_patient_id") or "") == patient_id:
            chosen = ((other.get("bill_estimate") or {}).get("pricing") or {}).get("packages") or []
            sold += [{"package": package_id, "date": rcm_service.service_date(other)} for package_id in chosen]
    return sold


def show_price_advisor():
    render_page("price_advisor")
    page_title("RCM TOOLS", "Package & Price Advisor",
               "Item by item vs package · lowest compliant price for the patient's coverage · good faith estimate")
    patients = fetch_ehr_patients()
    if not patients:
        st.error("The EHR patient list is unavailable: start the backend (FastAPI on port 8000).")
        return
    packages = rcm_pricing.packages()
    left, right = st.columns([3.2, 6.8], gap="medium")
    with left, st.container(border=True):
        card_title("Quote", "Who, when and what is planned")
        labels = {str(p["Patient_ID"]): f"{p.get('Legal_Name') or p.get('display_name')} · {p.get('MRN') or ''}" for p in patients}
        patient_id = st.selectbox("Patient", list(labels), format_func=labels.get, key="advisor_patient")
        served = st.date_input("Planned date of service", value=date.today(), key="advisor_date", format="DD/MM/YYYY")
        setting = st.radio("Setting", ["OPD", "IPD"], horizontal=True, key="advisor_setting",
                           format_func={"OPD": "Outpatient", "IPD": "Inpatient"}.get)
        catalog = _catalog(setting)
        by_code = {item["code"]: item for item in catalog}
        if not catalog:
            st.warning("The 2026 charge sheet is not available, so services cannot be priced.")
            return
        st.selectbox("Start from a package", [BUILD_OWN] + [spec["name"] for spec in packages.values()], key="advisor_package",
                     on_change=lambda: _prefill(st.session_state.get("advisor_package"), packages, by_code))
        st.session_state["advisor_services"] = [code for code in st.session_state.get("advisor_services") or [] if code in by_code]
        services = st.multiselect("Planned services (2026 charge sheet)", list(by_code), key="advisor_services",
                                  format_func=lambda code: f"{code} · {by_code[code]['description'][:44]} · ${by_code[code]['price_2026']:,.0f}",
                                  placeholder="Add CPT/HCPCS services")
        dx_text = st.text_input("Reason for the visit (ICD-10, comma-separated)", key="advisor_dx",
                                help="Used for the plan's medical-necessity rules; starting from a package fills a typical diagnosis.")
        fap = st.checkbox("Patient qualifies for financial assistance (AGB cap)", key="advisor_fap")
    with right:
        if not services:
            render_banner("Add the planned services", "Pick services from the 2026 charge sheet, or start from a package on the left.",
                          tone="info", icon="&#128712;")
            _render_catalog(packages, by_code)
            return
        chart = fetch_patient_chart(patient_id)
        record = {"id": f"QUOTE-{patient_id}", "ehr_patient_id": patient_id, "ehr_encounter_id": f"QUOTE-{patient_id}",
                  "date": served.strftime("%d/%m/%Y"), "name": labels[patient_id].split(" · ")[0]}
        dx_codes = [code.strip().upper() for code in dx_text.replace(";", ",").split(",") if code.strip()]
        try:
            benefits = rcm_service.encounter_benefits(record, chart, rcm_service.benefit_rows())
            secondary = rcm_service.encounter_secondary_benefits(record, chart)
        except (RuntimeError, requests.exceptions.RequestException, ValueError) as error:
            st.error(f"Eligibility check failed: {backend_error_message(error)}")
            return
        lines = [{"code": code, "description": by_code[code]["description"], "charge": float(by_code[code]["price_2026"]), "units": 1,
                  "dx": dx_codes[:4], "auth_required": False} for code in services]
        history = bundling.history_from(chart, st.session_state.get("records") or [], record)
        plan = bundling.evaluate(lines, service_date=served, encounter_type=setting, payer_class=benefits["payer_class"],
                                 payer_name=benefits["payer"], dx_codes=dx_codes, history=history)
        result = rcm_pricing.compare(plan["lines"], benefits=benefits, service_date=served, setting=setting, age=_age(chart, served),
                                     secondary=secondary, primary_dx=dx_codes[0] if dx_codes else "", fap_eligible=fap,
                                     package_history=_package_history(patient_id), history=history, remittances=_remittance_lines())
        klass = benefits["payer_class"]
        coverage = (f"{benefits['payer']} · {benefits['plan_type'] or klass} · eligibility {benefits['eligibility_status']}"
                    if klass != "Self-pay" else "No insurance on file: self-pay (discounted cash price and packages apply)")
        render_banner(f"{record['name']} · {coverage}", benefits.get("eligibility_detail") or "", tone="ok" if klass == "Self-pay"
                      or benefits["eligibility_status"] == "Active" else "warn", icon="&#128179;",
                      trailing=badge(klass, "blue" if klass != "Self-pay" else "amber"))
        auth = [code for code in services if str(by_code[code].get("prior_auth") or "").lower().startswith("y")]
        if auth and klass != "Self-pay":
            st.caption(f"Prior authorization usually required for {', '.join(auth)}: request it before the visit (Prior Authorization). "
                       "This quote assumes it is approved.")
        if plan["findings"]:
            with st.expander(f"Bundling rules applied ({plan['bundled_lines']} bundled)"):
                render_html_table(["Code", "Rule", "Effect", "Why"],
                                  [[f"<code>{escape(str(f['code']))}</code>", escape(f["rule"]), escape(f["effect"]), escape(f["detail"])]
                                   for f in plan["findings"]])
        render_pricing_card(result, key=f"advisor_{patient_id}", patient=record["name"])


def _render_catalog(packages: dict, by_code: dict) -> None:
    with st.container(border=True):
        card_title("Hospital packages", f"billing_packages {rcm_pricing.pack()['version']} · one published price per bundle of services")
        rows = rcm_pricing.catalog(lambda code: by_code.get(code))
        render_tiles([("Packages", len(rows)), ("Shoppable services", sum(1 for row in rows if row["shoppable"])),
                      ("Payer package rates", sum(len(row["payer_rates"]) for row in rows))])
        render_html_table(
            ["Package", "Required services", "Also included", "Package price", "Item-by-item cash", "Payer package rates"],
            [[f"<b>{escape(row['name'])}</b><br><small>{escape(row['category'])}"
              + (f" · ages {row['age'][0]}-{row['age'][1]}" if row.get("age") else "") + f" · once per {row['frequency_days']} days</small>",
              "<br>".join(f"{escape(group['label'])}: " + " / ".join(f"<code>{escape(code)}</code>" for code in group["any"])
                          for group in row["required"]),
              " ".join(f"<code>{escape(code)}</code>" for code in row["included"]), f"${row['price']:,.2f}",
              f"${row['reference_cash']:,.2f}" if row.get("reference_cash") else "—",
              "<br>".join(escape(f"{rate['label']}: ${rate['rate']:,.0f}") for rate in row["payer_rates"]) or "—"] for row in rows])
        st.caption("Item-by-item cash = the required services at the 2026 discounted cash price. Payer package rates apply only to that "
                   "payer's members; Medicare, Medicare Advantage, Medicaid and TRICARE never use hospital packages.")
