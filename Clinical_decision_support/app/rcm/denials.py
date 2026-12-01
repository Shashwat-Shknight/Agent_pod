"""Denial management: corrected claims, appeals and write-offs, with a full history on the account.

Pure logic (no Streamlit) so it is testable. The simulated payer decides an appeal from the evidence:
  * CO-197 (no authorization)   -> overturned when a retro-authorization number is supplied
  * CO-50  (medical necessity)  -> overturned when a diagnosis on the claim supports the service
  * CO-16  (missing information)-> overturned when the corrected information is supplied
  * CO-27  (coverage ended)     -> upheld: bill the secondary payer or the patient instead
Anything else is upheld and stays in the queue for a write-off decision.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.rcm import engine as rcm

OPEN = "Open"
CLOSED_STATES = {"Overturned", "Written off", "Resolved"}
WRITE_OFF_REASONS = (
    "Provider liable - no authorization obtained (CO-197)",
    "Not medically necessary - not billable to patient (CO-50)",
    "Timely filing limit expired (CO-29)",
    "Duplicate claim (CO-18)",
    "Small balance write-off",
    "Administrative write-off (management approval)",
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def history(account: dict[str, Any]) -> list[dict[str, Any]]:
    raw = account.get("Denial_History") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    return [item for item in raw if isinstance(item, dict)]


def add_history(account: dict[str, Any], action: str, detail: str, user: str) -> dict[str, Any]:
    row = dict(account)
    row["Denial_History"] = json.dumps(history(account) + [{"at": _now(), "action": action, "detail": detail, "by": user}])
    return row


def reasons(account: dict[str, Any]) -> list[str]:
    return [code for code in str(account.get("Denial_Reasons") or "").split(";") if code]


def denial_status(account: dict[str, Any]) -> str:
    if str(account.get("Claim_Status") or "") not in {"Denied", "Partially denied"} and not account.get("Denial_Status"):
        return ""
    return str(account.get("Denial_Status") or OPEN)


def is_open(account: dict[str, Any]) -> bool:
    status = denial_status(account)
    return bool(status) and status not in CLOSED_STATES and str(account.get("Claim_Status") or "") in {"Denied", "Partially denied"}


def denied_lines(record: dict[str, Any] | None, account: dict[str, Any]) -> list[dict[str, Any]]:
    """The claim lines the payer denied (from the encounter's claim lines and the account's CARC codes)."""
    codes = set(reasons(account))
    lines = ((record or {}).get("bill_estimate") or {}).get("claim_lines") or []
    out = []
    for line in lines:
        if "CO-197" in codes and line.get("auth_required") and not line.get("auth_number"):
            out.append({**line, "carc": "CO-197"})
        elif "CO-50" in codes and not rcm.necessity_supported(line.get("code", ""), line.get("dx") or []):
            out.append({**line, "carc": "CO-50"})
        elif "CO-27" in codes:
            out.append({**line, "carc": "CO-27"})
    return out


def supporting_prefixes(code: str) -> list[str]:
    return rcm.necessity_rules().get(str(code).strip().upper(), [])


def correct_lines(lines: list[dict[str, Any]], *, auth_number: str = "", supporting_dx: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    """Corrected claim lines: add the retro-authorization and/or the supporting diagnosis pointer."""
    changes, fixed = [], []
    for line in lines:
        row = dict(line)
        if auth_number and row.get("auth_required") and not row.get("auth_number"):
            row["auth_number"] = auth_number.strip()
            changes.append(f"{row['code']}: authorization {auth_number.strip()} added")
        if supporting_dx and not rcm.necessity_supported(row.get("code", ""), row.get("dx") or []):
            pointers = list(dict.fromkeys([supporting_dx] + list(row.get("dx") or [])))[:4]
            if rcm.necessity_supported(row.get("code", ""), pointers):
                row["dx"] = pointers
                changes.append(f"{row['code']}: diagnosis pointer {supporting_dx} added")
        fixed.append(row)
    return fixed, changes


def appeal_outcome(account: dict[str, Any], lines: list[dict[str, Any]], *, auth_number: str = "",
                   supporting_dx: str = "", corrected_info: str = "") -> tuple[str, str]:
    """('Overturned' | 'Upheld', explanation) from the evidence attached to the appeal."""
    codes = reasons(account)
    fixed, _ = correct_lines(lines, auth_number=auth_number, supporting_dx=supporting_dx)
    unresolved = []
    for code in codes:
        if code == "CO-197" and any(line.get("auth_required") and not line.get("auth_number") for line in fixed):
            unresolved.append("CO-197 needs a retro-authorization number")
        elif code == "CO-50" and any(not rcm.necessity_supported(line.get("code", ""), line.get("dx") or []) for line in fixed):
            unresolved.append("CO-50 needs a diagnosis on the claim that supports the service")
        elif code == "CO-16" and not corrected_info.strip():
            unresolved.append("CO-16 needs the missing claim information")
        elif code == "CO-27":
            unresolved.append("CO-27 coverage had ended on the date of service; bill the secondary payer or the patient")
    if unresolved:
        return "Upheld", "Denial upheld: " + "; ".join(unresolved) + "."
    return "Overturned", "Payer overturned the denial on appeal: the attached evidence resolves " + ", ".join(codes) + "."


def write_off(account: dict[str, Any], reason: str, user: str) -> dict[str, Any]:
    if reason not in WRITE_OFF_REASONS:
        raise ValueError("Choose a write-off reason.")
    amount = rcm.money(rcm._number(account.get("Denied_Amount")))
    row = add_history(account, "Write-off", f"${amount:,.2f} written off: {reason}", user)
    row["Denial_Status"] = "Written off"
    row["Write_Off_Amount"] = amount
    row["Write_Off_Reason"] = reason
    return rcm.refresh_account(row)


def queue_summary(accounts: list[dict[str, Any]]) -> dict[str, Any]:
    adjudicated = [a for a in accounts if str(a.get("Claim_Status") or "") in {"Paid", "Partially denied", "Denied"}]
    denied = [a for a in adjudicated if str(a.get("Claim_Status")) in {"Denied", "Partially denied"}]
    open_items = [a for a in accounts if is_open(a)]
    return {
        "adjudicated": len(adjudicated),
        "approved": sum(1 for a in adjudicated if a.get("Claim_Status") == "Paid"),
        "denied": len(denied),
        "denial_rate": (len(denied) / len(adjudicated)) if adjudicated else 0.0,
        "open": len(open_items),
        "open_amount": rcm.money(sum(rcm._number(a.get("Denied_Amount")) for a in open_items)),
        "overturned": sum(1 for a in accounts if a.get("Denial_Status") == "Overturned"),
        "written_off": rcm.money(sum(rcm._number(a.get("Write_Off_Amount")) for a in accounts)),
    }
