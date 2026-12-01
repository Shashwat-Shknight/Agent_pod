"""Explainable denial-risk model: how likely is this claim to come back with a denial, and why.

For each service line the log-odds of a denial are the sum of three readable parts:

    payer-class baseline    initial denial rate for the payer class (rule pack prior)
    + scrubber findings     an open error is near-certain to deny; a warning raises the odds
    + learned history       this payer's denial rate for this service in our own remittances
                            (empirical Bayes: the prior counts as ``history_strength`` claims, so
                            three denials out of three moves the estimate, one out of one barely does)

The claim's risk is the chance that at least one line denies. Every factor is reported with its
effect, so a biller sees why a claim is high risk and what to fix; nothing is a black box.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from app.rcm import carc
from app.rcm import engine as rcm


def _model() -> dict[str, Any]:
    return carc.pack().get("risk_model") or {}


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def baseline(payer_class: str) -> float:
    rates = _model().get("baseline_denial_rate") or {}
    return float(rates.get(payer_class, rates.get("Commercial", 0.1)))


def band(probability: float) -> str:
    for item in _model().get("bands") or [{"label": "Low", "max": 0.15}, {"label": "Medium", "max": 0.4}, {"label": "High", "max": 1.0}]:
        if probability <= float(item["max"]):
            return item["label"]
    return "High"


def outcomes_from(billing_rows: list[dict[str, Any]] | None = None, events: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Line outcomes (payer, code, denied) from remittance history: the chart's Billing_Claims rows and
    the ledger's posted 835s. Unadjudicated lines (submitted, pending) teach nothing and are skipped."""
    out = []
    seen = set()
    for event in events or []:
        if not str(event.get("type") or "").startswith("remit_"):
            continue
        payload = event.get("payload") or {}
        for line in payload.get("lines") or []:
            key = (event.get("account_id"), line.get("code"), event.get("seq"))
            seen.add((str(event.get("account_id")), str(line.get("code"))))
            out.append({"payer": str(payload.get("payer") or ""), "code": str(line.get("code") or ""),
                        "denied": bool(line.get("denied")), "source": "ledger", "key": key})
    for row in billing_rows or []:
        status = str(row.get("Claim_Status") or "").lower()
        if status not in {"paid", "denied"}:
            continue
        if (str(row.get("Encounter_ID") or ""), str(row.get("CPT_HCPCS") or "")) in seen:
            continue  # already counted from the ledger
        codes = str(row.get("Adjustment_Codes") or "")
        out.append({"payer": str(row.get("Payer") or ""), "code": str(row.get("CPT_HCPCS") or ""),
                    "denied": status == "denied" or bool(carc.denial_codes(codes)), "source": "chart"})
    return out


def _learned(outcomes: list[dict[str, Any]], payer: str, p0: float) -> tuple[dict[str, tuple[int, int]], tuple[int, int]]:
    by_code: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    overall = [0, 0]
    target = payer.strip().lower()
    for item in outcomes:
        if str(item.get("payer") or "").strip().lower() != target:
            continue
        cell = by_code[str(item.get("code") or "").upper()]
        cell[0] += 1
        cell[1] += int(bool(item.get("denied")))
        overall[0] += 1
        overall[1] += int(bool(item.get("denied")))
    return {code: (n, d) for code, (n, d) in by_code.items()}, (overall[0], overall[1])


def _shrunk(n: int, denied: int, p0: float, strength: float) -> float:
    return (denied + strength * p0) / (n + strength)


def score(
    *,
    lines: list[dict[str, Any]],
    findings: list[dict[str, Any]] | None = None,
    payer_class: str = "Commercial",
    payer: str = "",
    outcomes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Claim and line denial risk with the factors behind it."""
    findings = findings or []
    if payer_class == "Self-pay":
        return {"probability": 0.0, "band": "None", "expected_denied": 0.0, "lines": [], "factors": [],
                "summary": "Self-pay: there is no payer to deny the claim."}
    model = _model()
    weights = model.get("edit_weights") or {"error": 4.0, "warning": 0.8, "info": 0.0}
    strength = float(model.get("history_strength", 20))
    claim_p0 = baseline(payer_class)
    payable = max(1, sum(1 for line in lines if not line.get("bundled")))
    # The baseline is a per-claim initial denial rate: spread it over the payable lines so a clean claim
    # carries exactly the payer-class risk whatever its line count.
    p0 = 1 - (1 - claim_p0) ** (1 / payable)
    learned, (payer_n, payer_denied) = _learned(outcomes or [], payer, p0)
    payer_rate = _shrunk(payer_n, payer_denied, p0, strength) if payer_n else p0
    claim_level = [item for item in findings if not item.get("code") and item.get("severity") in {"error", "warning"}]
    out_lines = []
    survive = 1.0
    expected_denied = 0.0
    for line in lines:
        code = str(line.get("code") or "").upper()
        charge = rcm._number(line.get("charge"))
        if line.get("bundled"):
            out_lines.append({"code": code, "probability": 0.0, "factors": [("Bundled by rule (paid inside another service)", 0.0)]})
            continue
        factors: list[tuple[str, float]] = [(f"{payer_class} baseline {claim_p0:.0%} per claim", 0.0)]
        logit = _logit(p0)
        if payer_n:
            shift = _logit(payer_rate) - _logit(p0)
            if abs(shift) > 0.01:
                factors.append((f"{payer or 'Payer'} history: {payer_denied}/{payer_n} lines denied", shift))
                logit += shift
        n, denied = learned.get(code, (0, 0))
        if n:
            rate = _shrunk(n, denied, payer_rate, strength)
            shift = _logit(rate) - _logit(payer_rate)
            if abs(shift) > 0.01:
                factors.append((f"{code} with this payer: {denied}/{n} denied", shift))
                logit += shift
        for item in [f for f in findings if str(f.get("code") or "").upper() == code] + claim_level:
            weight = float(weights.get(item.get("severity"), 0.0))
            if weight:
                factors.append((f"{item['edit']} {item['title']}" + (f" (expected {item['expected_carc']})" if item.get("expected_carc") else ""),
                                weight))
                logit += weight
        probability = _sigmoid(logit)
        survive *= 1 - probability
        expected_denied += probability * charge
        out_lines.append({"code": code, "charge": charge, "probability": round(probability, 4),
                          "factors": [(label, round(effect, 2)) for label, effect in factors]})
    probability = 1 - survive if out_lines else 0.0
    ranked: dict[str, float] = defaultdict(float)
    for line in out_lines:
        for label, effect in line["factors"]:
            if effect:
                ranked[label] = max(ranked[label], effect) if effect > 0 else min(ranked[label], effect)
    factors = sorted(({"factor": label, "log_odds": round(effect, 2),
                       "effect": "raises risk" if effect > 0 else "lowers risk"} for label, effect in ranked.items()),
                     key=lambda item: -abs(item["log_odds"]))
    result_band = band(probability)
    top = factors[0]["factor"] if factors else f"{payer_class} baseline {claim_p0:.0%}"
    return {
        "probability": round(probability, 4),
        "band": result_band,
        "expected_denied": round(expected_denied, 2),
        "lines": out_lines,
        "factors": factors,
        "baseline": claim_p0,
        "history_lines": payer_n,
        "summary": f"{result_band} risk ({probability:.0%}) · main driver: {top}",
    }
