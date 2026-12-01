"""AI appeal-letter agent with a fact guard: the model may only restate numbered facts.

1. ``fact_sheet()`` gathers what is true and on file: the claim and its denial (CARC), the coder-accepted
   diagnoses, the signed note's assessment and plan, the order's indication, any retro-authorization or
   supporting diagnosis the biller attached, and the coverage policy that applies.
2. ``draft()`` asks the LLM for a letter that cites a fact ``[F#]`` for every statement.
3. ``guard()`` rejects the draft if it cites a fact that does not exist or mentions a procedure or
   diagnosis code, a dollar amount, a date or a regulation that is not in the facts.
4. A draft that fails the guard, or an LLM outage, falls back to a deterministic template built from the
   same facts. Nothing is filed automatically: a person reads, edits and files the appeal.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Callable

from app.rcm import carc
from app.rcm import engine as rcm

SYSTEM_PROMPT = (
    "You are a hospital revenue-cycle appeals specialist writing a first-level claim appeal to a health plan. "
    "Use ONLY the numbered facts you are given. After every sentence that states a fact, cite the fact like [F3]. "
    "Copy codes, dollar amounts and dates exactly as they are written in the facts. Do not add clinical details, "
    "codes, amounts, dates, policy names or regulations that are not in the facts; if the facts do not support an "
    "argument, leave it out. Plain business English, at most 300 words, no markdown."
)
SIGNATURE = "Revenue Cycle Department\nNuuCare Demo Hospital"
_CODE = re.compile(r"\b(?:\d{4}[0-9A-Z]|[A-Z]\d{4}|[A-TV-Z]\d{2}(?:\.[0-9A-Z]{1,4})?)\b")
_AMOUNT = re.compile(r"\$\s?([\d,]+(?:\.\d{1,2})?)")
_DATE = re.compile(r"\b(\d{1,2} [A-Z][a-z]{2} \d{4}|\d{4}-\d{2}-\d{2}|[A-Z][a-z]+ \d{1,2}, \d{4}|\d{1,2}/\d{1,2}/\d{4})\b")
_REGULATION = re.compile(r"\b(\d+ (?:CFR|U\.?S\.?C\.?) [\d.()a-z]+|LCD L\d+|NCD \d+(?:\.\d+)?|L\d{5})\b")


def _section(note: str, name: str) -> str:
    match = re.search(rf"(?ims)^\s*{name}\s*:\s*(.+?)(?=^\s*(?:Subjective|Objective|Assessment|Plan)\s*:|\Z)", note or "")
    if not match:
        return ""
    text = re.sub(r"\s*[•·●–—]\s*", "; ", match.group(1))  # bullets and dashes read as separators
    return re.sub(r"(;\s*)+", "; ", re.sub(r"\s+", " ", text)).strip(" ;")


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return rcm.parse_date(text)


def fact_sheet(
    *,
    account: dict[str, Any],
    denied_lines: list[dict[str, Any]],
    record: dict[str, Any] | None = None,
    member_id: str = "",
    auth_number: str = "",
    supporting_dx: str = "",
    payer_class: str = "",
) -> list[dict[str, str]]:
    """Numbered facts (F1, F2, ...) the letter may use, each with its source."""
    record = record or {}
    facts: list[dict[str, str]] = []

    def add(kind: str, text: str, source: str) -> None:
        if text:
            facts.append({"id": f"F{len(facts) + 1}", "kind": kind, "text": text, "source": source})

    dos = rcm.parse_date(account.get("Service_Date"))
    add("claim", f"Patient {account.get('Patient_Name') or record.get('name') or ''}, member ID {member_id or 'on file'}, "
                 f"insured by {account.get('Payer') or 'the plan'}.", "Patient account")
    add("claim", f"Date of service {dos:%d %b %Y}, account {account.get('Account_ID')}, claim "
                 f"{', '.join(item for item in str(account.get('Claim_IDs') or '').split(';') if item) or account.get('Account_ID')}."
        if dos else "", "Patient account")
    remitted = rcm.parse_date(account.get("Insurance_Adjudication_Date"))
    if remitted:
        add("denial", f"The remittance dated {remitted:%d %b %Y} denied the service(s) below.", "835 remittance")
    for line in denied_lines:
        code = str(line.get("code") or "")
        reason = carc.normalize(str(line.get("carc") or ""))
        info = carc.describe(reason)
        add("denial", f"CPT {code} {line.get('description', '')}, billed ${rcm._number(line.get('charge')):,.2f}, was denied with "
                      f"{reason} ({info['text']}).", "835 remittance")
        pointers = [item for item in line.get("dx") or [] if item]
        if pointers:
            add("claim", f"CPT {code} was billed with diagnosis pointer(s) {', '.join(pointers)}.", "837 claim")
    names = {str(item.get("ICD-10 Code") or "").upper(): str(item.get("Matched Disease/Injury") or item.get("Description") or "")
             for item in (record.get("code_results") or {}).get("icd10", []) or []}
    accepted = [code for code, value in (record.get("code_decisions") or {}).items()
                if code.startswith("ICD:") and (value or {}).get("status") == "Accepted"]
    for key in accepted[:6]:
        code = key.split(":", 1)[1]
        add("clinical", f"Coder-accepted diagnosis {code}" + (f" ({names[code]})." if names.get(code) else "."), "Coding & HCC")
    note = str(record.get("summary") or "")
    assessment, plan = _section(note, "Assessment"), _section(note, "Plan")
    signer = record.get("signed_by") or record.get("doctor") or ""
    if assessment:
        add("clinical", f"Signed note, assessment: {assessment[:420]}", f"Signed SOAP note ({signer})")
    if plan:
        add("clinical", f"Signed note, plan: {plan[:420]}", f"Signed SOAP note ({signer})")
    if signer and record.get("status") == "Approved":
        signed_on = rcm.parse_date(record.get("approval_date"))
        add("clinical", f"The note was signed by {signer}" + (f" on {signed_on:%d %b %Y}." if signed_on else "."), "Signed SOAP note")
    denied_codes = {str(line.get("code") or "") for line in denied_lines}
    for order in record.get("diagnostic_orders") or []:
        if not denied_codes & {str(code) for code in order.get("cpts") or []}:
            continue
        why = "; ".join(str(item) for item in order.get("reasons") or [] if item) or ", ".join(order.get("linked_dx") or [])
        add("clinical", f"{order.get('name')} was ordered by {order.get('ordered_by') or 'the treating clinician'}"
                        + (f" for: {why}." if why else "."), "Diagnostic order")
    if auth_number.strip():
        add("evidence", f"Authorization number {auth_number.strip()} has been obtained from the payer for this service.", "Retro-authorization")
    if supporting_dx.strip():
        add("evidence", f"Diagnosis {supporting_dx.strip().upper()} supports the service and is now on the claim.", "Corrected diagnosis pointer")
    for line in denied_lines:
        code = str(line.get("code") or "")
        if carc.normalize(str(line.get("carc") or "")) == "CO-50" and rcm.necessity_rules().get(code):
            add("policy", f"The coverage policy for CPT {code} lists supporting diagnoses beginning {', '.join(rcm.necessity_rules()[code][:8])}.",
                "claim_edits rule pack (LCD/NCD list)")
    if payer_class and remitted:
        deadline = carc.appeal_deadline(payer_class, remitted)
        if deadline:
            add("policy", f"This appeal is filed within the {carc.appeal_window_days(payer_class)}-day appeal window, which ends {deadline:%d %b %Y}.",
                "rcm_denials rule pack")
    return facts


def _fact_values(facts: list[dict[str, str]]) -> tuple[str, set[float], set[date]]:
    text = " ".join(fact["text"] for fact in facts)
    amounts = {round(float(value.replace(",", "")), 2) for value in _AMOUNT.findall(text)}
    dates = {day for day in (_day(value) for value in _DATE.findall(text)) if day}
    return text, amounts, dates


def guard(letter: str, facts: list[dict[str, str]]) -> dict[str, Any]:
    """Check a letter against its facts. ``ok`` only when nothing in it goes beyond the facts."""
    letter = str(letter or "")
    known = {fact["id"] for fact in facts}
    cited = sorted(set(re.findall(r"\[(F\d+)\]", letter)), key=lambda item: int(item[1:]))
    text, amounts, dates = _fact_values(facts)
    body = re.sub(r"\[F\d+\]", " ", letter)
    unsupported_codes = sorted({code for code in _CODE.findall(body) if code not in text})
    unsupported_amounts = sorted({value for value in _AMOUNT.findall(body)
                                  if round(float(value.replace(",", "")), 2) not in amounts})
    unsupported_dates = sorted({value for value in _DATE.findall(body) if _day(value) not in dates})
    unsupported_refs = sorted({value for value in _REGULATION.findall(body) if value not in text})
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", letter) if s.strip()]
    uncited = [s for s in sentences if re.search(r"\d", re.sub(r"\[F\d+\]", "", s)) and not re.search(r"\[F\d+\]", s)
               and not s.lower().startswith(("re:", "subject", "dear", "sincerely"))]
    unknown = [item for item in cited if item not in known]
    ok = not (unknown or unsupported_codes or unsupported_amounts or unsupported_dates or unsupported_refs) and len(cited) >= 2
    return {"ok": ok, "citations": cited, "unknown_citations": unknown, "unsupported_codes": unsupported_codes,
            "unsupported_amounts": unsupported_amounts, "unsupported_dates": unsupported_dates,
            "unsupported_references": unsupported_refs, "uncited_sentences": uncited[:5]}


def _summary(report: dict[str, Any]) -> str:
    parts = []
    for key, label in (("unknown_citations", "cites missing facts"), ("unsupported_codes", "codes not on file"),
                       ("unsupported_amounts", "amounts not on file"), ("unsupported_dates", "dates not on file"),
                       ("unsupported_references", "regulations not on file")):
        if report.get(key):
            parts.append(f"{label}: {', '.join(str(item) for item in report[key][:4])}")
    if len(report.get("citations") or []) < 2:
        parts.append("too few fact citations")
    return "; ".join(parts) or "failed the fact check"


def template_letter(facts: list[dict[str, str]], payer: str) -> str:
    """Deterministic letter from the same facts (used when the AI draft is unavailable or fails the guard)."""
    by_kind: dict[str, list[dict[str, str]]] = {}
    for fact in facts:
        by_kind.setdefault(fact["kind"], []).append(fact)

    def cite(items: list[dict[str, str]]) -> str:
        return " ".join(f"{item['text']} [{item['id']}]" for item in items)

    paragraphs = [f"To: Appeals Department, {payer or 'the health plan'}",
                  "Re: Request for reconsideration of a denied claim",
                  "Dear Appeals Reviewer,",
                  "We request reconsideration of the following claim. " + cite(by_kind.get("claim", [])[:2])]
    if by_kind.get("denial"):
        paragraphs.append(cite(by_kind["denial"]))
    if by_kind.get("clinical"):
        paragraphs.append("The medical record supports the service. " + cite(by_kind["clinical"]))
    if by_kind.get("evidence"):
        paragraphs.append("We have resolved the reason for the denial. " + cite(by_kind["evidence"]))
    if by_kind.get("policy"):
        paragraphs.append(cite(by_kind["policy"]))
    paragraphs.append("Enclosed: the signed clinical note, the itemized claim and the remittance advice. "
                      "Please reprocess the claim and issue payment for the denied service(s).")
    paragraphs.append("Sincerely,\n" + SIGNATURE)
    return "\n\n".join(paragraphs)


def draft(facts: list[dict[str, str]], *, payer: str, llm: Callable[..., str] | None = None) -> dict[str, Any]:
    """AI draft that passed the guard, else the template; the result says which and why."""
    numbered = "\n".join(f"{fact['id']}: {fact['text']}" for fact in facts)
    prompt = (f"Facts:\n{numbered}\n\nWrite the appeal letter to {payer or 'the health plan'} for the denied service(s). "
              "Order: a 'Re:' line, what is appealed, why the service should be paid (clinical and policy facts), what is "
              f"enclosed, and the request to reprocess and pay. Sign as:\n{SIGNATURE}")
    problem = ""
    if llm is None:
        from app.llm_client import call_llm as llm  # noqa: PLC0415 - imported on use so tests can run without it
    try:
        text = str(llm(prompt, system_prompt=SYSTEM_PROMPT, temperature=0.2) or "").strip()
        report = guard(text, facts)
        if report["ok"]:
            return {"letter": text, "source": "AI draft (fact-checked)", "ai": True, "guard": report, "facts": facts, "problem": ""}
        problem = "AI draft withheld: " + _summary(report)
    except Exception as error:  # noqa: BLE001 - an LLM outage falls back to the template, and says so
        problem = f"AI unavailable ({type(error).__name__}): template used"
    letter = template_letter(facts, payer)
    return {"letter": letter, "source": "Template from the fact sheet", "ai": False, "guard": guard(letter, facts),
            "facts": facts, "problem": problem}
