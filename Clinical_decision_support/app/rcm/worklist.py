"""One prioritized revenue-cycle work queue: what to work next, why, by whom, and by when.

Items come from every place money gets stuck: claims held by the scrubber, clearinghouse rejections,
claims ready but not sent, open denials, appeals waiting on the payer, underpayments and patient
balances. Each item is ranked by expected recovery and urgency:

    score = dollars at stake x chance of recovering them x urgency
    urgency rises from 1 to 3 as the deadline (timely filing, appeal window, statement due date) nears

The chance of overturning a denial starts at the rule-pack prior for its root cause and is re-estimated
from this hospital's own appeal outcomes in the ledger (empirical Bayes), so the queue learns.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from app.rcm import carc
from app.rcm import engine as rcm
from app.rcm.analytics import by_account

PRIOR_STRENGTH = 10.0


def _settings() -> dict[str, Any]:
    return carc.pack().get("work_queue") or {}


def overturn_odds(events: list[dict[str, Any]]) -> dict[str, float]:
    """Learned overturn probability per root cause from decided appeals (prior counts as 10 appeals)."""
    tallies: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    chains = by_account(events)
    for chain in chains.values():
        cause = ""
        for event in chain:
            if event.get("type") in {"remit_denied", "remit_partial"}:
                cause = carc.primary_root_cause((event.get("payload") or {}).get("denial_codes") or [])
            if event.get("type") in {"appeal_overturned", "appeal_upheld"} and cause:
                tallies[cause][0] += 1
                tallies[cause][1] += int(event["type"] == "appeal_overturned")
    odds = {}
    for code, entry in (carc.pack().get("carc") or {}).items():
        cause = entry.get("root_cause")
        if not cause or cause in odds:
            continue
        prior = float(entry.get("overturn_prior", 0.3))
        n, won = tallies.get(cause, (0, 0))
        odds[cause] = round((won + PRIOR_STRENGTH * prior) / (n + PRIOR_STRENGTH), 3)
    return odds


QUICK_WINS = {"Clearinghouse rejection", "Scrub hold"}  # fast to fix and they block cash: never below P2


def _urgency(kind: str, days_left: int | None) -> float:
    if days_left is None:
        return 1.0
    if kind == "Patient balance":  # a statement past its due date ages slowly toward the 120-day 501(r) notice period
        return round(1.0 + min(max(0, -days_left), 120) / 120.0, 2)
    if days_left <= 0:
        return 3.0
    return round(1.0 + 2.0 * max(0.0, 1.0 - days_left / 30.0), 2)


def _priority(kind: str, score: float, days_left: int | None) -> str:
    if kind == "Patient balance":
        return "P2" if score >= 500 or (days_left is not None and days_left < -60) else "P3"
    if (days_left is not None and days_left <= 7) or score >= 1000:
        return "P1"
    if kind in QUICK_WINS or (days_left is not None and days_left <= 30) or score >= 250:
        return "P2"
    return "P3"


def _age(when: Any, today: date) -> int:
    try:
        day = datetime.fromisoformat(str(when)).date()
    except (TypeError, ValueError):
        day = rcm.parse_date(when)
    return max(0, (today - day).days) if day else 0


def build(accounts: list[dict[str, Any]], events: list[dict[str, Any]], *, today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    chains = by_account(events)
    odds = overturn_odds(events)
    sla = _settings().get("sla_days") or {}
    recovery = _settings().get("recovery_odds") or {}
    items: list[dict[str, Any]] = []

    def add(kind: str, account: dict[str, Any], *, amount: float, deadline: date | None, action: str, owner: str,
            p_recover: float | None = None, root_cause: str = "", codes: list[str] | None = None, since: Any = None) -> None:
        days_left = (deadline - today).days if deadline else None
        p = float(recovery.get(kind, 0.5) if p_recover is None else p_recover)
        urgency = _urgency(kind, days_left)
        score = round(max(0.0, amount) * p * urgency, 2)
        age = _age(since or account.get("Last_Updated") or account.get("Service_Date"), today)
        if kind == "Patient balance" and days_left is not None:
            age = max(0, -days_left)  # the clock starts when the statement falls past due
        limit = int(sla.get(kind, 10))
        items.append({
            "id": f"{kind[:3].upper()}-{account.get('Account_ID')}", "type": kind, "account_id": str(account.get("Account_ID") or ""),
            "patient": str(account.get("Patient_Name") or ""), "mrn": str(account.get("MRN") or ""), "payer": str(account.get("Payer") or "Self-pay"),
            "amount": rcm.money(amount), "p_recover": round(p, 3), "expected_recovery": rcm.money(amount * p),
            "deadline": deadline.isoformat() if deadline else "", "days_left": days_left, "urgency": urgency, "score": score,
            "priority": _priority(kind, score, days_left), "owner": owner, "next_action": action, "root_cause": root_cause,
            "codes": codes or [], "age_days": age, "sla_days": limit, "sla": "Breached" if age > limit else "On track",
        })

    for account in accounts:
        status = str(account.get("Claim_Status") or "")
        chain = chains.get(str(account.get("Account_ID")), [])
        klass = rcm.payer_class({"Payer_Name": account.get("Payer"), "Plan_Type": account.get("Plan_Type")})
        served = rcm.parse_date(account.get("Service_Date"))
        filing_deadline = carc.timely_filing_deadline(klass, served) if served else None
        expected = rcm._number(account.get("Payer_Expected_Payment")) + rcm._number(account.get("Secondary_Expected_Payment"))
        last = chain[-1] if chain else {}
        if status in {"Ready to submit", "Draft"} and klass != "Self-pay":
            scrub = next((event for event in reversed(chain) if event.get("type") == "scrubbed"), None)
            blocking = [item for item in ((scrub or {}).get("payload") or {}).get("findings") or [] if item.get("severity") == "error"]
            if blocking:
                add("Scrub hold", account, amount=expected, deadline=filing_deadline, owner=blocking[0].get("owner") or "Billing",
                    action=f"Fix {blocking[0]['edit']}: {blocking[0].get('fix') or blocking[0].get('title')}",
                    root_cause=blocking[0].get("root_cause", ""), codes=[item["edit"] for item in blocking], since=scrub.get("at"))
            else:
                corrected = str(account.get("Denial_Status") or "") == "Corrected claim sent"
                add("Ready to submit", account, amount=expected, deadline=filing_deadline, owner="Billing",
                    action="Submit the corrected claim (frequency 7)" if corrected else "Scrub and submit the claim (837)",
                    since=last.get("at"))
        elif status == "Rejected":
            rejection = next((event for event in reversed(chain) if event.get("type") == "ack_rejected"), {})
            problems = (rejection.get("payload") or {}).get("problems") or []
            add("Clearinghouse rejection", account, amount=expected, deadline=filing_deadline, owner="Billing",
                action="Fix and resubmit: " + (", ".join(problems) or "see the 277CA"), root_cause="Missing or invalid information",
                since=rejection.get("at"))
        elif status in {"Denied", "Partially denied"}:
            denial = str(account.get("Denial_Status") or "")
            if denial in {"Written off", "Overturned", "Resolved", "Corrected claim sent"}:
                pass
            else:
                codes = carc.denial_codes(str(account.get("Denial_Reasons") or ""))
                cause = carc.primary_root_cause(codes) or "Missing or invalid information"
                remitted = rcm.parse_date(account.get("Insurance_Adjudication_Date")) or today
                deadline = carc.appeal_deadline(klass, remitted)
                info = carc.describe(codes[0]) if codes else {"action": "Work the denial with the payer", "owner": "Billing"}
                kind = "Appeal pending" if denial == "Appeal filed" else "Denial"
                add(kind, account, amount=rcm._number(account.get("Denied_Amount")), deadline=deadline,
                    owner=info.get("owner") or "Billing", root_cause=cause, codes=codes,
                    p_recover=None if kind == "Appeal pending" else odds.get(cause, info.get("overturn_prior", 0.3)),
                    action="Await the payer's appeal decision" if kind == "Appeal pending" else
                    (info.get("action") or "Work the denial") + (" (upheld once: consider second-level appeal or write-off)" if denial == "Upheld" else ""),
                    since=account.get("Insurance_Adjudication_Date"))
        if status in {"Paid", "Partially denied", "Denied"}:
            remits = [event for event in chain if str(event.get("type") or "").startswith("remit_")]
            found = [event for event in chain if event.get("type") == "underpayment_found"]
            if remits and found and int(found[-1]["seq"]) > int(remits[-1]["seq"]):
                payload = found[-1].get("payload") or {}
                remitted = rcm.parse_date(account.get("Insurance_Adjudication_Date")) or today
                add("Underpayment", account, amount=rcm._number(payload.get("underpaid")), deadline=carc.appeal_deadline(klass, remitted),
                    owner="Payment integrity", action="Dispute: allowed below contract on " + ", ".join(
                        item.get("code", "") for item in payload.get("lines") or []), root_cause="Contract variance",
                    codes=[item.get("code", "") for item in payload.get("lines") or []], since=found[-1].get("at"))
        balance = rcm._number(account.get("Delta_Patient_Balance"))
        if balance > 0.004 and account.get("Follow_up_Priority") in {"High", "Medium"} and status in {"Paid", "Partially denied", "Denied", "Self-pay"}:
            add("Patient balance", account, amount=balance, deadline=rcm.parse_date(account.get("Payment_Due_Date")),
                owner="Patient financial services", action=str(account.get("Recommended_Action") or "Send statement"),
                since=account.get("Statement_Date"))
    return sorted(items, key=lambda item: (-item["score"], item["days_left"] if item["days_left"] is not None else 9999))


def summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_type: dict[str, dict[str, float]] = defaultdict(lambda: {"items": 0, "amount": 0.0})
    for item in items:
        by_type[item["type"]]["items"] += 1
        by_type[item["type"]]["amount"] += item["amount"]
    return {
        "items": len(items),
        "at_stake": rcm.money(sum(item["amount"] for item in items)),
        "expected_recovery": rcm.money(sum(item["expected_recovery"] for item in items)),
        "p1": sum(1 for item in items if item["priority"] == "P1"),
        "breached": sum(1 for item in items if item["sla"] == "Breached"),
        "by_type": {kind: {"items": int(value["items"]), "amount": rcm.money(value["amount"])} for kind, value in by_type.items()},
    }
