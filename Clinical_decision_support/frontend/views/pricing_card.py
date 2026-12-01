"""Smart bundled billing card: item-by-item vs package prices, the lowest compliant option, and the payer evidence.

Shared by Billing & RCM (one encounter, the choice is saved and billed) and the Package & Price Advisor (a quote
before the visit, with a good faith estimate).
"""

from __future__ import annotations

import zlib
from html import escape
from typing import Any, Callable

import streamlit as st

from app.rcm import pricing as rcm_pricing
from frontend.ui.components import badge, card_title, render_banner, render_html_table, render_tiles

KIND_LABEL = {"itemized": "Item by item", "package": "Hospital package", "payer_package": "Payer package rate", "election": "Patient election"}


def _money(value: Any) -> str:
    return f"${float(value or 0):,.2f}"


def selectable(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Options a biller may choose: compliant ones, plus the patient election when it is offered."""
    return [option for option in result["options"] if (option["compliant"] and not option["requires_election"])
            or option["id"] == result.get("patient_choice")]


def _status(option: dict[str, Any], result: dict[str, Any]) -> str:
    if option["id"] == result["recommended"]:
        return badge("Recommended", "green")
    if option["requires_election"]:
        return badge("Patient election", "amber")
    if not option["compliant"]:
        return badge("Not compliant", "red")
    return badge("Compliant", "blue")


def _why(option: dict[str, Any]) -> str:
    failed = [check for check in option["checks"] if not check["ok"]]
    if failed:
        return " · ".join(f"<b>{escape(check['rule'])}</b> {escape(check['detail'])}" for check in failed)
    notes = option.get("notes") or []
    passed = [check for check in option["checks"] if check["rule"] in {"PRC-001", "PRC-006", "PRC-008"}]
    parts = [escape(check["detail"]) for check in passed][:2] + [escape(note) for note in notes][:1]
    return " · ".join(parts) or "—"


def _render_packages(result: dict[str, Any]) -> None:
    rows = result.get("packages") or []
    if not rows:
        st.caption("No hospital package contains these services.")
        return
    render_html_table(
        ["Package", "Fits clinically", "Covers", "Package price", "This payer", "Why / why not"],
        [[escape(item["name"]) + f"<br><small>{escape(item['category'])}" + (" · shoppable service" if item.get("shoppable") else "") + "</small>",
          badge("Yes", "green") if item["applicable"] else badge("No", "gray"),
          ", ".join(f"<code>{escape(code)}</code>" for code in item["covered_codes"]) or "—", _money(item["price"]),
          badge("Allowed", "green") if item["payer_check"]["ok"] else badge("Not allowed", "red"),
          escape(" · ".join(check["detail"] for check in item["checks"] if not check["ok"]) or item["payer_check"]["detail"])]
         for item in rows],
    )


def _render_evidence(result: dict[str, Any]) -> None:
    proof = result.get("evidence") or {}
    eligibility = proof.get("eligibility") or {}
    st.markdown('<div class="nc-label">Eligibility (271)</div>', unsafe_allow_html=True)
    render_tiles([
        ("Coverage", f"{eligibility.get('status') or '—'} · {eligibility.get('payer') or 'Self-pay'}"),
        ("Plan", eligibility.get("plan") or "—"),
        ("Deductible left", _money(eligibility.get("deductible_left")) if eligibility.get("payer_class") != "Self-pay" else "—"),
        ("Coinsurance", f"{float(eligibility.get('coinsurance') or 0):.0%}" if eligibility.get("payer_class") != "Self-pay" else "—"),
        ("Out-of-pocket left", "No cap" if eligibility.get("oop_left") is None else _money(eligibility.get("oop_left"))),
    ])
    st.caption(f"{eligibility.get('detail') or ''} Contract: {eligibility.get('contract') or '—'}.")
    st.markdown('<div class="nc-label" style="margin-top:.5rem">Prior claims for these services (837 history)</div>', unsafe_allow_html=True)
    claims = proof.get("claims") or []
    if claims:
        render_html_table(["Service", "Date", "Days before", "Source"],
                          [[f"<code>{escape(item['code'])}</code>", escape(item["date"]), str(item["days_ago"]), escape(item["source"])]
                           for item in claims])
    else:
        st.caption("No prior claim for these services on this patient's chart.")
    st.markdown('<div class="nc-label" style="margin-top:.5rem">What this payer allowed (835 remittances)</div>', unsafe_allow_html=True)
    seen = [item for item in proof.get("remittance") or [] if item["remits"] or item["contract_rate"] is not None]
    if seen and result["payer_class"] != "Self-pay":
        render_html_table(
            ["Service", "Paid lines", "Contract (share of charge)", "Observed on 835s", "Gap", "Last seen"],
            [[f"<code>{escape(item['code'])}</code>", str(item["remits"]),
              f"{item['contract_rate']:.1%}" if item["contract_rate"] is not None else "—",
              f"{item['observed_rate']:.1%}" if item["observed_rate"] is not None else "—",
              (badge(f"{item['variance'] * 100:+.1f} pts", "red" if item["variance"] < -0.02 else "green")
               if item["variance"] is not None else "—"), escape(item["last"] or "—")] for item in seen])
    st.caption(proof.get("remittance_summary") or "")


def _render_explanation(result: dict[str, Any], option_id: str, key: str) -> None:
    state_key = f"{key}_explain"
    if st.button("Explain the price to the patient (AI, fact-checked)", key=f"{key}_explain_btn", icon=":material/auto_awesome:"):
        with st.spinner("Writing a plain-language explanation from the price facts..."):
            st.session_state[state_key] = {"option": option_id, **rcm_pricing.explain(result, option_id)}
    saved = st.session_state.get(state_key)
    if not saved or saved.get("option") != option_id:
        return
    render_banner(saved["source"], saved["plain"], tone="ok" if saved["ai"] else "info",
                  icon="&#10024;" if saved["ai"] else "&#128196;")
    if saved.get("problem"):
        st.caption(saved["problem"])
    with st.expander(f"Facts the explanation may use ({len(saved['facts'])})"):
        render_html_table(["Fact", "Text"], [[escape(fact["id"]), escape(fact["text"])] for fact in saved["facts"]])


def render_pricing_card(result: dict[str, Any] | None, *, key: str, chosen: str | None = None,
                        on_choose: Callable[[str], None] | None = None, attested: bool = False,
                        on_attest: Callable[[bool], None] | None = None, editable: bool = True, patient: str = "",
                        fap: bool = False, on_fap: Callable[[bool], None] | None = None) -> str | None:
    """Render the comparison; returns the option id in effect (the saved choice, else the recommendation)."""
    if not result:
        return None
    recommended = rcm_pricing.option_by_id(result, result["recommended"])
    itemized = rcm_pricing.option_by_id(result, "itemized")
    options = selectable(result)
    ids = [option["id"] for option in options]
    current = chosen if chosen in ids else result["recommended"]
    with st.container(border=True):
        card_title(
            "Smart bundled billing · item vs package",
            f"2026 charge sheet · billing_packages {result['pack_version']} · lowest compliant price for {result['payer']}",
            trailing=badge(KIND_LABEL[recommended["kind"]], {"package": "green", "payer_package": "violet"}.get(recommended["kind"], "gray")),
        )
        policy = result.get("payer_policy") or {}
        tone = "ok" if recommended["kind"] in {"package", "payer_package"} else "info"
        detail = str(policy.get("text") or "") + (f" ({policy['citation']})" if policy.get("citation") else "")
        render_banner(result["summary"], detail, tone=tone, icon="&#128230;")
        render_tiles([
            ("Item by item · patient pays", _money(itemized["patient"])),
            ("Recommended", recommended["label"]),
            ("Patient pays (recommended)", _money(recommended["patient"])),
            ("Patient saves", _money(result["savings"]["patient"])),
            ("Hospital expected", f"{_money(recommended['hospital'])} ({result['savings']['hospital_change']:+,.2f})"),
            ("Packages that fit", str(sum(1 for item in result["packages"] if item["applicable"]))),
        ])
        render_html_table(
            ["Pricing option", "Patient pays", "Plan pays", "Hospital receives", "Status", "Why"],
            [[f"<b>{escape(option['label'])}</b><br><small>{escape(KIND_LABEL[option['kind']])}</small>", _money(option["patient"]),
              _money(option["payer"]), _money(option["hospital"]), _status(option, result), _why(option)] for option in result["options"]],
            ["blocked" if not option["compliant"] else "" for option in result["options"]],
        )
        if on_fap is not None:
            st.checkbox("Patient qualifies for financial assistance (caps the price at the amounts generally billed, 26 CFR 1.501(r)-5)",
                        value=fap, key=f"{key}_fap", disabled=not editable,
                        on_change=lambda: on_fap(bool(st.session_state.get(f"{key}_fap"))))
        if len(options) > 1:
            labels = {option["id"]: f"{option['label']} · patient {_money(option['patient'])}"
                      + (" · recommended" if option["id"] == result["recommended"] else "")
                      + (" · needs the patient's written request" if option["requires_election"] else "") for option in options}
            radio_key = f"{key}_choice_{zlib.crc32('|'.join(ids).encode()):08x}"  # new options -> fresh widget state
            st.radio("Bill as" if on_choose else "Show the quote for", ids, index=ids.index(current), format_func=labels.get, key=radio_key,
                     disabled=not editable, horizontal=False,
                     on_change=(lambda: on_choose(st.session_state.get(radio_key))) if on_choose else None)
            current = st.session_state.get(radio_key, current) if not on_choose else current
        option = rcm_pricing.option_by_id(result, current)
        if option["requires_election"]:
            text = (f"The patient asked in writing that {result['payer']} not be billed for these services and pays "
                    f"{_money(option['patient'])} in full ({rcm_pricing.pack()['self_pay_election']['citation']}).")
            if on_attest is not None:
                st.checkbox(text, value=attested, key=f"{key}_attest", disabled=not editable,
                            on_change=lambda: on_attest(bool(st.session_state.get(f"{key}_attest"))))
                if not attested:
                    render_banner("Billing the plan until the patient's request is confirmed",
                                  "Tick the confirmation once the signed request and the payment are on file.", tone="warn", icon="&#9888;")
            for note in option.get("notes") or []:
                st.caption("• " + note)
        if option.get("gfe"):
            gfe = option["gfe"]
            render_banner(f"Good faith estimate: {_money(gfe['amount'])}",
                          f"Give it to the patient before the service ({gfe['citation']}). A bill of {_money(gfe['dispute_at'])} or more "
                          f"lets the patient dispute it ({gfe['dispute_citation']}).", tone="info", icon="&#128203;")
            st.download_button("Download good faith estimate (.txt)", data=rcm_pricing.gfe_text(result, option["id"], patient=patient),
                               file_name=f"good_faith_estimate_{key}.txt", mime="text/plain", icon=":material/download:",
                               key=f"{key}_gfe_dl")
        with st.expander(f"Line detail · {option['label']}"):
            render_html_table(
                ["Code", "Service", "Charge", "Allowed / price", "Plan pays", "Patient", "Package", "Adjustment codes"],
                [[f"<code>{escape(line['code'])}</code>", escape(line["description"]), _money(line["charge"]), _money(line["allowed"]),
                  _money(line["payer"]), _money(line["patient"]), escape(line["package"] or "—"),
                  " ".join(f"<code>{escape(code)}</code>" for code in line["carc"])] for line in option["lines"]])
        with st.expander(f"Packages checked ({len(result['packages'])})"):
            _render_packages(result)
        with st.expander("Payer evidence · eligibility (271), prior claims, remittances (835)"):
            _render_evidence(result)
        _render_explanation(result, option["id"], key)
        with st.expander("Compliance rules"):
            render_html_table(["Rule", "What it checks", "Source"],
                              [[f"<code>{escape(rule_id)}</code>", f"<b>{escape(meta.get('title', ''))}</b><br>{escape(meta.get('text', ''))}",
                                f"<small>{escape(meta.get('citation', ''))}</small>"] for rule_id, meta in (rcm_pricing.pack().get("rules") or {}).items()])
    return option["id"]
