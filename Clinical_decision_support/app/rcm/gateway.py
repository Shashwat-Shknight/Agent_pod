"""Payer connectivity behind one interface: eligibility (270/271), prior auth (278), claim acknowledgement
(837 -> 277CA) and remittance (835).

The demo runs on ``SimulatedPayerGateway``: deterministic, explainable responses built from the rule packs,
the chargemaster contracts and the member's benefits. A production deployment implements the same four
methods against a clearinghouse (Availity, Change Healthcare / Optum, Waystar...) and selects it with
``PAYER_GATEWAY=<name>`` in .env - no screen or workflow code changes.
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime
from typing import Any, Protocol

from app.rcm import engine as rcm

SIMULATION_MODES = ("contract", "realistic")
# 277CA entity identifier codes for the front-end problems a clearinghouse rejects on.
REJECTION_ENTITY = {"subscriber/member ID": "IL", "payer": "PR", "diagnosis code": "85", "rendering provider NPI": "82"}


class PayerGateway(Protocol):
    name: str

    def eligibility(self, coverage: dict[str, Any] | None, service_date: date, **accumulators: Any) -> dict[str, Any]: ...

    def prior_authorization(self, request: dict[str, Any]) -> dict[str, Any]: ...

    def acknowledge(self, claim: dict[str, Any]) -> tuple[bool, list[str]]: ...

    def remittance(self, lines: list[rcm.ClaimLine], benefits: dict[str, Any], primary_dx: str = "") -> dict[str, Any]: ...


def simulation_mode(mode: str | None = None) -> str:
    """'contract' (pays exactly per contract) or 'realistic' (adds underpayments): env, then rule pack."""
    from app.rcm import carc

    value = (mode or os.getenv("PAYER_SIMULATION") or (carc.pack().get("payer_simulation") or {}).get("default_mode")
             or "contract").strip().lower()
    return value if value in SIMULATION_MODES else "contract"


def _share(seed: str) -> float:
    return int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF


class SimulatedPayerGateway:
    """Rule-driven stand-in for a clearinghouse. Every response says it is simulated.

    ``mode='contract'`` pays every line exactly per contract. ``mode='realistic'`` behaves like a real
    payer on a stale fee schedule: a deterministic share of services (the same ones every time for a
    payer) is allowed below contract, so payment-variance detection has something to find.
    """

    name = "simulated"
    label = "Simulated payer (rule packs + chargemaster contracts)"

    def __init__(self, mode: str | None = None):
        self.mode = simulation_mode(mode)

    def eligibility(self, coverage, service_date, prior_liability=0.0, accumulators=None):
        return rcm.plan_benefits(coverage, service_date, prior_liability=prior_liability, accumulators=accumulators)

    def prior_authorization(self, request):
        from frontend import prior_auth as pa  # the ePA (278) rules live with the order workflow

        return pa.submit(request)

    def acknowledge(self, claim):
        """277CA front-end edits: no subscriber, payer or diagnosis, or an NPI that fails its check digit."""
        from app.rcm.scrubber import npi_valid

        info = claim.get("Patient Information") or {}
        provider = claim.get("Rendering Provider") or claim.get("Provider Information") or {}
        npi = (provider.get("NPI") if isinstance(provider, dict) else "") or info.get("Provider NPI")
        problems = [label for label, value in (("subscriber/member ID", info.get("Member ID")), ("payer", info.get("Payer")),
                                               ("diagnosis code", claim.get("ICD-10 Codes"))) if not value]
        if npi and not npi_valid(npi):
            problems.append("rendering provider NPI")
        return not problems, problems

    def remittance(self, lines, benefits, primary_dx=""):
        if self.mode != "realistic":
            return rcm.adjudicate(lines, benefits, primary_dx=primary_dx)
        from app.rcm import carc

        settings = (carc.pack().get("payer_simulation") or {}).get("realistic") or {}
        share = float(settings.get("underpayment_share", 0.34))
        factor = float(settings.get("underpayment_factor", 0.9))
        payer = str(benefits.get("payer") or "")
        rate = float(benefits.get("allowed_rate") or 1.0)
        by_cpt = dict(benefits.get("allowed_rates_by_cpt") or {})
        underpaid = sorted({str(line.code).strip().upper() for line in lines
                            if not line.bundled and line.allowed_override is None and _share(f"{payer}|{line.code}") < share})
        for code in underpaid:
            by_cpt[code] = round(float(by_cpt.get(code, rate)) * factor, 4)
        result = rcm.adjudicate(lines, {**benefits, "allowed_rates_by_cpt": by_cpt}, primary_dx=primary_dx)
        result["simulation"] = {"mode": "realistic", "underpaid_codes": underpaid,
                                "reason": settings.get("underpayment_reason", "allowed below contract"), "factor": factor}
        return result


_GATEWAYS = {"simulated": SimulatedPayerGateway}


def get_gateway(mode: str | None = None) -> SimulatedPayerGateway:
    name = os.getenv("PAYER_GATEWAY", "simulated").strip().lower() or "simulated"
    if name not in _GATEWAYS:
        raise RuntimeError(
            f"PAYER_GATEWAY={name!r} has no connector in this build. Available: {', '.join(sorted(_GATEWAYS))}. "
            "Implement the PayerGateway methods for your clearinghouse and register it in app/rcm/gateway.py."
        )
    return _GATEWAYS[name](mode)


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")
