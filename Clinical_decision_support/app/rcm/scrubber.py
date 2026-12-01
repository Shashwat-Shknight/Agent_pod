"""Pre-submission claim scrubber: every edit has a stable ID, a severity, an owner and the CARC it prevents.

``scrub()`` takes plain data (the account, its claim lines, the generated 837 claims, the 271 benefits
snapshot and the patient's billing history) and returns findings. An ``error`` blocks submission; an
authorized person may release the claim anyway with a reason, which the ledger records. Severity,
wording and ownership come from the ``claim_edits`` rule pack (section ``scrubber``), so Revenue
Integrity can retune an edit without a release.

Edits run: eligibility (ELIG), demographics (DEMO), provider NPI check digit (PROV), diagnosis presence
and pointer integrity (DX), prior authorization (AUTH), LCD/NCD medical necessity (NEC), MUE units,
duplicates (DUP), timely filing (TF), charge integrity (CHG), place of service (POS), documentation
(DOC), code validity on the date of service (CODE) and CMS bundling (BUN, informational).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Callable

from app.rcm import carc
from app.rcm import engine as rcm
from app.rules import packs

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
ZERO_CHARGE_CODES = {"99024"}  # post-op visit inside a global surgery package: reported at $0 by rule


def edit_catalog() -> dict[str, dict[str, Any]]:
    return dict((packs.load_pack("claim_edits").get("scrubber") or {}).get("edits") or {})


def npi_valid(value: Any) -> bool:
    """10 digits and a valid check digit (Luhn over the prefix 80840 + the first nine digits)."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 10:
        return False
    total = 24  # Luhn sum contributed by the constant prefix 80840
    for index, char in enumerate(reversed(digits[:9])):
        value = int(char)
        if index % 2 == 0:
            value *= 2
            value -= 9 if value > 9 else 0
        total += value
    return (10 - total % 10) % 10 == int(digits[9])


def _code(value: Any) -> str:
    return str(value or "").strip().upper()


def _first(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


class _Findings:
    def __init__(self) -> None:
        self.catalog = edit_catalog()
        self.items: list[dict[str, Any]] = []

    def add(self, edit_id: str, message: str, code: str = "", **extra: Any) -> None:
        meta = self.catalog.get(edit_id) or {}
        severity = str(extra.pop("severity", "") or meta.get("severity") or "warning")
        expected = meta.get("expected_carc", "")
        self.items.append({
            "edit": edit_id,
            "severity": severity,
            "title": meta.get("title", edit_id),
            "message": message,
            "code": code,
            "fix": meta.get("fix", ""),
            "owner": meta.get("owner", ""),
            "root_cause": meta.get("root_cause", ""),
            "expected_carc": expected,
            "expected_carc_text": carc.describe(expected)["text"] if expected else "",
            **extra,
        })


def _claim_header(claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Patient, provider and place of service as the generated claims carry them (first non-empty)."""
    header: dict[str, Any] = {}
    for claim in claims:
        info = claim.get("Patient Information") if isinstance(claim.get("Patient Information"), dict) else {}
        provider = claim.get("Rendering Provider") or claim.get("Provider Information") or {}
        provider = provider if isinstance(provider, dict) else {}
        header.setdefault("patient_name", _first(info.get("Patient Name")))
        header.setdefault("dob", _first(info.get("DOB"), info.get("Date of Birth")))
        header.setdefault("member_id", _first(info.get("Member ID")))
        header.setdefault("payer", _first(info.get("Payer")))
        header["npi"] = header.get("npi") or _first(provider.get("NPI"), info.get("Provider NPI"))
        if claim.get("Claim Type") == "837P":
            header["pos"] = _first(claim.get("Place of Service"))
    return header


def scrub(
    *,
    account: dict[str, Any],
    lines: list[dict[str, Any]],
    claims: list[dict[str, Any]] | None = None,
    benefits: dict[str, Any] | None = None,
    dx_codes: list[str] | None = None,
    history: list[dict[str, Any]] | None = None,
    today: date | None = None,
    code_validator: Callable[[list[str], Any, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run every edit; return {'clean', 'errors', 'warnings', 'findings', ...}."""
    today = today or date.today()
    claims = [claim for claim in claims or [] if isinstance(claim, dict)]
    benefits = benefits or {}
    out = _Findings()
    payer_class = str(benefits.get("payer_class") or rcm.payer_class({"Payer_Name": account.get("Payer"),
                                                                       "Plan_Type": account.get("Plan_Type")}))
    self_pay = payer_class == "Self-pay"
    dx_codes = [_code(code) for code in (dx_codes or []) if _code(code)]
    header = _claim_header(claims)

    # Eligibility & demographics (front-end edits; a 277CA rejects most of these).
    if not self_pay:
        if benefits and benefits.get("eligibility_status") not in (None, "", "Active"):
            out.add("ELIG-001", benefits.get("eligibility_detail") or "Coverage is not active on the date of service.")
        member = _first(header.get("member_id"), benefits.get("member_id"))
        if not member:
            out.add("ELIG-002", "No subscriber/member ID on the claim (loop 2010BA NM109).")
        if not _first(header.get("payer"), benefits.get("payer"), account.get("Payer")):
            out.add("ELIG-003", "No payer on the claim (loop 2010BB).")
    if claims:
        missing = [label for label, value in (("patient name", header.get("patient_name")), ("date of birth", header.get("dob")))
                   if not value]
        if missing:
            out.add("DEMO-001", "Missing " + " and ".join(missing) + ".")
        npi = header.get("npi", "")
        if not npi_valid(npi):
            out.add("PROV-001", f"Rendering NPI '{npi or 'missing'}' fails the NPI check (10 digits with a valid check digit).")
        if any(claim.get("Claim Type") == "837P" for claim in claims) and not header.get("pos"):
            out.add("POS-001", "The 837P has no place of service (CLM05-1).")

    # Diagnoses and pointers.
    if not dx_codes:
        out.add("DX-001", "The claim carries no accepted ICD-10-CM diagnosis (HI segment).")
    on_claim = set(dx_codes)
    for line in lines:
        code = _code(line.get("code"))
        stray = [pointer for pointer in line.get("dx") or [] if _code(pointer) not in on_claim]
        if dx_codes and stray:
            out.add("DX-002", f"{code} points to {', '.join(stray)}, which is not on the claim.", code)

    # Line edits.
    mue = {str(k): v for k, v in (packs.load_pack("claim_edits").get("mue_limits") or {}).items()}
    for line in lines:
        code = _code(line.get("code"))
        if line.get("bundled"):
            out.add("BUN-001", f"{code}: {line['bundled']}", code, rule=line.get("bundle_rule", ""))
            continue
        if line.get("auth_required") and not str(line.get("auth_number") or "").strip():
            out.add("AUTH-001", f"{code} {line.get('description', '')} requires prior authorization; none is on the line.".strip(), code)
        pointers = [_code(item) for item in line.get("dx") or []]
        if not rcm.necessity_supported(code, pointers or dx_codes):
            supports = ", ".join(rcm.necessity_rules().get(code, [])[:8])
            out.add("NEC-001", f"{code}: no linked diagnosis is on the coverage list ({supports}).", code,
                    supporting_prefixes=rcm.necessity_rules().get(code, []))
        limit = mue.get(code)
        units = rcm._number(line.get("units"), 1.0) or 1.0
        if limit is not None and units > float(limit):
            out.add("MUE-001", f"{code}: {units:g} units billed; the MUE allows {limit}.", code)
        if code not in ZERO_CHARGE_CODES and rcm._number(line.get("charge")) <= 0:
            out.add("CHG-001", f"{code} has no charge.", code)

    # Claim totals (837 CLM02 must equal the sum of its service lines).
    for claim in claims:
        charges = [charge for charge in claim.get("Charges") or [] if isinstance(charge, dict)]
        if not charges:
            continue
        line_total = round(sum(rcm._number(charge.get("Charge Amount ($)")) for charge in charges), 2)
        stated = rcm._number(claim.get("Claim Amount") if claim.get("Claim Amount") is not None else claim.get("Total Facility Amount"))
        if abs(line_total - stated) > 0.01:
            out.add("CHG-002", f"{claim.get('Claim ID')}: claim total ${stated:,.2f} but lines sum to ${line_total:,.2f}.")
        documents = (claim.get("Supporting Documents Validation") or {}).get("Results") or []
        for row in documents if isinstance(documents, list) else []:
            status = str((row or {}).get("Status") or "")
            if row and ("missing" in status.lower() or status.lower() in {"not found", "absent"}):
                out.add("DOC-001", f"{row.get('CPT Code', '')}: {row.get('Required Document') or 'supporting document'} not attached.",
                        str(row.get("CPT Code") or ""))

    # Duplicates: same patient, date of service and code already billed on another encounter.
    service_day = rcm.parse_date(account.get("Service_Date"))
    seen = set()
    for row in history or []:
        if str(row.get("Encounter_ID") or "") == str(account.get("Encounter_ID") or ""):
            continue
        if str(row.get("Patient_ID") or "") != str(account.get("Patient_ID") or ""):
            continue
        if rcm.parse_date(row.get("Service_Date")) != service_day or service_day is None:
            continue
        if str(row.get("Claim_Status") or "").lower() not in {"paid", "submitted", "accepted", "pending", "partially denied"}:
            continue
        seen.add(_code(row.get("CPT_HCPCS")))
    for line in lines:
        code = _code(line.get("code"))
        if code in seen and not line.get("bundled"):
            out.add("DUP-001", f"{code} on {service_day:%d %b %Y} is already billed on another claim for this patient.", code)

    # Timely filing.
    if service_day and not self_pay and str(account.get("Claim_Status") or "") in {"", "Draft", "Ready to submit", "Rejected"}:
        limit_days = carc.timely_filing_days(payer_class)
        elapsed = (today - service_day).days
        if limit_days and elapsed > limit_days:
            out.add("TF-001", f"{elapsed} days since the date of service; {payer_class} allows {limit_days}.")
        elif limit_days and elapsed > limit_days * float(carc.pack().get("timely_filing_warning_share", 0.8)):
            out.add("TF-002", f"{limit_days - elapsed} days left of the {limit_days}-day {payer_class} filing limit.")

    # Official code sets in force on the date of service (optional, injected).
    if code_validator is not None:
        try:
            results = code_validator(dx_codes, account.get("Service_Date"), "ICD") + code_validator(
                [_code(line.get("code")) for line in lines if not line.get("bundled")], account.get("Service_Date"), "CPT")
        except Exception as error:  # noqa: BLE001 - a lookup outage is reported, never passed silently
            out.add("CODE-001", f"Official code-set check unavailable: {error}", severity="warning")
            results = []
        for result in results:
            if result.get("system") != "CPT" and not result.get("ok", True):
                replacements = ", ".join(item.get("code", "") for item in (result.get("replacements") or [])[:3])
                out.add("CODE-001", f"{result.get('code')}: {result.get('message', 'not valid')}" + (f" Use {replacements}." if replacements else ""),
                        str(result.get("code") or ""))

    findings = sorted(out.items, key=lambda item: (SEVERITY_ORDER.get(item["severity"], 3), item["edit"], item["code"]))
    errors = [item for item in findings if item["severity"] == "error"]
    warnings = [item for item in findings if item["severity"] == "warning"]
    return {
        "account_id": str(account.get("Account_ID") or account.get("Encounter_ID") or ""),
        "clean": not errors,
        "errors": len(errors),
        "warnings": len(warnings),
        "findings": findings,
        "blocking": [item["edit"] for item in errors],
        "score": max(0, 100 - 25 * len(errors) - 5 * len(warnings)),
        "payer_class": payer_class,
        "pack_version": packs.load_pack("claim_edits")["version"],
        "checked_on": today.isoformat(),
    }
