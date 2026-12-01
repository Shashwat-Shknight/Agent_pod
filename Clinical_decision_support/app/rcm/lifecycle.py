"""The claim state machine: the one place that decides which status change is allowed.

An account (one encounter, one or two claims: 837P professional and 837I facility) has two status
fields: ``Claim_Status`` (where the claim is with the payer) and ``Denial_Status`` (where the denial
work stands). Every change goes through ``advance()``: it refuses an event the current status does
not allow, sets the new statuses and writes the event to the hash-chained ledger.

    Ready to submit --submitted--> Submitted --ack_accepted--> Accepted --remit_paid--> Paid
          ^                            |                         |      --remit_partial--> Partially denied
          |                            +--ack_rejected--> Rejected      --remit_denied--> Denied
          |                                                                  |
          +------------------------ corrected_claim (frequency 7) ----------+
                                    appeal_filed -> appeal_overturned (back to Accepted for a new 835)
                                                 -> appeal_upheld -> written_off
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.rcm import ledger

# Claim statuses (the vocabulary every screen already shows).
DRAFT, READY, SELF_PAY = "Draft", "Ready to submit", "Self-pay"
SUBMITTED, ACCEPTED, REJECTED = "Submitted", "Accepted", "Rejected"
PAID, PARTIAL, DENIED = "Paid", "Partially denied", "Denied"
ADJUDICATED = frozenset({PAID, PARTIAL, DENIED})
SUBMITTABLE = frozenset({"", DRAFT, READY, REJECTED})

# Denial-work statuses.
OPEN, CORRECTED, APPEALED = "Open", "Corrected claim sent", "Appeal filed"
UPHELD, OVERTURNED, WRITTEN_OFF, RESOLVED = "Upheld", "Overturned", "Written off", "Resolved"
DENIAL_CLOSED = frozenset({OVERTURNED, WRITTEN_OFF, RESOLVED})
ANY = None


class LifecycleError(ValueError):
    """An event the account's current status does not allow (shown to the user as-is)."""


@dataclass(frozen=True)
class Transition:
    label: str
    claim_from: frozenset[str] | None          # None = any claim status
    claim_to: str | None = None                # None = unchanged
    denial_from: frozenset[str] | None = None  # None = any denial status
    denial_to: dict[str, str] = field(default_factory=dict)  # {from-denial-status or "*": to-denial-status}
    money: bool = False                        # a money movement, not a status change


def _s(*values: str) -> frozenset[str]:
    return frozenset(values)


TRANSITIONS: dict[str, Transition] = {
    "sent_to_rcm": Transition("Sent to RCM (expected adjudication)", SUBMITTABLE, READY),
    "sent_self_pay": Transition("Self-pay account opened", SUBMITTABLE | {SELF_PAY}, SELF_PAY),
    "scrubbed": Transition("Claim scrubbed", SUBMITTABLE),
    "scrub_override": Transition("Released despite scrubber errors", SUBMITTABLE),
    "submitted": Transition("Submitted to clearinghouse (837)", SUBMITTABLE, SUBMITTED),
    "ack_accepted": Transition("Accepted by payer (277CA)", _s(SUBMITTED), ACCEPTED),
    "ack_rejected": Transition("Rejected by clearinghouse (277CA)", _s(SUBMITTED), REJECTED),
    "remit_paid": Transition("835 posted: paid", _s(ACCEPTED), PAID, ANY, {CORRECTED: RESOLVED, APPEALED: RESOLVED}),
    "remit_partial": Transition("835 posted: partially denied", _s(ACCEPTED), PARTIAL, ANY, {"*": OPEN}),
    "remit_denied": Transition("835 posted: denied", _s(ACCEPTED), DENIED, ANY, {"*": OPEN}),
    "underpayment_found": Transition("Underpayment found (paid below contract)", ADJUDICATED),
    "corrected_claim": Transition("Corrected claim (frequency 7)", _s(PARTIAL, DENIED), READY,
                                  _s("", OPEN, UPHELD), {"*": CORRECTED}),
    "appeal_filed": Transition("Appeal filed", _s(PARTIAL, DENIED), None, _s("", OPEN, UPHELD), {"*": APPEALED}),
    "appeal_overturned": Transition("Appeal overturned", _s(PARTIAL, DENIED), ACCEPTED, _s(APPEALED), {"*": OVERTURNED}),
    "appeal_upheld": Transition("Appeal upheld", _s(PARTIAL, DENIED), None, _s(APPEALED), {"*": UPHELD}),
    "written_off": Transition("Denied balance written off", _s(PARTIAL, DENIED), None, _s("", OPEN, UPHELD, APPEALED),
                              {"*": WRITTEN_OFF}),
    "statement_sent": Transition("Patient statement sent", ADJUDICATED | {SELF_PAY}, money=True),
    "patient_payment": Transition("Patient payment posted", None, money=True),
    "financial_assistance": Transition("Financial assistance applied", None, money=True),
}


def _status(account: dict[str, Any]) -> tuple[str, str]:
    return str(account.get("Claim_Status") or ""), str(account.get("Denial_Status") or "")


def _describe(values: frozenset[str] | None) -> str:
    if values is None:
        return "any status"
    named = sorted(value or "(new)" for value in values)
    return " or ".join(named)


def problem(account: dict[str, Any], event: str) -> str:
    """Why the event is not allowed now ('' when it is)."""
    rule = TRANSITIONS.get(event)
    if rule is None:
        return f"Unknown revenue-cycle event '{event}'."
    claim, denial = _status(account)
    account_id = account.get("Account_ID") or account.get("Encounter_ID") or "this account"
    if rule.claim_from is not None and claim not in rule.claim_from:
        return f"Account {account_id} is {claim or 'not opened yet'}: '{rule.label}' is allowed only from {_describe(rule.claim_from)}."
    if rule.denial_from is not None and denial not in rule.denial_from:
        return f"Account {account_id} denial work is {denial or 'not opened'}: '{rule.label}' needs {_describe(rule.denial_from)}."
    return ""


def allowed(account: dict[str, Any], event: str) -> bool:
    return not problem(account, event)


def check(account: dict[str, Any], event: str) -> None:
    reason = problem(account, event)
    if reason:
        raise LifecycleError(reason)


def next_events(account: dict[str, Any]) -> list[str]:
    return [event for event, rule in TRANSITIONS.items() if not rule.money and allowed(account, event)]


def advance(
    account: dict[str, Any],
    event: str,
    *,
    actor: str = "system",
    detail: str = "",
    payload: dict[str, Any] | None = None,
    before: dict[str, Any] | None = None,
    at: datetime | None = None,
    record: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply the event: validate against ``before`` (default: the account itself) and set the new statuses
    on a copy of ``account``. With ``record=True`` the event is appended to the ledger now and the stored
    event is returned; with ``record=False`` the caller saves the account first and then calls
    ``write(row, spec)``, so a failed save never leaves an event for a change that did not happen."""
    origin = before if before is not None else account
    check(origin, event)
    rule = TRANSITIONS[event]
    claim_from, denial_from = _status(origin)
    row = dict(account)
    if rule.claim_to:
        row["Claim_Status"] = rule.claim_to
    claim_to = str(row.get("Claim_Status") or "")
    denial_to = rule.denial_to.get(denial_from, rule.denial_to.get("*", "")) if rule.denial_to else ""
    if denial_to:
        row["Denial_Status"] = denial_to
    denial_to = str(row.get("Denial_Status") or "")
    spec = {"event_type": event, "actor": actor, "label": rule.label, "from_status": claim_from, "to_status": claim_to,
            "from_denial": denial_from, "to_denial": denial_to, "detail": detail, "payload": payload or {}, "at": at}
    if record:
        return row, write(row, spec)
    return row, spec


def write(account: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Append a prepared event (from ``advance(record=False)``) to the account's ledger chain."""
    spec = dict(spec)
    return ledger.append(account, spec.pop("event_type"), **spec)
