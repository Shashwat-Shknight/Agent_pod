"""X12 5010 payer responses: 277CA claim acknowledgment (005010X214) and 835 remittance (005010X221A1).

The simulated payer *builds* these documents; posting *parses* them. Because the posting code reads
only the document, the same code posts a real clearinghouse ERA. Every 835 is checked for balance:
each service line's charge minus payment must equal its adjustments, each claim must balance, and
the BPR payment must equal the sum of the claim payments.

Test-indicator 'T' interchanges; the identifiers (payer ID, TIN, bank routing) are synthetic.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from app.rcm import carc
from app.rcm import engine as rcm

SEGMENT, ELEMENT, COMPONENT = "~", "*", ":"
FILING_INDICATOR = {"Commercial": "CI", "Medicare": "MB", "Medicare Advantage": "16", "Medicaid": "MC", "TRICARE": "CH",
                    "Workers' Compensation": "WC", "Medicare Supplement": "CI"}
CLP_STATUS = {"1": "Processed as primary", "2": "Processed as secondary", "3": "Processed as tertiary", "4": "Denied",
              "19": "Processed as primary, forwarded", "22": "Reversal of previous payment"}


def _clean(value: Any) -> str:
    return re.sub(r"[*~:^]", " ", str(value or "")).strip()


def _amount(value: Any) -> str:
    return f"{rcm.money(rcm._number(value)):.2f}"


def _d8(value: Any) -> str:
    day = rcm.parse_date(value) if not isinstance(value, (date, datetime)) else (value.date() if isinstance(value, datetime) else value)
    return f"{day:%Y%m%d}" if day else ""


def _seg(*elements: Any) -> str:
    return ELEMENT.join("" if item is None else str(item) for item in elements) + SEGMENT


def _envelope_open(sender: str, receiver: str, now: datetime, control: int, functional: str, version: str) -> list[str]:
    return [
        _seg("ISA", "00", " " * 10, "00", " " * 10, "ZZ", f"{_clean(sender)[:15]:<15}", "ZZ", f"{_clean(receiver)[:15]:<15}",
             f"{now:%y%m%d}", f"{now:%H%M}", "^", "00501", f"{control % 10**9:09d}", "0", "T", COMPONENT),
        _seg("GS", functional, _clean(sender)[:15], _clean(receiver)[:15], f"{now:%Y%m%d}", f"{now:%H%M}", control % 10**9, "X", version),
    ]


def _envelope_close(transaction: list[str], control: int) -> list[str]:
    return [_seg("SE", len(transaction) + 1, "0001"), _seg("GE", 1, control % 10**9), _seg("IEA", 1, f"{control % 10**9:09d}")]


def _name(full: str) -> tuple[str, str]:
    parts = str(full or "").split()
    return (_clean(parts[-1]) if parts else "", _clean(" ".join(parts[:-1])))


def _control(now: datetime) -> int:
    return int(now.strftime("%y%m%d%H%M")) % 10**9


# ---------------------------------------------------------------- 277CA
def build_277ca(results: list[dict[str, Any]], *, batch_id: str, provider_npi: str = "", now: datetime | None = None) -> str:
    """Claim acknowledgment: one patient-level HL per claim, accepted (A2:20) or rejected (A3:21)."""
    now = now or datetime.now()
    control = _control(now)
    today = f"{now:%Y%m%d}"
    accepted = [item for item in results if item.get("accepted")]
    rejected = [item for item in results if not item.get("accepted")]
    body = [
        _seg("ST", "277", "0001", "005010X214"),
        _seg("BHT", "0085", "08", _clean(batch_id), today, f"{now:%H%M}", "TH"),
        _seg("HL", 1, "", 20, 1),
        _seg("NM1", "AY", 2, "NUUCARE CLEARINGHOUSE SIMULATOR", "", "", "", "", 46, "CLRHSE01"),
        _seg("TRN", 1, _clean(batch_id)),
        _seg("DTP", "050", "D8", today),
        _seg("DTP", "009", "D8", today),
        _seg("HL", 2, 1, 21, 1),
        _seg("NM1", 41, 2, "NUUCARE DEMO HOSPITAL", "", "", "", "", 46, "NUUCARE"),
        _seg("TRN", 2, _clean(batch_id)),
        _seg("STC", "A1:19:PR", today, "WQ", _amount(sum(rcm._number(item.get("amount")) for item in results))),
    ]
    if accepted:
        body += [_seg("QTY", 90, len(accepted)), _seg("AMT", "YU", _amount(sum(rcm._number(i.get("amount")) for i in accepted)))]
    if rejected:
        body += [_seg("QTY", "AA", len(rejected)), _seg("AMT", "YY", _amount(sum(rcm._number(i.get("amount")) for i in rejected)))]
    body += [_seg("HL", 3, 2, 19, 1), _seg("NM1", 85, 2, "NUUCARE DEMO HOSPITAL", "", "", "", "", "XX", _clean(provider_npi))]
    hl = 3
    for item in results:
        hl += 1
        last, first = _name(item.get("patient_name", ""))
        body += [_seg("HL", hl, 3, "PT"), _seg("NM1", "QC", 1, last, first, "", "", "", "MI", _clean(item.get("member_id"))),
                 _seg("TRN", 2, _clean(item.get("claim_id")))]
        amount = _amount(item.get("amount"))
        if item.get("accepted"):
            body.append(_seg("STC", "A2:20:PR", today, "WQ", amount))
            body.append(_seg("REF", "1K", rcm.control_number(str(item.get("claim_id")))))
        else:
            entity = item.get("entity") or "PR"
            message = "Missing or invalid " + ", ".join(item.get("problems") or ["claim information"])
            body.append(_seg("STC", f"A3:21:{entity}", today, "U", amount, "", "", "", "", "", "", "", _clean(message)[:264]))
        if item.get("service_date"):
            body.append(_seg("DTP", 472, "D8", _d8(item["service_date"])))
    return "\n".join(_envelope_open("CLRHSE01", "NUUCARE", now, control, "HN", "005010X214") + body
                     + _envelope_close(body, control)) + "\n"


def _segments(text: str) -> list[list[str]]:
    return [segment.strip().split(ELEMENT) for segment in str(text or "").replace("\n", "").split(SEGMENT) if segment.strip()]


def parse_277ca(text: str) -> dict[str, Any]:
    claims: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    batch = ""
    for elements in _segments(text):
        tag = elements[0]
        if tag == "BHT" and len(elements) > 3:
            batch = elements[3]
        elif tag == "HL" and len(elements) > 3 and elements[3] == "PT":
            current = {"claim_id": "", "status": "", "category": "", "status_code": "", "entity": "", "amount": 0.0,
                       "payer_claim_number": "", "message": ""}
            claims.append(current)
        elif current is not None and tag == "TRN" and len(elements) > 2:
            current["claim_id"] = elements[2]
        elif current is not None and tag == "STC" and len(elements) > 1:
            parts = elements[1].split(COMPONENT)
            current["category"] = parts[0]
            current["status_code"] = parts[1] if len(parts) > 1 else ""
            current["entity"] = parts[2] if len(parts) > 2 else ""
            current["amount"] = rcm._number(elements[4]) if len(elements) > 4 else 0.0
            current["message"] = elements[12] if len(elements) > 12 else ""
            current["status"] = "Accepted" if parts[0] in {"A1", "A2"} else "Rejected"
        elif current is not None and tag == "REF" and len(elements) > 2 and elements[1] == "1K":
            current["payer_claim_number"] = elements[2]
    return {"batch": batch, "claims": claims, "accepted": sum(1 for c in claims if c["status"] == "Accepted"),
            "rejected": sum(1 for c in claims if c["status"] == "Rejected")}


# ---------------------------------------------------------------- 835
def _cas_rows(line: dict[str, Any], secondary: bool) -> list[tuple[str, str, float]]:
    """(group, reason, amount) adjustments that explain charge - paid for one adjudicated line."""
    charge = rcm._number(line.get("charge"))
    if secondary:
        paid = rcm._number(line.get("secondary"))
        remaining = rcm._number(line.get("patient"))
        prior = rcm.money(charge - paid - remaining)
        rows = [("OA", "23", prior)] if prior > 0.004 else []
        if remaining > 0.004:
            copay = rcm._number(line.get("copay"))
            rows.append(("PR", "3" if copay and remaining <= copay + 0.004 else "2", remaining))
        return rows
    codes = [carc.normalize(code) for code in line.get("carc") or []]
    if line.get("bundled"):  # amount on an adjudicated row, reason text on a claim line
        return [("CO", "97", charge)]
    if rcm._number(line.get("denied")) > 0:
        reason = next((code.split("-", 1)[1] for code in codes if code.startswith("CO-") and code not in {"CO-45", "CO-97"}), "16")
        return [("CO", reason, rcm._number(line.get("denied")))]
    rows = []
    for group, reason, key in (("CO", "45", "contractual"), ("PR", "1", "deductible"), ("PR", "2", "coinsurance"), ("PR", "3", "copay")):
        amount = rcm._number(line.get(key))
        if amount > 0.004:
            rows.append((group, reason, amount))
    return rows


def _patient_share(line: dict[str, Any], secondary: bool) -> float:
    """CLP05: the primary's own cost share on its 835; what is still left after COB on the secondary's."""
    if secondary:
        return rcm._number(line.get("patient"))
    return sum(rcm._number(line.get(key)) for key in ("copay", "deductible", "coinsurance"))


def _cas_segments(rows: list[tuple[str, str, float]]) -> list[str]:
    by_group: dict[str, list[tuple[str, float]]] = {}
    for group, reason, amount in rows:
        by_group.setdefault(group, []).append((reason, amount))
    out = []
    for group, items in by_group.items():
        for start in range(0, len(items), 6):  # a CAS segment carries up to six reason/amount/quantity triples
            elements: list[Any] = ["CAS", group]
            for reason, amount in items[start:start + 6]:
                elements += [reason, _amount(amount), ""]
            while elements and elements[-1] == "":
                elements.pop()
            out.append(_seg(*elements))
    return out


def build_835(
    adjudication: dict[str, Any],
    *,
    claims: list[dict[str, Any]] | None = None,
    account: dict[str, Any] | None = None,
    payer_name: str,
    payer_class: str = "Commercial",
    member_id: str = "",
    payee_name: str = "NUUCARE DEMO HOSPITAL",
    payee_npi: str = "",
    secondary: bool = False,
    trace: str = "",
    now: datetime | None = None,
) -> str:
    """One 835 transaction for one payer. Lines are grouped into their 837 claims by procedure code."""
    now = now or datetime.now()
    control = _control(now) + (1 if secondary else 0)
    account = account or {}
    lines = list(adjudication.get("lines") or [])
    groups: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    remaining = list(lines)
    for claim in claims or []:
        codes = {str(code).upper() for code in claim.get("CPT/HCPCS Codes") or []}
        mine = [line for line in remaining if str(line.get("code")).upper() in codes]
        remaining = [line for line in remaining if line not in mine]
        if mine:
            groups.append((claim, mine))
    if remaining:
        groups.append(({"Claim ID": str(account.get("Account_ID") or account.get("Encounter_ID") or "CLAIM"),
                        "Claim Type": "837P"}, remaining))
    paid_key = "secondary" if secondary else "payer"
    total_paid = rcm.money(sum(rcm._number(line.get(paid_key)) for _, mine in groups for line in mine))
    payer_id = re.sub(r"[^A-Z0-9]", "", str(payer_name).upper())[:10] or "PAYER"
    trace = trace or ("EFT" + rcm.control_number(f"{payer_name}|{account.get('Account_ID')}|{secondary}")[3:])
    pay_date = f"{now:%Y%m%d}"
    body = [_seg("ST", "835", "0001")]
    if total_paid > 0:
        body.append(_seg("BPR", "I", _amount(total_paid), "C", "ACH", "CCP", "01", "999999992", "DA", "123456", "1512345678", "",
                         "01", "999988880", "DA", "98765", pay_date))
    else:
        body.append(_seg("BPR", "H", "0", "C", "NON", "", "", "", "", "", "", "", "", "", "", "", pay_date))
    body += [_seg("TRN", 1, _clean(trace), "1512345678"), _seg("DTM", 405, pay_date),
             _seg("N1", "PR", _clean(payer_name)), _seg("N1", "PE", _clean(payee_name), "XX", _clean(payee_npi)), _seg("LX", 1)]
    service_date = _d8(account.get("Service_Date")) or pay_date
    last, first = _name(account.get("Patient_Name", ""))
    for claim, mine in groups:
        charge = rcm.money(sum(rcm._number(line.get("charge")) for line in mine))
        paid = rcm.money(sum(rcm._number(line.get(paid_key)) for line in mine))
        patient = rcm.money(sum(_patient_share(line, secondary) for line in mine))
        all_denied = not secondary and all(rcm._number(line.get("denied")) > 0 for line in mine)
        status = "2" if secondary else ("4" if all_denied else "1")
        facility = (str(claim.get("Place of Service") or "") if claim.get("Claim Type") == "837P"
                    else str(claim.get("Bill Type") or "13")[:2]) or "11"
        frequency = str(claim.get("Claim Frequency Code") or account.get("Claim_Frequency_Code") or "1")
        claim_id = _clean(claim.get("Claim ID"))
        body += [
            _seg("CLP", claim_id, status, _amount(charge), _amount(paid), _amount(patient), FILING_INDICATOR.get(payer_class, "CI"),
                 rcm.control_number(claim_id + ("|2" if secondary else "")), _clean(facility), frequency),
            _seg("NM1", "QC", 1, last, first, "", "", "", "MI", _clean(member_id)),
            _seg("DTM", 232, service_date),
        ]
        for line in mine:
            line_paid = rcm._number(line.get(paid_key))
            units = rcm._number(line.get("units"), 1.0) or 1.0
            body.append(_seg("SVC", f"HC:{_clean(line.get('code'))}", _amount(line.get("charge")), _amount(line_paid), "",
                             f"{units:g}"))
            body.append(_seg("DTM", 472, service_date))
            body += _cas_segments(_cas_rows(line, secondary))
            allowed = rcm._number(line.get("allowed"))
            if allowed > 0 and not secondary:
                body.append(_seg("AMT", "B6", _amount(allowed)))
            remarks = sorted({carc.describe(code)["rarc"] for code in line.get("carc") or [] if carc.describe(code)["rarc"]})
            if remarks and not secondary:
                body += [_seg("LQ", "HE", remark) for remark in remarks]
    return "\n".join(_envelope_open(payer_id, "NUUCARE", now, control, "HP", "005010X221A1") + body
                     + _envelope_close(body, control)) + "\n"


def parse_835(text: str) -> dict[str, Any]:
    """Structured remittance: payment, payer, claims, service lines and their adjustments, plus balancing."""
    result: dict[str, Any] = {"payer": "", "payee": "", "payee_npi": "", "trace": "", "total_paid": 0.0, "method": "",
                              "payment_date": "", "claims": [], "problems": []}
    claim: dict[str, Any] | None = None
    line: dict[str, Any] | None = None
    for elements in _segments(text):
        tag = elements[0]
        get = lambda index: elements[index] if len(elements) > index else ""  # noqa: E731
        if tag == "BPR":
            result["total_paid"] = rcm._number(get(2))
            result["method"] = get(4)
            result["payment_date"] = get(16)
        elif tag == "TRN":
            result["trace"] = get(2)
        elif tag == "N1" and get(1) == "PR":
            result["payer"] = get(2)
        elif tag == "N1" and get(1) == "PE":
            result["payee"], result["payee_npi"] = get(2), get(4)
        elif tag == "CLP":
            claim = {"claim_id": get(1), "status_code": get(2), "status": CLP_STATUS.get(get(2), get(2)),
                     "charge": rcm._number(get(3)), "paid": rcm._number(get(4)), "patient_responsibility": rcm._number(get(5)),
                     "filing_indicator": get(6), "payer_claim_number": get(7), "facility": get(8), "frequency": get(9),
                     "patient_name": "", "member_id": "", "service_date": "", "adjustments": [], "lines": []}
            result["claims"].append(claim)
            line = None
        elif tag == "NM1" and get(1) == "QC" and claim is not None:
            claim["patient_name"] = " ".join(part for part in (get(4), get(3)) if part)
            claim["member_id"] = get(9)
        elif tag == "DTM" and get(1) == "232" and claim is not None:
            claim["service_date"] = get(2)
        elif tag == "SVC" and claim is not None:
            procedure = get(1).split(COMPONENT)
            line = {"code": procedure[1] if len(procedure) > 1 else procedure[0], "charge": rcm._number(get(2)),
                    "paid": rcm._number(get(3)), "units": rcm._number(get(5), 1.0) or 1.0, "allowed": None,
                    "adjustments": [], "remarks": [], "date": ""}
            claim["lines"].append(line)
        elif tag == "DTM" and get(1) == "472" and line is not None:
            line["date"] = get(2)
        elif tag == "CAS":
            target = line if line is not None else claim
            if target is None:
                continue
            group = get(1)
            for index in range(2, len(elements), 3):
                reason = get(index)
                if reason:
                    target["adjustments"].append({"group": group, "reason": reason, "code": f"{group}-{reason}",
                                                  "amount": rcm._number(get(index + 1))})
        elif tag == "AMT" and get(1) == "B6" and line is not None:
            line["allowed"] = rcm._number(get(2))
        elif tag == "LQ" and line is not None:
            line["remarks"].append(get(2))
    # Balancing: line, claim and payment.
    for item in result["claims"]:
        adjusted = sum(adj["amount"] for adj in item["adjustments"])
        for svc in item["lines"]:
            svc_adjusted = sum(adj["amount"] for adj in svc["adjustments"])
            adjusted += svc_adjusted
            if abs(svc["charge"] - svc["paid"] - svc_adjusted) > 0.01:
                result["problems"].append(f"{item['claim_id']} {svc['code']}: charge - paid ({svc['charge'] - svc['paid']:.2f}) "
                                          f"does not equal adjustments ({svc_adjusted:.2f})")
        if abs(item["charge"] - item["paid"] - adjusted) > 0.01:
            result["problems"].append(f"{item['claim_id']}: claim does not balance")
    claim_paid = rcm.money(sum(item["paid"] for item in result["claims"]))
    if abs(claim_paid - result["total_paid"]) > 0.01:
        result["problems"].append(f"BPR payment {result['total_paid']:.2f} does not equal claim payments {claim_paid:.2f}")
    result["balanced"] = not result["problems"]
    return result
