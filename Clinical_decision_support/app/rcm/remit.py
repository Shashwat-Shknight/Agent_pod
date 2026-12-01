"""ERA posting and payment integrity: post from the payer's 835, then check it against the contract.

    expected  = what the contract and the member's benefits say the payer owes (our own adjudication)
    actual    = what the payer decided (the gateway: a clearinghouse in production, the simulator here)
    835       = the payer's decision as an X12 document (built by the simulator, received in production)
    posted    = what the account records, read only from the parsed 835
    variances = posted vs expected, line by line: a payment below contract is an underpayment to recover

Denied lines are not variances: they go to the denial queue with their CARC.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from app.rcm import carc, x12
from app.rcm import engine as rcm
from app.rcm.gateway import get_gateway

TOTAL_KEYS = ("charge", "allowed", "contractual", "denied", "copay", "deductible", "coinsurance", "patient", "payer",
              "secondary", "bundled")


def to_claim_lines(lines: list[dict[str, Any]]) -> list[rcm.ClaimLine]:
    return [rcm.ClaimLine(str(line["code"]), str(line.get("description") or ""), rcm._number(line.get("charge")),
                          tuple(line.get("dx") or ()), bool(line.get("auth_required")), str(line.get("auth_number") or ""),
                          rcm._number(line.get("units"), 1.0) or 1.0, str(line.get("bundled") or ""), line.get("allowed_override"),
                          package=str(line.get("package") or ""))
            for line in lines]


def post_from_era(primary: dict[str, Any], secondary: dict[str, Any] | None = None, *,
                  reference: dict[str, Any] | None = None, benefits: dict[str, Any] | None = None) -> dict[str, Any]:
    """Adjudication-shaped postings built from parsed 835s. ``reference`` only supplies what an 835 does
    not carry (description, diagnosis pointers, authorization number, bundling reason)."""
    ref = {str(line.get("code")).upper(): line for line in (reference or {}).get("lines") or []}
    second = {str(svc["code"]).upper(): svc for claim in (secondary or {}).get("claims") or [] for svc in claim["lines"]}
    lines = []
    for claim in primary.get("claims") or []:
        for svc in claim["lines"]:
            code = str(svc["code"]).upper()
            amounts: dict[str, float] = defaultdict(float)
            codes = []
            for adj in svc["adjustments"]:
                key = carc.normalize(adj["code"])
                codes.append(key)
                if key == "CO-45":
                    amounts["contractual"] += adj["amount"]
                elif key == "CO-97":
                    amounts["bundled"] += adj["amount"]
                elif key == "PR-1":
                    amounts["deductible"] += adj["amount"]
                elif key == "PR-2":
                    amounts["coinsurance"] += adj["amount"]
                elif key == "PR-3":
                    amounts["copay"] += adj["amount"]
                elif adj["group"] == "PR":
                    amounts["coinsurance"] += adj["amount"]
                elif carc.is_denial(key):
                    amounts["denied"] += adj["amount"]
                else:
                    amounts["contractual"] += adj["amount"]
            charge, paid = svc["charge"], svc["paid"]
            allowed = svc["allowed"] if svc["allowed"] is not None else max(
                0.0, charge - amounts["contractual"] - amounts["bundled"] - amounts["denied"])
            source = ref.get(code, {})
            patient = amounts["copay"] + amounts["deductible"] + amounts["coinsurance"]
            row = {
                "code": code, "description": source.get("description", ""), "kind": source.get("kind", ""),
                "charge": rcm.money(charge), "allowed": rcm.money(0.0 if amounts["denied"] or amounts["bundled"] else allowed),
                "contractual": rcm.money(amounts["contractual"] + amounts["bundled"]), "denied": rcm.money(amounts["denied"]),
                "copay": rcm.money(amounts["copay"]), "deductible": rcm.money(amounts["deductible"]),
                "coinsurance": rcm.money(amounts["coinsurance"]), "patient": rcm.money(patient), "payer": rcm.money(paid),
                "secondary": 0.0, "bundled": rcm.money(amounts["bundled"]), "bundle_reason": source.get("bundle_reason", ""),
                "carc": codes, "dx": list(source.get("dx") or []), "auth_number": source.get("auth_number", ""),
                "remarks": list(svc.get("remarks") or []), "payer_claim_number": claim.get("payer_claim_number", ""),
                "claim_id": claim.get("claim_id", ""),
            }
            other = second.get(code)
            if other is not None and not row["denied"]:
                remaining = sum(adj["amount"] for adj in other["adjustments"] if adj["group"] == "PR")
                row["secondary"] = rcm.money(other["paid"])
                row["patient"] = rcm.money(remaining)
                if other["paid"] > 0:
                    row["carc"] = row["carc"] + ["OA-23"]
            lines.append(row)
    totals = {key: rcm.money(sum(line[key] for line in lines)) for key in TOTAL_KEYS}
    benefits = benefits or {}
    out = {
        "lines": lines,
        "totals": totals,
        "denied_lines": [line for line in lines if line["denied"]],
        "status": rcm.claim_status_from(lines),
        "remaining_deductible_after": rcm.money(max(0.0, rcm._number(benefits.get("remaining_deductible")) - totals["deductible"])),
        "oop_remaining_after": None if benefits.get("oop_remaining") is None else rcm.money(
            max(0.0, rcm._number(benefits.get("oop_remaining")) - sum(l["copay"] + l["deductible"] + l["coinsurance"] for l in lines))),
        "trace": primary.get("trace", ""),
        "payment_date": primary.get("payment_date", ""),
        "payer": primary.get("payer", ""),
    }
    if secondary:
        out["totals"]["primary_patient"] = rcm.money(sum(l["copay"] + l["deductible"] + l["coinsurance"] for l in lines))
        out["secondary_payer"] = secondary.get("payer", "")
        out["secondary_trace"] = secondary.get("trace", "")
    return out


def variances(expected: dict[str, Any], posted: dict[str, Any], *, primary_payer: str = "", secondary_payer: str = "") -> list[dict[str, Any]]:
    """Lines paid differently from the contract (beyond the rule-pack tolerance).

    The allowed amount is the contract: an allowed amount below contract shorts the hospital even when
    the payer's check is unchanged (the shortfall lands in the patient's deductible). A matching allowed
    amount with a different payment is a cost-share variance (the payer applied benefits differently).
    """
    tolerance = carc.pack().get("variance_tolerance") or {"amount": 1.0, "percent": 0.02}

    def material(diff: float, base: float) -> bool:
        return abs(diff) > max(float(tolerance.get("amount", 1.0)), float(tolerance.get("percent", 0.02)) * abs(base))

    got = {str(line["code"]).upper(): line for line in posted.get("lines") or []}
    found = []
    for line in expected.get("lines") or []:
        code = str(line["code"]).upper()
        actual = got.get(code)
        if actual is None or line.get("denied") or actual.get("denied") or line.get("bundle_reason"):
            continue
        want_allowed, paid_allowed = rcm._number(line.get("allowed")), rcm._number(actual.get("allowed"))
        want_paid = rcm._number(line.get("payer")) + rcm._number(line.get("secondary"))
        paid = rcm._number(actual.get("payer")) + rcm._number(actual.get("secondary"))
        allowed_diff, paid_diff = rcm.money(paid_allowed - want_allowed), rcm.money(paid - want_paid)
        if material(allowed_diff, want_allowed):
            kind = "Underpayment" if allowed_diff < 0 else "Overpayment"
            variance = allowed_diff
        elif material(paid_diff, want_paid):
            kind, variance = "Cost-share variance", paid_diff
        else:
            continue
        found.append({
            "code": code, "description": line.get("description", ""), "payer": primary_payer, "secondary_payer": secondary_payer,
            "expected_allowed": rcm.money(want_allowed), "paid_allowed": rcm.money(paid_allowed),
            "expected_paid": rcm.money(want_paid), "paid": rcm.money(paid), "payer_shortfall": paid_diff,
            "patient_shift": rcm.money(rcm._number(actual.get("patient")) - rcm._number(line.get("patient"))),
            "variance": variance, "kind": kind,
            "action": {"Underpayment": "Dispute with the payer: allowed amount is below the contracted rate (reconsideration citing the contract)",
                       "Overpayment": "Overpayment: refund the payer within 60 days of identifying it",
                       "Cost-share variance": "Review benefits applied (deductible, coinsurance, copay) and ask the payer to reprocess"}[kind],
            "adjustments": actual.get("carc") or [],
        })
    return found


def coordinate(adjudication: dict[str, Any], secondary_benefits: dict[str, Any] | None) -> dict[str, Any]:
    return rcm.coordinate_benefits(adjudication, secondary_benefits) if secondary_benefits else adjudication


def run(
    lines: list[dict[str, Any]],
    benefits: dict[str, Any],
    *,
    primary_dx: str = "",
    secondary_benefits: dict[str, Any] | None = None,
    claims: list[dict[str, Any]] | None = None,
    account: dict[str, Any] | None = None,
    gateway: Any = None,
    payee_npi: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Full remittance cycle for one encounter: expected, payer decision, 835(s), parse, post, variances."""
    gateway = gateway or get_gateway()
    claim_lines = to_claim_lines(lines)
    expected = coordinate(rcm.adjudicate(claim_lines, benefits, primary_dx=primary_dx), secondary_benefits)
    actual = coordinate(gateway.remittance(claim_lines, benefits, primary_dx=primary_dx), secondary_benefits)
    now = now or datetime.now()
    primary_text = x12.build_835(actual, claims=claims, account=account, payer_name=benefits.get("payer") or "PAYER",
                                 payer_class=benefits.get("payer_class", "Commercial"), member_id=benefits.get("member_id", ""),
                                 payee_npi=payee_npi, now=now)
    secondary_text = ""
    if actual.get("secondary_payer"):
        secondary_text = x12.build_835(actual, claims=claims, account=account, payer_name=actual["secondary_payer"],
                                       payer_class=actual.get("secondary_class", "Commercial"),
                                       member_id=actual.get("secondary_member_id", ""), payee_npi=payee_npi, secondary=True, now=now)
    parsed_primary = x12.parse_835(primary_text)
    parsed_secondary = x12.parse_835(secondary_text) if secondary_text else None
    posted = post_from_era(parsed_primary, parsed_secondary, reference=actual, benefits=benefits)
    found = variances(expected, posted, primary_payer=benefits.get("payer", ""), secondary_payer=actual.get("secondary_payer", ""))
    problems = parsed_primary["problems"] + (parsed_secondary["problems"] if parsed_secondary else [])
    return {
        "expected": expected,
        "actual": actual,
        "posted": posted,
        "variances": found,
        "underpaid": rcm.money(-sum(item["variance"] for item in found if item["kind"] == "Underpayment")),
        "payer_shortfall": rcm.money(-sum(item["payer_shortfall"] for item in found if item["payer_shortfall"] < 0)),
        "era": {"primary": primary_text, "secondary": secondary_text},
        "parsed": {"primary": parsed_primary, "secondary": parsed_secondary},
        "balanced": not problems,
        "problems": problems,
        "simulation": actual.get("simulation") or {"mode": getattr(gateway, "mode", "contract")},
    }
