"""RCM API (/rcm/*): the revenue-cycle domain service over HTTP, for the React client and integrations.

Read endpoints work on the EHR store and the RCM ledger directly; the scrubber, risk model, X12 parsers
and the appeals agent take plain JSON, so an external system can call them without the Streamlit app.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Body, HTTPException

from app.rcm import analytics, appeals, bundling, carc, ledger, pricing, risk, scrubber, worklist, x12
from app.rcm import engine as rcm
from app.rules import packs

router = APIRouter(prefix="/rcm", tags=["rcm"])
PACKS = ("rcm_policy", "claim_edits", "bundling", "rcm_denials", "prior_auth", "billing_packages")


def _sheet(name: str) -> list[dict[str, Any]]:
    from app.services.ehr_json_service import list_sheet

    return [row for row in list_sheet(name).get("records", []) if isinstance(row, dict)]


def _accounts(include_history: bool = True, today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    accounts = [rcm.refresh_account(row, today) for row in _sheet("Patient_Balance")]
    if include_history:
        known = {row.get("Encounter_ID") for row in accounts}
        patients = {str(row.get("Patient_ID")): row for row in _sheet("Patient_Master")}
        accounts += [row for row in rcm.accounts_from_chart_claims(_sheet("Billing_Claims"), patients, today)
                     if row.get("Encounter_ID") not in known]
    return accounts


def _events() -> list[dict[str, Any]]:
    try:
        return ledger.events()
    except Exception as error:  # noqa: BLE001 - surfaced as a 503 with the reason
        raise HTTPException(status_code=503, detail=f"RCM ledger unavailable: {error}") from error


def _date(value: Any) -> date | None:
    return rcm.parse_date(value) if value else None


@router.get("/health")
def rcm_health():
    """Rule-pack versions in force and the ledger's integrity."""
    check = ledger.verify(_events())
    return {"packs": {name: packs.load_pack(name)["version"] for name in PACKS}, "ledger": check}


@router.get("/catalog/carc")
def carc_catalog():
    return {"version": carc.pack()["version"], "codes": carc.catalog(), "root_causes": carc.pack().get("root_causes") or {}}


@router.get("/catalog/edits")
def edit_catalog():
    return {"version": packs.load_pack("claim_edits")["version"], "edits": scrubber.edit_catalog()}


@router.post("/scrub")
def scrub_claim(payload: dict[str, Any] = Body(...)):
    """Scrub a claim and score its denial risk. Body: account, lines, claims?, benefits?, dx_codes?, history?, today?"""
    if not isinstance(payload.get("lines"), list):
        raise HTTPException(status_code=422, detail="'lines' must be a list of claim lines (code, charge, dx, ...).")
    account = payload.get("account") or {}
    benefits = payload.get("benefits") or {}
    result = scrubber.scrub(account=account, lines=payload["lines"], claims=payload.get("claims") or [], benefits=benefits,
                            dx_codes=payload.get("dx_codes") or [], history=payload.get("history") or [], today=_date(payload.get("today")))
    outcomes = risk.outcomes_from(_sheet("Billing_Claims"), _events())
    result["risk"] = risk.score(lines=payload["lines"], findings=result["findings"],
                                payer_class=benefits.get("payer_class") or result["payer_class"],
                                payer=benefits.get("payer") or account.get("Payer") or "", outcomes=outcomes)
    return result


@router.post("/x12/835/parse")
def parse_835(payload: dict[str, Any] = Body(...)):
    """Parse an X12 835 remittance and check that it balances."""
    text = str(payload.get("text") or "")
    if "CLP" not in text:
        raise HTTPException(status_code=422, detail="'text' must be an X12 835 document.")
    return x12.parse_835(text)


@router.post("/x12/277ca/parse")
def parse_277ca(payload: dict[str, Any] = Body(...)):
    text = str(payload.get("text") or "")
    if "STC" not in text:
        raise HTTPException(status_code=422, detail="'text' must be an X12 277CA document.")
    return x12.parse_277ca(text)


@router.get("/ledger")
def ledger_summary():
    return ledger.verify(_events())


@router.get("/ledger/{account_id}")
def account_ledger(account_id: str):
    events = [event for event in _events() if str(event.get("account_id")) == account_id]
    if not events:
        raise HTTPException(status_code=404, detail=f"No ledger events for account {account_id}.")
    return {"account_id": account_id, "verification": ledger.verify(events), "events": events}


@router.get("/kpis")
def rcm_kpis(include_history: bool = True):
    """HFMA MAP Key KPIs over the patient accounts and the ledger."""
    metrics = analytics.kpis(_accounts(include_history), _events())
    return {"kpis": metrics, "definitions": analytics.KPI_DEFINITIONS}


@router.get("/worklist")
def rcm_worklist(include_history: bool = True):
    """The prioritized work queue across holds, rejections, denials, underpayments and patient balances."""
    items = worklist.build(_accounts(include_history), _events())
    return {"summary": worklist.summary(items), "items": items}


@router.get("/denials/analytics")
def denial_analytics():
    rows = analytics.denial_lines(_events(), _accounts(False))
    return {key: analytics.breakdown(rows, key) for key in ("root_cause", "payer", "cpt")} | {"lines": len(rows)}


@router.post("/appeals/draft")
def draft_appeal(payload: dict[str, Any] = Body(...)):
    """Fact sheet + AI appeal letter (fact-checked; template fallback). Body: account, denied_lines, record?,
    member_id?, auth_number?, supporting_dx?, payer_class?"""
    account = payload.get("account") or {}
    if not account or not isinstance(payload.get("denied_lines"), list):
        raise HTTPException(status_code=422, detail="'account' and 'denied_lines' are required.")
    facts = appeals.fact_sheet(account=account, denied_lines=payload["denied_lines"], record=payload.get("record") or {},
                               member_id=str(payload.get("member_id") or ""), auth_number=str(payload.get("auth_number") or ""),
                               supporting_dx=str(payload.get("supporting_dx") or ""), payer_class=str(payload.get("payer_class") or ""))
    return appeals.draft(facts, payer=str(account.get("Payer") or ""))


@router.post("/appeals/guard")
def guard_appeal(payload: dict[str, Any] = Body(...)):
    """Check any letter (e.g. after a biller edits it) against its fact sheet."""
    return appeals.guard(str(payload.get("letter") or ""), list(payload.get("facts") or []))


def _charge_item(code: str, setting: str) -> dict[str, Any] | None:
    try:
        from frontend.chargemaster import charge_sheet_item  # pricing port: the hospital charge sheet

        return charge_sheet_item(code, setting)
    except Exception:  # noqa: BLE001 - callers may send their own charges
        return None


@router.get("/catalog/packages")
def package_catalog():
    """Hospital packages (contents, published price, item-by-item reference price), payer package rates and the
    compliance rules of the billing_packages pack."""
    cfg = pricing.pack()
    return {"version": cfg["version"], "packages": pricing.catalog(lambda code: _charge_item(code, "OPD")),
            "rules": cfg.get("rules") or {}, "payer_classes": cfg.get("payer_classes") or {}}


@router.post("/pricing/compare")
def compare_pricing(payload: dict[str, Any] = Body(...)):
    """Item-by-item vs package pricing and the lowest compliant option, with payer evidence.

    Body: lines [{code, charge?, description?, dx?, units?}] (charges default to the 2026 charge sheet), coverage? (an
    Insurance row: Payer_Name, Plan_Type, Annual_Deductible_USD, Copay_USD, ...) or benefits? (a 271 snapshot), dx_codes?,
    service_date?, setting? (OPD/IPD), age?, fap_eligible?, package_history? [{package, date}], apply_bundling? (default true).
    No coverage and no benefits means a self-pay patient."""
    rows = payload.get("lines")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=422, detail="'lines' must be a non-empty list of services ({code, charge?}).")
    setting = str(payload.get("setting") or "OPD").upper()
    served = _date(payload.get("service_date")) or date.today()
    dx_codes = [str(code).strip().upper() for code in payload.get("dx_codes") or [] if str(code).strip()]
    lines = []
    for row in rows:
        code = str((row or {}).get("code") or "").strip().upper()
        item = _charge_item(code, setting) or {}
        charge = rcm._number((row or {}).get("charge")) or float(item.get("price_2026") or 0)
        if not code or charge <= 0:
            raise HTTPException(status_code=422, detail=f"No charge for '{code}': send 'charge' or use a code on the 2026 charge sheet.")
        lines.append({"code": code, "description": str(row.get("description") or item.get("description") or code), "charge": charge,
                      "units": row.get("units") or 1, "dx": list(row.get("dx") or dx_codes)[:4], "auth_required": False,
                      "auth_number": str(row.get("auth_number") or "")})
    benefits = payload.get("benefits") or rcm.plan_benefits(payload.get("coverage") or None, served)
    if payload.get("apply_bundling", True):
        lines = bundling.evaluate(lines, service_date=served, encounter_type=setting, payer_class=benefits.get("payer_class", "Self-pay"),
                                  payer_name=str(benefits.get("payer") or ""), dx_codes=dx_codes)["lines"]
    try:
        events = ledger.events()
    except Exception:  # noqa: BLE001 - pricing still works on the contract alone
        events = []
    return pricing.compare(lines, benefits=benefits, service_date=served, setting=setting, age=payload.get("age"),
                           primary_dx=dx_codes[0] if dx_codes else "", fap_eligible=bool(payload.get("fap_eligible")),
                           package_history=payload.get("package_history") or [],
                           remittances=pricing.remittance_lines(_sheet("Billing_Claims"), events))


@router.post("/pricing/explain")
def explain_pricing(payload: dict[str, Any] = Body(...)):
    """A patient-friendly explanation of a /pricing/compare result: AI draft that passed the fact guard, else the template.
    Body: result, option? (defaults to the recommended option)."""
    result = payload.get("result")
    if not isinstance(result, dict) or not result.get("options"):
        raise HTTPException(status_code=422, detail="'result' must be a /rcm/pricing/compare response.")
    return pricing.explain(result, payload.get("option"))
