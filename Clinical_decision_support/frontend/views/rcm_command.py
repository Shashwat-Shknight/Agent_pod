"""RCM Command Center: revenue-cycle KPIs, one prioritized work queue, denial analytics, payment integrity,
the claim ledger, and the rules and models behind every number."""

from __future__ import annotations

import json
from html import escape

import pandas as pd
import requests
import streamlit as st

from app.rcm import analytics, carc, ledger, pricing, risk, scrubber, worklist
from app.rcm.gateway import simulation_mode
from app.rules import packs
from frontend import rcm_service
from frontend.ui.components import badge, card_title, page_title, render_banner, render_html_table, render_tiles
from frontend.ui.data import backend_error_message
from frontend.ui.shell import render_page
from frontend.ui.state import go_to

SERIES_BLUE = "#257de0"  # categorical slot 1 (single-series bars)
PRIORITY_TONE = {"P1": "red", "P2": "amber", "P3": "gray"}
TYPE_PAGE = {"Scrub hold": "rcm_batch", "Clearinghouse rejection": "rcm_batch", "Ready to submit": "rcm_batch", "Denial": "rcm_batch",
             "Appeal pending": "rcm_batch", "Underpayment": "rcm_batch", "Patient balance": "rcm_ar"}


def _money(value) -> str:
    return f"${float(value or 0):,.2f}"


def _pct(value) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _render_kpis(metrics, queue, verification):
    render_tiles([
        ("Clean claim rate", _pct(metrics["Clean claim rate %"])),
        ("First-pass acceptance", _pct(metrics["First-pass acceptance %"])),
        ("Initial denial rate", _pct(metrics["Initial denial rate % (claims)"])
         + (f" · {_pct(metrics['Initial denial rate % ($)'])} of $" if metrics["Initial denial rate % ($)"] is not None else "")),
        ("Denial overturn rate", _pct(metrics["Denial overturn rate %"])),
        ("Days in A/R", metrics["Days in A/R"]),
        ("Net collection rate", _pct(metrics["Net collection rate %"])),
    ])
    render_tiles([
        ("Payer A/R", _money(metrics["Payer A/R $"])),
        ("Patient A/R", _money(metrics["Patient A/R $"])),
        ("Work queue", f"{queue['items']} items · {_money(queue['at_stake'])}"),
        ("Expected recovery", _money(queue["expected_recovery"])),
        ("Underpayments found", _money(metrics["Underpayments found $"])),
        ("Preventable denials", _pct(metrics["Preventable denials % ($)"])),
    ])
    if verification["events"]:
        if verification["ok"]:
            render_banner(f"RCM ledger verified · {verification['events']} events across {verification['accounts']} accounts",
                          "Every status change and posting is chained by hash; any edit or deletion of history would show here.",
                          tone="ok", icon="&#10003;")
        else:
            first = verification["broken"][0]
            render_banner("RCM ledger integrity failure", f"Account {first['account_id']} event {first['seq']}: {first['reason']}",
                          tone="danger", icon="&#9888;")


def _render_queue(items):
    if not items:
        st.caption("Nothing to work: no held, rejected, denied or underpaid claims and no high-priority patient balances.")
        return
    types = sorted({item["type"] for item in items})
    owners = sorted({item["owner"] for item in items})
    with st.container(horizontal=True, gap="small"):
        picked_types = st.multiselect("Work type", types, key="rcm_cmd_types", placeholder="All work types")
        picked_owners = st.multiselect("Owner", owners, key="rcm_cmd_owners", placeholder="All owners")
        picked_priority = st.multiselect("Priority", ["P1", "P2", "P3"], key="rcm_cmd_priority", placeholder="All priorities")
    shown = [item for item in items if (not picked_types or item["type"] in picked_types)
             and (not picked_owners or item["owner"] in picked_owners) and (not picked_priority or item["priority"] in picked_priority)]
    render_html_table(
        ["Priority", "Work", "Account", "Patient · MRN", "Payer", "At stake", "Recovery odds", "Deadline", "SLA", "Owner", "Next action"],
        [[badge(item["priority"], PRIORITY_TONE[item["priority"]]), escape(item["type"]), f"<code>{escape(item['account_id'])}</code>",
          escape(item["patient"]) + (f"<br><small>{escape(item['mrn'])}</small>" if item["mrn"] else ""), escape(item["payer"]),
          _money(item["amount"]), f"{item['p_recover']:.0%}",
          (escape(item["deadline"]) + f"<br><small>{item['days_left']} days left</small>") if item["deadline"] else "—",
          badge(item["sla"], "red" if item["sla"] == "Breached" else "green"), escape(item["owner"]), escape(item["next_action"])]
         for item in shown],
        ["blocked" if item["priority"] == "P1" else "" for item in shown],
    )
    st.caption("Score = dollars at stake × chance of recovery × urgency (1 to 3 as the deadline nears). Recovery odds for denials are "
               "learned from this hospital's appeal outcomes in the ledger, starting from the rule-pack prior for the root cause.")
    labels = {f"{item['priority']} · {item['type']} · {item['account_id']} · {item['patient']}": item for item in shown}
    if labels:
        with st.container(horizontal=True, gap="small", vertical_alignment="bottom"):
            choice = st.selectbox("Work an item", list(labels), key="rcm_cmd_open")
            st.button("Open in workspace", key="rcm_cmd_go", type="primary", on_click=go_to,
                      args=(TYPE_PAGE.get(labels[choice]["type"], "rcm_batch"),))


def _render_denials(rows):
    if not rows:
        st.caption("No denials posted yet. Denied lines appear here, by root cause, payer and service, as soon as an 835 posts them.")
        return
    causes = analytics.breakdown(rows, "root_cause")
    total = sum(row["amount"] for row in rows)
    with st.container(border=True):
        card_title("Denied dollars by root cause", f"{len(rows)} denied lines · {_money(total)} · "
                   f"{_pct(analytics._pct(sum(r['amount'] for r in rows if r['preventable']), total))} preventable")
        chart = pd.DataFrame({"Root cause": [row["root_cause"] for row in causes], "Denied $": [row["amount"] for row in causes]})
        st.bar_chart(chart, x="Root cause", y="Denied $", horizontal=True, color=SERIES_BLUE, height=max(160, 46 * len(causes)))
        render_html_table(
            ["Root cause", "Denied", "Share", "Lines", "Accounts", "Top CARC", "Preventable", "Owner", "How to prevent it"],
            [[escape(row["root_cause"]), _money(row["amount"]), f"{row['share %']:.1f}%", str(row["lines"]), str(row["accounts"]),
              f"<code>{escape(row['top_carc'])}</code>", badge("Yes", "amber") if row["preventable"] else badge("No", "gray"),
              escape(row["owner"]), escape((carc.pack().get("root_causes") or {}).get(row["root_cause"], {}).get("prevention", ""))]
             for row in causes])
    left, right = st.columns(2, gap="medium")
    with left, st.container(border=True):
        card_title("By payer")
        render_html_table(["Payer", "Denied", "Lines", "Top CARC"],
                          [[escape(row["payer"]), _money(row["amount"]), str(row["lines"]), f"<code>{escape(row['top_carc'])}</code>"]
                           for row in analytics.breakdown(rows, "payer")])
    with right, st.container(border=True):
        card_title("By service")
        render_html_table(["CPT/HCPCS", "Denied", "Lines", "Top CARC"],
                          [[f"<code>{escape(row['cpt'] or '(account level)')}</code>", _money(row["amount"]), str(row["lines"]),
                            f"<code>{escape(row['top_carc'])}</code>"] for row in analytics.breakdown(rows, "cpt")])


def _render_payment_integrity(events):
    found = [event for event in events if event.get("type") == "underpayment_found"]
    mode = simulation_mode(st.session_state.get("rcm_payer_mode"))
    st.caption(f"Every 835 is compared line by line with the contract (allowed amount) and the member's benefits. Simulated payer: "
               f"{'pays per contract' if mode == 'contract' else 'realistic (some services paid below contract)'}; change it on "
               "Batch Claims & Denials → Remittance.")
    if not found:
        st.caption("No variances found yet.")
        return
    rows = [(event, line) for event in found for line in (event.get("payload") or {}).get("lines") or []]
    render_tiles([("Underpaid (allowed below contract)", _money(sum((e.get("payload") or {}).get("underpaid", 0) for e in found))),
                  ("Payer shortfall", _money(sum((e.get("payload") or {}).get("payer_shortfall", 0) for e in found))),
                  ("Claims affected", len(found)), ("Lines affected", len(rows))])
    render_html_table(
        ["Found", "Account", "Payer", "CPT", "Kind", "Contract allowed", "Paid allowed", "Variance", "Paid vs expected"],
        [[escape(str(event.get("at", "")).replace("T", " ")), f"<code>{escape(str(event.get('account_id')))}</code>",
          escape(str((event.get("payload") or {}).get("payer") or "")), f"<code>{escape(str(line.get('code')))}</code>",
          escape(str(line.get("kind") or "")), _money(line.get("expected_allowed")), _money(line.get("paid_allowed")),
          _money(line.get("variance")), f"{_money(line.get('paid'))} vs {_money(line.get('expected_paid'))}"] for event, line in rows])


def _render_ledger(events, verification):
    if not events:
        st.caption("The ledger is empty: events appear when encounters are sent to RCM, submitted and remitted.")
        return
    chains = analytics.by_account(events)
    accounts = sorted(chains, key=lambda key: chains[key][-1].get("at", ""), reverse=True)
    account_id = st.selectbox("Account", accounts, key="rcm_cmd_ledger_account",
                              format_func=lambda key: f"{key} · {len(chains[key])} events · now {chains[key][-1].get('to_status')}")
    chain = chains[account_id]
    check = ledger.verify(chain)
    st.markdown(badge("Hash chain verified", "green") if check["ok"] else badge("Hash chain broken: " + check["broken"][0]["reason"], "red"),
                unsafe_allow_html=True)
    render_html_table(
        ["#", "When", "Event", "Claim status", "Denial work", "By", "Detail", "Hash"],
        [[str(event.get("seq")), escape(str(event.get("at", "")).replace("T", " ")), escape(event.get("label") or ""),
          escape(f"{event.get('from_status') or '(new)'} → {event.get('to_status')}"),
          escape(f"{event.get('from_denial') or '—'} → {event.get('to_denial') or '—'}" if event.get("to_denial") or event.get("from_denial") else "—"),
          escape(str(event.get("actor") or "")), escape(str(event.get("detail") or "")[:120]), f"<code>{escape(str(event.get('hash'))[:12])}</code>"]
         for event in chain])
    st.download_button("Download this account's ledger (JSON)", data=json.dumps(chain, indent=1, default=str),
                       file_name=f"rcm_ledger_{account_id}.json", mime="application/json", icon=":material/download:",
                       key="rcm_cmd_ledger_dl")


def _render_rules(events):
    left, right = st.columns(2, gap="medium")
    with left, st.container(border=True):
        card_title("Scrubber edits", f"claim_edits {packs.load_pack('claim_edits')['version']} · errors hold the claim")
        render_html_table(["Edit", "Severity", "Checks", "Owner", "Prevents"],
                          [[f"<code>{escape(edit)}</code>", badge(meta.get("severity", "").upper(),
                                                                 {"error": "red", "warning": "amber"}.get(meta.get("severity"), "gray")),
                            escape(meta.get("title", "")), escape(meta.get("owner", "")), f"<code>{escape(meta.get('expected_carc', ''))}</code>"]
                           for edit, meta in scrubber.edit_catalog().items()])
    with right, st.container(border=True):
        model = carc.pack().get("risk_model") or {}
        card_title("Denial-risk model", "explainable: payer baseline + scrubber findings + learned payer/service history")
        render_html_table(["Payer class", "Baseline denial rate", "Appeal window", "Timely filing"],
                          [[escape(klass), f"{rate:.0%}", f"{carc.appeal_window_days(klass)} days", f"{carc.timely_filing_days(klass)} days"]
                           for klass, rate in (model.get("baseline_denial_rate") or {}).items() if klass != "Self-pay"])
        weights = model.get("edit_weights") or {}
        st.caption(f"Each open error adds {weights.get('error', 4)} to the log-odds of a denial and each warning {weights.get('warning', 0.8)}; "
                   f"history counts as evidence against a prior worth {model.get('history_strength', 20)} claims. Bands: "
                   + ", ".join(f"{band['label']} up to {band['max']:.0%}" for band in model.get("bands") or []) + ".")
        learned = worklist.overturn_odds(events)
        render_html_table(["Root cause", "Overturn odds (learned)"], [[escape(cause), f"{odds:.0%}"] for cause, odds in sorted(learned.items())])
    with st.container(border=True):
        card_title("Adjustment codes (CARC)", f"rcm_denials {carc.pack()['version']} · root cause, owner, and the next best action")
        render_html_table(["Code", "Meaning", "Denial", "Root cause", "Owner", "Overturn prior", "Next best action"],
                          [[f"<code>{escape(row['code'])}</code>", escape(row["text"]), "Yes" if row["denial"] else "No",
                            escape(row["root_cause"] or "—"), escape(row["owner"] or "—"), f"{row['overturn_prior']:.0%}", escape(row["action"])]
                           for row in carc.catalog()])
    _render_packages(events)
    st.caption("Rule packs in force: " + " · ".join(f"{name} {packs.load_pack(name)['version']}"
                                                     for name in ("rcm_policy", "claim_edits", "bundling", "rcm_denials", "prior_auth",
                                                                  "billing_packages")))


def _render_packages(events):
    """Hospital packages, payer package rates, and how encounters were actually priced (from the ledger)."""
    from frontend.chargemaster import charge_sheet_item

    priced = [(event.get("payload") or {}).get("pricing") for event in events if event.get("type") in {"sent_to_rcm", "sent_self_pay"}]
    priced = [item for item in priced if item]
    packaged = [item for item in priced if item.get("kind") in {"package", "payer_package", "election"}]
    with st.container(border=True):
        card_title("Billing packages & payer package rates",
                   f"billing_packages {pricing.pack()['version']} · item vs package · lowest compliant price")
        render_tiles([("Encounters priced", len(priced)), ("Billed as a package", len(packaged)),
                      ("Patient savings vs item by item", _money(sum(float(item.get("patient_saves") or 0) for item in packaged))),
                      ("Followed the recommendation", f"{sum(1 for item in priced if item.get('followed_recommendation'))}/{len(priced)}")])
        rows = pricing.catalog(lambda code: charge_sheet_item(code))
        render_html_table(
            ["Package", "Published price", "Item-by-item cash (required services)", "Payer package rates", "Frequency"],
            [[f"<b>{escape(row['name'])}</b><br><small>{escape(row['category'])}</small>", _money(row["price"]),
              _money(row["reference_cash"]) if row.get("reference_cash") else "—",
              "<br>".join(escape(f"{rate['label']}: ${rate['rate']:,.0f}") for rate in row["payer_rates"]) or "—",
              f"once per {row['frequency_days']} days"] for row in rows])
        st.caption("Government programs never use hospital package prices; a contracted package rate is the only compliant way to bill "
                   "those services to that payer. Full rules and the quote tool: RCM tools → Package & Price Advisor.")


def show_rcm_command():
    render_page("rcm_command")
    page_title("Billing & RCM", "RCM Command Center", "Where the money is, what is stuck, and what to work next")
    try:
        accounts = rcm_service.load_accounts(include_history=True)
    except (RuntimeError, requests.exceptions.RequestException) as error:
        st.error(f"Patient accounts are unavailable: {backend_error_message(error)}")
        return
    events = rcm_service.ledger_events()
    claims = st.session_state.get("generated_claim_records") or []
    metrics = analytics.kpis(accounts, events, claims)
    items = worklist.build(accounts, events)
    queue = worklist.summary(items)
    verification = ledger.verify(events)
    _render_kpis(metrics, queue, verification)
    denied = analytics.denial_lines(events, accounts)
    queue_tab, denial_tab, integrity_tab, ledger_tab, rules_tab = st.tabs([
        f"Work queue ({queue['items']})", f"Denial analytics ({len(denied)})", "Payment integrity", "Claim ledger", "Rules & models"])
    with queue_tab:
        _render_queue(items)
    with denial_tab:
        _render_denials(denied)
    with integrity_tab:
        _render_payment_integrity(events)
    with ledger_tab:
        _render_ledger(events, verification)
    with rules_tab:
        _render_rules(events)
    with st.expander("How these KPIs are defined"):
        render_html_table(["KPI", "Definition"], [[escape(name), escape(text)] for name, text in analytics.KPI_DEFINITIONS.items()])
    st.caption(f"Risk model baseline uses rcm_denials {carc.pack()['version']}; {len(risk.outcomes_from([], events))} adjudicated lines "
               "in the ledger feed the learned history.")
