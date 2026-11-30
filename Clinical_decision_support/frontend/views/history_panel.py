"""Patient history cards shared by Ambient Scribe, CDS, Coding and Billing (facts from the EHR chart only)."""

from __future__ import annotations

from html import escape

import streamlit as st

from frontend import patient_history
from frontend.ui.components import badge, card_title, render_checklist

ARROW = {"rising": "▲", "falling": "▼", "stable": "▬"}


def history_for(chart, record=None) -> dict:
    exclude = str((record or {}).get("ehr_encounter_id") or (record or {}).get("id") or "")
    return patient_history.build_history(chart, exclude_encounter=exclude)


def _trend(direction: str) -> str:
    return f" {ARROW[direction]} {direction}" if direction in ARROW else ""


def render_history_card(history: dict, *, title="Patient history", subtitle="Longitudinal facts from the EHR", compact=False):
    with st.container(border=True):
        card_title(title, subtitle, trailing=badge(f"as of {history.get('as_of', '')}", "gray"))
        if not history or history.get("empty"):
            st.markdown('<div class="code-empty">No prior history on file for this patient.</div>', unsafe_allow_html=True)
            return
        badges = [badge(f"{len(history['problems'])} active problem(s)", "blue"),
                  badge(f"{len(history['medications'])} medication(s)", "blue"),
                  badge("Allergy: " + (", ".join(a["substance"] for a in history["allergies"]) or "NKDA"),
                        "red" if history["allergies"] else "gray")]
        if history["hcc_conditions"]:
            badges.append(badge(f"{len(history['hcc_conditions'])} HCC condition(s)", "amber"))
        st.markdown('<div class="nc-badge-row">' + "".join(badges) + "</div>", unsafe_allow_html=True)
        rows = []
        if history["problems"]:
            rows.append(("Problems", "; ".join(f"{p['name']} ({p['code']})" for p in history["problems"][:6])))
        if history["medications"]:
            rows.append(("Medications", "; ".join(f"{m['name']} {m['dose']}".strip() for m in history["medications"][:6])))
        if history["blood_pressure"]:
            last = history["blood_pressure"][-1]
            if last["systolic"] is not None and last["diastolic"] is not None:
                rows.append(("Blood pressure", f"{last['systolic']:g}/{last['diastolic']:g} on {last['date']}{_trend(history['bp_direction'])}"))
        for lab in history["labs"][: 3 if compact else 6]:
            latest = lab["values"][-1]
            rows.append((lab["test"], f"{latest['value']} {latest['unit']} on {latest['date']}{_trend(lab['direction'])}".replace("  ", " ")))
        if not compact and history["encounters"]:
            rows.append(("Recent visits", "; ".join(f"{e['date']} {e['type']}" + (f" · {e['diagnosis']}" if e["diagnosis"] else "")
                                                    for e in history["encounters"][:3])))
        if not compact and history["orders"]:
            rows.append(("Recent orders", "; ".join(f"{o['date']} {o['test']} ({o['status'] or 'ordered'})" for o in history["orders"][:3])))
        st.markdown(
            '<div class="nc-checklist">' + "".join(
                f'<div class="nc-check"><div>{escape(label)}<small>{escape(value)}</small></div></div>' for label, value in rows
            ) + "</div>",
            unsafe_allow_html=True,
        )


def render_recapture_card(history: dict, coded_icd: list[str]):
    """Chronic HCC conditions on the problem list not yet coded on this claim (annual recapture prompt)."""
    candidates = patient_history.recapture_candidates(history, coded_icd)
    with st.container(border=True):
        card_title("HCC recapture · from patient history", "Chronic conditions must be documented and coded every calendar year")
        items = [(f"{c['name']} ({c['code']})", c["label"], "amber",
                  "On the problem list but not coded on this encounter. Code only if this note documents it (MEAT); otherwise query the clinician.")
                 for c in candidates]
        render_checklist(items, "Every chronic HCC condition on the problem list is coded on this encounter.")


def render_account_history(history: dict):
    with st.container(border=True):
        card_title("Account history", "Prior claims and balances for this patient")
        st.markdown(
            '<div class="nc-badge-row">'
            + badge(f"{history.get('claims_count', 0)} prior claim(s)", "blue")
            + badge(f"Open patient balance ${history.get('open_balance', 0):,.2f}", "amber" if history.get("open_balance") else "green")
            + "</div>",
            unsafe_allow_html=True,
        )
        if history.get("encounters"):
            st.caption("Recent visits: " + "; ".join(f"{e['date']} {e['type']}" for e in history["encounters"][:3]))
