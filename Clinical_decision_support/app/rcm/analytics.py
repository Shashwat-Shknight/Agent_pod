"""Revenue-cycle KPIs (HFMA MAP Keys definitions) and denial analytics, computed from the ledger.

The ledger records the first submission, the first 277CA and the first 835 of every account, so the
"first-pass" measures (clean claim rate, first-pass acceptance, initial denial rate) are exact rather
than inferred from current statuses. Balance-based measures (days in A/R, net collection rate, aging)
come from the patient accounts through ``engine.kpis``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from app.rcm import carc
from app.rcm import engine as rcm


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _pct(numerator: float, denominator: float) -> float | None:
    return round(100.0 * numerator / denominator, 1) if denominator else None


def by_account(events: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    chains: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        chains[str(event.get("account_id"))].append(event)
    for chain in chains.values():
        chain.sort(key=lambda event: int(event.get("seq") or 0))
    return chains


def _first(chain: list[dict[str, Any]], *types: str) -> dict[str, Any] | None:
    return next((event for event in chain if event.get("type") in types), None)


def first_pass(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Clean claim rate, first-pass acceptance and initial denial rate from each account's first attempt."""
    scrubbed = clean = submitted = accepted = remitted = denied_claims = 0
    remit_charges = remit_denied = 0.0
    lags: list[int] = []
    pay_days: list[float] = []
    for chain in by_account(events).values():
        submit = _first(chain, "submitted")
        if submit:
            submitted += 1
            prior = [event for event in chain if int(event["seq"]) < int(submit["seq"])]
            scrub = next((event for event in reversed(prior) if event.get("type") == "scrubbed"), None)
            overridden = any(event.get("type") == "scrub_override" for event in prior)
            if scrub is not None:
                scrubbed += 1
                clean += int(bool((scrub.get("payload") or {}).get("clean")) and not overridden)
            ack = next((event for event in chain if int(event["seq"]) > int(submit["seq"])
                        and event.get("type") in {"ack_accepted", "ack_rejected"}), None)
            accepted += int(bool(ack and ack.get("type") == "ack_accepted"))
            served = rcm.parse_date((submit.get("payload") or {}).get("service_date"))
            sent = _when(submit.get("at"))
            if served and sent:
                lags.append(max(0, (sent.date() - served).days))
        remit = _first(chain, "remit_paid", "remit_partial", "remit_denied")
        if remit:
            remitted += 1
            payload = remit.get("payload") or {}
            denied_claims += int(remit.get("type") != "remit_paid")
            remit_charges += rcm._number(payload.get("charge"))
            remit_denied += rcm._number(payload.get("denied"))
            if submit and _when(remit.get("at")) and _when(submit.get("at")):
                pay_days.append(max(0.0, (_when(remit["at"]) - _when(submit["at"])).total_seconds() / 86400))
    return {
        "submitted": submitted, "scrubbed": scrubbed, "clean": clean, "accepted": accepted, "remitted": remitted,
        "denied_claims": denied_claims,
        "Clean claim rate %": _pct(clean, scrubbed),
        "First-pass acceptance %": _pct(accepted, submitted),
        "Initial denial rate % (claims)": _pct(denied_claims, remitted),
        "Initial denial rate % ($)": _pct(remit_denied, remit_charges),
        "Charge lag (days)": round(sum(lags) / len(lags), 1) if lags else None,
        "Days to payment": round(sum(pay_days) / len(pay_days), 1) if pay_days else None,
    }


def denial_lines(events: list[dict[str, Any]], accounts: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every denied line from posted 835s (the ledger), plus account-level denials that predate the ledger."""
    rows = []
    seen_accounts = set()
    for event in events:
        if event.get("type") not in {"remit_partial", "remit_denied"}:
            continue
        payload = event.get("payload") or {}
        seen_accounts.add(str(event.get("account_id")))
        for line in payload.get("lines") or []:
            if not line.get("denied"):
                continue
            codes = carc.denial_codes(line.get("carc") or [])
            code = codes[0] if codes else "CO-16"
            info = carc.describe(code)
            rows.append({"account_id": event.get("account_id"), "payer": payload.get("payer", ""), "cpt": line.get("code", ""),
                         "carc": code, "root_cause": info["root_cause"] or "Other", "owner": info["owner"],
                         "preventable": info["preventable"], "amount": rcm._number(line.get("denied")), "at": event.get("at")})
    for account in accounts or []:
        account_id = str(account.get("Account_ID") or "")
        if account_id in seen_accounts or str(account.get("Claim_Status") or "") not in {"Denied", "Partially denied"}:
            continue
        codes = carc.denial_codes(str(account.get("Denial_Reasons") or ""))
        code = codes[0] if codes else "CO-16"
        info = carc.describe(code)
        rows.append({"account_id": account_id, "payer": account.get("Payer", ""), "cpt": "", "carc": code,
                     "root_cause": info["root_cause"] or "Other", "owner": info["owner"], "preventable": info["preventable"],
                     "amount": rcm._number(account.get("Denied_Amount")), "at": account.get("Insurance_Adjudication_Date")})
    return rows


def breakdown(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    total = sum(row["amount"] for row in rows) or 0.0
    for row in rows:
        name = str(row.get(key) or "Unknown")
        group = groups.setdefault(name, {key: name, "lines": 0, "amount": 0.0, "accounts": set(), "carcs": defaultdict(int),
                                         "preventable": row.get("preventable", False), "owner": row.get("owner", "")})
        group["lines"] += 1
        group["amount"] += row["amount"]
        group["accounts"].add(row["account_id"])
        group["carcs"][row["carc"]] += 1
    out = []
    for group in groups.values():
        top = max(group["carcs"].items(), key=lambda item: item[1])[0] if group["carcs"] else ""
        out.append({key: group[key], "lines": group["lines"], "accounts": len(group["accounts"]),
                    "amount": rcm.money(group["amount"]), "share %": _pct(group["amount"], total) or 0.0,
                    "top_carc": top, "preventable": group["preventable"], "owner": group["owner"]})
    return sorted(out, key=lambda item: -item["amount"])


def kpis(accounts: list[dict[str, Any]], events: list[dict[str, Any]], claims: list[dict[str, Any]] | None = None,
         today: date | None = None) -> dict[str, Any]:
    """The command-center KPI set: first-pass measures, denials, payment integrity and A/R."""
    today = today or date.today()
    base = rcm.kpis(accounts, claims, today)
    passes = first_pass(events)
    denied = denial_lines(events, accounts)
    denied_total = sum(row["amount"] for row in denied)
    preventable = sum(row["amount"] for row in denied if row["preventable"])
    decided = [event for event in events if event.get("type") in {"appeal_overturned", "appeal_upheld"}]
    overturned = sum(1 for event in decided if event.get("type") == "appeal_overturned")
    underpaid = sum(rcm._number((event.get("payload") or {}).get("underpaid")) for event in events
                    if event.get("type") == "underpayment_found")
    written_off = sum(rcm._number((event.get("payload") or {}).get("amount")) for event in events if event.get("type") == "written_off")
    cash = sum(rcm._number((event.get("payload") or {}).get("paid")) + rcm._number((event.get("payload") or {}).get("secondary_paid"))
               for event in events if str(event.get("type") or "").startswith("remit_"))
    payer_ar = rcm.money(sum(rcm._number(row.get("Payer_Expected_Payment")) + rcm._number(row.get("Secondary_Expected_Payment"))
                             for row in accounts if row.get("Claim_Status") in {"Ready to submit", "Submitted", "Accepted", "Rejected"}))
    return {
        **passes,
        "Denial overturn rate %": _pct(overturned, len(decided)),
        "Preventable denials % ($)": _pct(preventable, denied_total),
        "Denied $ (open + closed)": rcm.money(denied_total),
        "Denial write-offs $": rcm.money(written_off),
        "Underpayments found $": rcm.money(underpaid),
        "Cash posted $": rcm.money(cash),
        "Payer A/R $": payer_ar,
        "Patient A/R $": base["Outstanding patient A/R"],
        "Days in A/R": base["Days in A/R"],
        "Patient A/R over 90 days %": base["Patient A/R over 90 days %"],
        "Net collection rate %": base["Net collection rate %"],
        "Point-of-service collection rate %": base["Point-of-service collection rate %"],
        "Gross charges $": base["Gross charges"],
        "A/R by aging bucket": base["A/R by aging bucket"],
        "accounts": len(accounts),
        "events": len(events),
    }


KPI_DEFINITIONS = {
    "Clean claim rate %": "First submissions whose last scrub had no errors and no override, over first submissions that were scrubbed (HFMA MAP Key).",
    "First-pass acceptance %": "First submissions accepted on the first 277CA, over all first submissions.",
    "Initial denial rate % (claims)": "Accounts whose first 835 denied at least one line, over accounts with a first 835 (HFMA MAP Key).",
    "Initial denial rate % ($)": "Denied dollars on first 835s over charges on those 835s.",
    "Denial overturn rate %": "Appeals overturned over appeals decided.",
    "Preventable denials % ($)": "Denied dollars whose root cause is preventable at the front end or in coding, over all denied dollars.",
    "Underpayments found $": "Allowed amounts below contract found when posting 835s (payment variance).",
    "Charge lag (days)": "Average days from date of service to first claim submission.",
    "Days to payment": "Average days from first submission to the first 835.",
    "Days in A/R": "Open A/R over average daily charges for the last 90 days (HFMA MAP Key).",
    "Net collection rate %": "Payments over charges less contractual adjustments and denials (HFMA MAP Key).",
}
