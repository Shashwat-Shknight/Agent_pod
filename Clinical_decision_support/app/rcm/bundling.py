"""Bundled billing: CMS bundling rules applied to an encounter's claim lines before adjudication.

Rules (rule pack `bundling`, sources cited per finding):
  1. Lab panels (CPT/NCCI): all components billed -> auto-mapped to the panel; a component billed with its panel is included.
  2. NCCI procedure-to-procedure edits: the column-2 code is included in the column-1 code (modifier 59/X{EPSU} may release
     indicator-1 pairs).
  3. Global surgical package (Claims Processing Manual ch.12 s.40): an E/M with a procedure is included unless modifier 25/57;
     a related visit inside a prior surgery's global period becomes 99024 ($0) unless modifier 24. Diagnostic tests in the
     global period are NOT part of the package and stay payable.
  4. Commercial case-rate contracts: one rate for the anchor procedure and everything in the window.
  5. TEAM (42 CFR 512.525, Medicare FFS from 2026): services in the 30-day episode are paid FFS and counted toward the episode
     target price.
  6. 3-day payment window (42 CFR 412.2(c)(5), Medicare): outpatient diagnostic and related services before an admission go on
     the inpatient claim.
  7. OPPS packaging (42 CFR 419.2(b), Medicare/MA outpatient): guidance, contrast, add-ons, sedation, supplies, devices, room
     time, low-cost drugs and labs billed with another service have no separate payment.
A bundled line keeps its charge, is allowed $0 and carries CARC CO-97.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta
from typing import Any, Callable

from app.rules import packs

RELEASE_MODIFIERS = {"59", "XE", "XS", "XP", "XU"}


def pack() -> dict[str, Any]:
    return packs.load_pack("bundling")


def _date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for parse in (lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")).date(),
                  lambda t: datetime.strptime(t, "%d/%m/%Y").date(),
                  lambda t: datetime.strptime(t, "%m/%d/%Y").date()):
        try:
            return parse(text[:19] if "T" in text else text)
        except ValueError:
            continue
    return None


def _code(value: Any) -> str:
    return str(value or "").strip().upper()


def global_days(code: str) -> str:
    return (pack()["global_surgery"]["days"]).get(_code(code), "XXX")


def is_em(code: str) -> bool:
    return _code(code) in set(pack()["em_codes"])


def _is_lab(code: str) -> bool:
    code = _code(code)
    return code.isdigit() and 80000 <= int(code) <= 89999 or code in {"36415", "36416", "36591", "36592", "36600", "G0103", "G0328"}


def is_diagnostic(code: str, department: str = "") -> bool:
    cfg = pack()["three_day_window"]
    if department:
        return department in set(cfg["diagnostic_departments"])
    code = _code(code)
    if not code.isdigit():
        return code.startswith(("Q99", "A95"))
    number = int(code)
    return (70000 <= number <= 89999 or 93000 <= number <= 93355 or 93784 <= number <= 93990
            or 94010 <= number <= 94729 or 95800 <= number <= 95913 or code == "36415")


def _dx3(codes: list[str] | tuple[str, ...]) -> set[str]:
    return {str(code).upper().replace(".", "")[:3] for code in codes or [] if code}


def related_dx(current: list[str] | tuple[str, ...], reference: list[str] | tuple[str, ...]) -> bool:
    """Same ICD-10-CM category block (first 2 characters, e.g. M17 and M19 osteoarthritis), aftercare/complication codes,
    or no reference diagnosis to compare against."""
    reference = [code for code in reference or [] if code]
    if not reference or not [code for code in current or [] if code]:
        return True
    prefixes = tuple(pack()["global_surgery"]["related_dx_prefixes"])
    if any(str(code).upper().startswith(prefixes) for code in current or []):
        return True
    return bool({code[:2] for code in _dx3(current)} & {code[:2] for code in _dx3(reference)})


def opps_category(line: dict[str, Any]) -> dict[str, Any] | None:
    """The OPPS packaging category (42 CFR 419.2(b)) of a claim line, or None when it is separately payable."""
    code = _code(line.get("code"))
    charge_code = str(line.get("charge_code") or "").upper()
    for cat in pack()["opps_packaging"]["categories"]:
        if code and code in set(cat.get("codes") or []):
            return cat
        if code and any(code.startswith(prefix) for prefix in cat.get("prefixes") or []):
            return cat
        if not code and any(charge_code.startswith(prefix) for prefix in cat.get("charge_code_prefixes") or []):
            return cat
        if code.isdigit() and any(low <= int(code) <= high for low, high in cat.get("ranges") or []):
            if code in set(cat.get("exclude_codes") or []) or any(low <= int(code) <= high for low, high in cat.get("exclude_ranges") or []):
                continue
            return cat
    return None


# ------------------------------------------------------------------ patient history
def history_from(chart: dict[str, Any] | None, records: list[dict[str, Any]] | None, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Prior services for this patient (other encounters): code, date, encounter type, discharge, diagnoses."""
    current = str(record.get("ehr_encounter_id") or record.get("id") or "")
    sheets = (chart or {}).get("records") or {}
    encounters = {str(row.get("Encounter_ID")): row for row in sheets.get("Encounters") or [] if isinstance(row, dict)}
    items: dict[tuple[str, str], dict[str, Any]] = {}

    def add(encounter_id, code, when, enc_type="", dx=(), discharge=None, charge=0.0, source=""):
        code, when = _code(code), _date(when)
        if not code or not when or not encounter_id or encounter_id == current:
            return
        enc = encounters.get(encounter_id) or {}
        enc_type = enc_type or str(enc.get("Type") or enc.get("Encounter_Type") or "")
        dx = list(dx) or [str(enc.get("Primary_Diagnosis_Code") or "")]
        items.setdefault((encounter_id, code), {
            "encounter_id": encounter_id, "code": code, "date": when, "charge": float(charge or 0),
            "inpatient": "inp" in enc_type.lower() or "admission" in enc_type.lower(),
            "discharge": _date(enc.get("Discharge_Date")) or None, "dx": [d for d in dx if d], "source": source,
        })

    for row in sheets.get("Billing_Claims") or []:
        if isinstance(row, dict):
            add(str(row.get("Encounter_ID") or ""), row.get("CPT_HCPCS"), row.get("Service_Date"),
                dx=str(row.get("Diagnosis_Pointers") or "").split(";"), charge=row.get("Charge_USD") or 0, source="EHR claim")
    patient = str(record.get("ehr_patient_id") or "")
    for other in records or []:
        if not patient or str(other.get("ehr_patient_id") or "") != patient:
            continue
        estimate = other.get("bill_estimate") or {}
        enc_id = str(other.get("ehr_encounter_id") or other.get("id") or "")
        for line in estimate.get("claim_lines") or []:
            add(enc_id, line.get("code"), other.get("date"), enc_type=str(other.get("ehr_encounter_type") or ""),
                dx=line.get("dx") or estimate.get("diagnosis_codes") or [], charge=line.get("charge") or 0, source="NuuCare encounter")
    return sorted(items.values(), key=lambda item: item["date"])


# ------------------------------------------------------------------ evaluation
def _finding(findings, code, rule, effect, detail, citation):
    findings.append({"code": code, "rule": rule, "effect": effect, "detail": detail, "citation": citation})


def _bundle(line, reason, rule):
    if not line.get("bundled"):
        line["bundled"] = reason
        line["bundle_rule"] = rule


def evaluate(lines: list[dict[str, Any]], *, service_date: date, encounter_type: str = "OPD", payer_class: str = "Commercial",
             payer_name: str = "", dx_codes: list[str] | None = None, history: list[dict[str, Any]] | None = None,
             modifiers: dict[str, list[str]] | None = None,
             item_lookup: Callable[[str], dict[str, Any] | None] | None = None) -> dict[str, Any]:
    """Return {'lines', 'findings', 'replacements', 'episode', 'case_rate'} for one encounter's claim lines."""
    cfg = pack()
    lines = [copy.deepcopy(line) for line in lines]
    history = history or []
    modifiers = {(_code(k)): [str(m).upper() for m in v] for k, v in (modifiers or {}).items()}
    for line in lines:
        line["modifiers"] = sorted(set(line.get("modifiers") or []) | set(modifiers.get(_code(line.get("code")), [])))
    findings: list[dict[str, Any]] = []
    replacements: list[dict[str, Any]] = []
    dx_codes = list(dx_codes or []) or list(dict.fromkeys(d for line in lines for d in line.get("dx") or [] if d))
    inpatient = str(encounter_type).upper().startswith(("IPD", "INP"))
    lookup = item_lookup or _default_lookup(encounter_type)

    def codes():
        return {_code(line.get("code")) for line in lines}

    # 1. lab panels -------------------------------------------------------------------------------------------
    panels = {k: v for k, v in cfg["lab_panels"].items() if not k.startswith("_")}
    for panel, spec in sorted(panels.items(), key=lambda kv: -len(kv[1]["components"])):
        present = codes()
        if panel in present or not set(spec["components"]) <= present:
            continue
        removed = [line for line in lines if _code(line.get("code")) in set(spec["components"])]
        item = lookup(panel) or {}
        charge = float(item.get("price_2026") or sum(float(line.get("charge") or 0) for line in removed))
        template = removed[0]
        new_line = {**{k: v for k, v in template.items() if k not in {"bundled", "bundle_rule"}}, "code": panel,
                    "description": item.get("description") or spec["name"], "charge": round(charge, 2), "units": 1,
                    "dx": list(dict.fromkeys(d for line in removed for d in line.get("dx") or []))[:4], "auto_mapped": True}
        lines = [line for line in lines if line not in removed] + [new_line]
        replacements.append({"remove": [_code(line.get("code")) for line in removed],
                             "add": {"code": panel, "description": new_line["description"], "charge": new_line["charge"]}})
        _finding(findings, panel, "Lab panel", f"Auto-mapped {len(removed)} tests to {panel}",
                 f"All {spec['name']} components were billed separately; CPT requires the panel code.",
                 "CPT panel guidelines; NCCI Policy Manual (laboratory)")
    present = codes()
    for panel, spec in panels.items():
        if panel not in present:
            continue
        for line in lines:
            code = _code(line.get("code"))
            if code in set(spec["components"]) and not line.get("bundled"):
                _bundle(line, f"Included in panel {panel}", "Lab panel")
                _finding(findings, code, "Lab panel", "Bundled - $0", f"Component of {panel} ({spec['name']}) billed on the same claim.",
                         "CPT panel guidelines; NCCI PTP")

    # 2. NCCI PTP -----------------------------------------------------------------------------------------------
    present = codes()
    for column1, column2, indicator, reason in cfg["ncci_pairs"]["pairs"]:
        if column1 in present and column2 in present:
            for line in lines:
                if _code(line.get("code")) != column2 or line.get("bundled"):
                    continue
                if indicator == "1" and RELEASE_MODIFIERS & set(line["modifiers"]):
                    _finding(findings, column2, "NCCI PTP", "Payable (distinct service)",
                             f"Pair with {column1} released by modifier {', '.join(sorted(RELEASE_MODIFIERS & set(line['modifiers'])))}.",
                             "NCCI PTP edits, modifier indicator 1")
                    continue
                _bundle(line, f"NCCI: included in {column1}", "NCCI PTP")
                _finding(findings, column2, "NCCI PTP", "Bundled - $0",
                         f"{reason} (column 1: {column1})." + (" Add 59/XS only if truly distinct." if indicator == "1" else ""),
                         f"NCCI PTP edits, modifier indicator {indicator}")

    # 3. global surgery: same claim ------------------------------------------------------------------------------
    procedures = [line for line in lines if global_days(line.get("code")) in {"000", "010", "090"}]
    if procedures:
        main = max(procedures, key=lambda line: ("000", "010", "090").index(global_days(line.get("code"))))
        period = global_days(main.get("code"))
        for line in lines:
            code = _code(line.get("code"))
            if not is_em(code) or line.get("bundled"):
                continue
            allowed = {"25"} | ({"57"} if period == "090" else set())
            if allowed & set(line["modifiers"]):
                _finding(findings, code, "Global surgery", "Payable (separately identifiable)",
                         f"Modifier {', '.join(sorted(allowed & set(line['modifiers'])))} documented with {main.get('code')}.",
                         "Claims Processing Manual ch.12 s.40.1")
                continue
            _bundle(line, f"Included in the {period}-day global package of {main.get('code')}", "Global surgery")
            _finding(findings, code, "Global surgery", "Bundled - $0",
                     f"E/M on the day of {main.get('code')} ({period}-day global) is part of the procedure unless it is significant and "
                     f"separately identifiable (modifier 25){' or the decision for surgery (modifier 57)' if period == '090' else ''}.",
                     "Claims Processing Manual ch.12 s.40.1; MLN907166")

    # 3b. global surgery: prior procedure's postoperative period ---------------------------------------------------
    open_globals = []
    for item in history:
        period = global_days(item["code"])
        days = cfg["global_surgery"]["periods"].get(period, {}).get("postop_days", 0)
        if period in {"010", "090", "MMM"} and item["date"] < service_date <= item["date"] + timedelta(days=days):
            open_globals.append((item, period, days))
    if open_globals:
        surgery, period, days = max(open_globals, key=lambda entry: entry[0]["date"])
        day_no = (service_date - surgery["date"]).days
        related = related_dx(dx_codes, surgery["dx"])
        postop = cfg["global_surgery"]["postop_visit_code"]
        for line in list(lines):
            code = _code(line.get("code"))
            if is_em(code) and not line.get("bundled"):
                if "24" in line["modifiers"] or not related:
                    _finding(findings, code, "Global surgery", "Payable (unrelated, modifier 24)" if "24" in line["modifiers"] else "Review",
                             f"Visit on post-op day {day_no} of {surgery['code']} ({period}); diagnosis differs from the surgery - "
                             "bill with modifier 24 if unrelated, otherwise it is a no-charge post-op visit.",
                             "Claims Processing Manual ch.12 s.40.1 (modifier 24)")
                    continue
                replacements.append({"remove": [code], "add": {"code": postop["code"], "description": postop["description"], "charge": 0.0}})
                line.update(code=postop["code"], description=postop["description"], charge=0.0, auto_mapped=True)
                _bundle(line, f"Post-op visit in the {period}-day global of {surgery['code']} ({surgery['date']:%d %b %Y})", "Global surgery")
                _finding(findings, code, "Global surgery", f"Replaced by {postop['code']} ($0)",
                         f"Related visit on post-op day {day_no} of {days} after {surgery['code']} on {surgery['date']:%d %b %Y}.",
                         "Claims Processing Manual ch.12 s.40.1; MLN907166")
            elif is_diagnostic(code, (lookup(code) or {}).get("department", "")):
                _finding(findings, code, "Global surgery", "Separately payable",
                         f"Diagnostic test on post-op day {day_no} of {surgery['code']}: diagnostic tests and radiology are excluded "
                         "from the surgeon's global package.", "Claims Processing Manual ch.12 s.40.1 (exclusions)")

    # 4. commercial case rates and 5. TEAM ----------------------------------------------------------------------------
    episode, case_rate = None, None
    payer = str(payer_name or "").lower()
    for contract in cfg["case_rates"]["contracts"]:
        if contract["payer_match"] not in payer:
            continue
        anchors = set(contract["anchors"])
        current_anchor = next((line for line in lines if _code(line.get("code")) in anchors), None)
        if current_anchor is not None:
            payable = [line for line in lines if not line.get("bundled")]
            total = sum(float(line.get("charge") or 0) for line in payable) or 1.0
            for line in payable:
                line["allowed_override"] = round(contract["rate"] * float(line.get("charge") or 0) / total, 2)
                line["episode"] = f"{contract['category']} case rate"
            case_rate = {"category": contract["category"], "rate": contract["rate"], "anchor": current_anchor.get("code"),
                         "start": service_date, "end": service_date + timedelta(days=contract["window_days"] - 1), "role": "anchor"}
            _finding(findings, current_anchor.get("code"), "Case rate", f"One rate ${contract['rate']:,.0f} for the episode",
                     f"{payer_name} pays a single {contract['category']} case rate for this procedure and hospital services for "
                     f"{contract['window_days']} days; the rate is spread across this claim's lines.", "Payer bundled-payment contract (synthetic)")
            break
        prior = [item for item in history if item["code"] in anchors
                 and item["date"] <= service_date <= (item["discharge"] or item["date"]) + timedelta(days=contract["window_days"] - 1)]
        if prior:
            anchor = max(prior, key=lambda item: item["date"])
            end = (anchor["discharge"] or anchor["date"]) + timedelta(days=contract["window_days"] - 1)
            if not related_dx(dx_codes, anchor["dx"]):
                _finding(findings, "ALL", "Case rate", "Outside the case rate (unrelated)",
                         f"Within the {contract['category']} case-rate window after {anchor['code']}, but the diagnosis is unrelated to "
                         "the surgery, so this visit is billed normally.", "Payer bundled-payment contract (synthetic)")
                break
            for line in lines:
                _bundle(line, f"Included in {payer_name} {contract['category']} case rate (anchor {anchor['code']} on {anchor['date']:%d %b %Y})", "Case rate")
            case_rate = {"category": contract["category"], "rate": contract["rate"], "anchor": anchor["code"], "start": anchor["date"],
                         "end": end, "role": "follow-up", "day": (service_date - anchor["date"]).days + 1}
            _finding(findings, "ALL", "Case rate", "Bundled - $0 (paid in the case rate)",
                     f"Day {case_rate['day']} of the {contract['window_days']}-day {contract['category']} case rate that started with "
                     f"{anchor['code']} on {anchor['date']:%d %b %Y}; ${contract['rate']:,.0f} already covers this care.",
                     "Payer bundled-payment contract (synthetic)")
            break

    team = cfg["team"]
    if payer_class in set(team["payer_classes"]) and _date(team["start"]) <= service_date <= _date(team["end"]):
        def category_for(code, is_inpatient):
            for cat in team["categories"]:
                if (is_inpatient and code in set(cat["inpatient_cpt"])) or (not is_inpatient and code in set(cat["hcpcs"])):
                    return cat
            return None
        anchor_line = next((line for line in lines if category_for(_code(line.get("code")), inpatient)), None)
        if anchor_line is not None:
            cat = category_for(_code(anchor_line.get("code")), inpatient)
            end = service_date + timedelta(days=team["window_days"] - 1)
            episode = {"category": cat["id"], "name": cat["name"], "anchor": anchor_line.get("code"), "start": service_date, "end": end,
                       "role": "anchor", "target_price": cat["illustrative_target_price"].get("inpatient" if inpatient else "outpatient"),
                       "setting": "inpatient" if inpatient else "outpatient"}
            _finding(findings, anchor_line.get("code"), "TEAM episode", f"Starts {cat['name']} episode",
                     f"Anchor {'hospitalization' if inpatient else 'procedure'} starts a 30-day TEAM episode (to {end:%d %b %Y}); "
                     "all Medicare Part A/B services in the window count toward the episode target price.", "42 CFR 512.525(c)-(d)")
        else:
            for item in reversed(history):
                cat = category_for(item["code"], item["inpatient"])
                if not cat:
                    continue
                end = (item["discharge"] or item["date"]) + timedelta(days=team["window_days"] - 1)
                if item["date"] <= service_date <= end:
                    spend = sum(h["charge"] for h in history if item["date"] <= h["date"] <= end)
                    episode = {"category": cat["id"], "name": cat["name"], "anchor": item["code"], "start": item["date"], "end": end,
                               "role": "in-episode", "day": (service_date - (item["discharge"] or item["date"])).days + 1,
                               "target_price": cat["illustrative_target_price"].get("inpatient" if item["inpatient"] else "outpatient"),
                               "spend_to_date": round(spend, 2), "setting": "inpatient" if item["inpatient"] else "outpatient"}
                    for line in lines:
                        line["episode"] = f"TEAM {cat['id']}"
                    _finding(findings, "ALL", "TEAM episode", "Paid FFS, counts toward the episode",
                             f"Day {episode['day']} of 30 after {item['code']} on {item['date']:%d %b %Y}: Medicare pays this claim "
                             f"fee-for-service and adds it to the {cat['name']} episode spend, reconciled against one target price.",
                             "42 CFR 512.525(e); 42 CFR 512.505 (Episode)")
                    break

    # 6. 3-day payment window ---------------------------------------------------------------------------------------------
    window = cfg["three_day_window"]
    if payer_class in set(window["payer_classes"]):
        if not inpatient:
            admissions = [item for item in history if item["inpatient"] and service_date <= item["date"] <= service_date + timedelta(days=window["days_ipps"])]
            if admissions:
                admission = min(admissions, key=lambda item: item["date"])
                related = related_dx(dx_codes, admission["dx"])
                for line in lines:
                    code = _code(line.get("code"))
                    if line.get("bundled") or code in set(window["excluded_codes"]) or code.startswith(tuple(window["excluded_prefixes"])):
                        continue
                    diagnostic = is_diagnostic(code, (lookup(code) or {}).get("department", ""))
                    if diagnostic or related:
                        _bundle(line, f"3-day window: bill on the inpatient claim (admitted {admission['date']:%d %b %Y})", "3-day window")
                _finding(findings, "ALL", "3-day window", "Bill on the inpatient claim",
                         f"Inpatient admission on {admission['date']:%d %b %Y} is within 3 days: diagnostic services"
                         + (" and related non-diagnostic services" if related else " (non-diagnostic services look unrelated: condition code 51)")
                         + " move to the inpatient claim.", "42 CFR 412.2(c)(5)")
        else:
            prior = [item for item in history if not item["inpatient"] and service_date - timedelta(days=window["days_ipps"]) <= item["date"] <= service_date]
            if prior:
                _finding(findings, "ALL", "3-day window", "Add outpatient services to this claim",
                         "Outpatient services within 3 days before this admission belong on this inpatient claim: "
                         + ", ".join(sorted({f"{item['code']} ({item['date']:%d %b})" for item in prior})) + ".", "42 CFR 412.2(c)(5)")

    # 7. OPPS packaging -------------------------------------------------------------------------------------------------
    opps = cfg["opps_packaging"]
    if not inpatient and payer_class in set(opps["payer_classes"]):
        category_of = opps_category
        primary = [line for line in lines if not line.get("bundled") and category_of(line) is None and not is_em(line.get("code"))]
        for line in lines:
            cat = category_of(line)
            if not cat or line.get("bundled"):
                continue
            if cat.get("conditional") and not primary:
                _finding(findings, line.get("code"), "OPPS packaging", "Separately payable (lab-only claim)",
                         "No other outpatient service on the claim, so the test is paid on the lab fee schedule.", f"42 CFR {cat['cfr']}")
                continue
            _bundle(line, f"OPPS packaged: {cat['label']}", "OPPS packaging")
            _finding(findings, line.get("code") or line.get("charge_code"), "OPPS packaging", "Packaged - $0",
                     f"{cat['label']}: no separate Medicare outpatient payment; cost is packaged into the primary service.", f"42 CFR {cat['cfr']}")

    bundled_codes = {_code(line.get("code")) for line in lines if line.get("bundled")}
    findings = [f for f in findings if not (f["effect"].startswith("Separately payable") and _code(f["code"]) in bundled_codes)]
    bundled_charges = round(sum(float(line.get("charge") or 0) for line in lines if line.get("bundled")), 2)
    return {"lines": lines, "findings": findings, "replacements": replacements, "episode": episode, "case_rate": case_rate,
            "bundled_lines": sum(1 for line in lines if line.get("bundled")), "bundled_charges": bundled_charges}


def _default_lookup(encounter_type: str) -> Callable[[str], dict[str, Any] | None]:
    def lookup(code: str):
        try:
            from frontend.chargemaster import charge_sheet_item

            return charge_sheet_item(code, encounter_type)
        except Exception:  # noqa: BLE001 - pricing data optional for the rules
            return None
    return lookup


def rebundle_rows(rows: list[dict[str, Any]], replacements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply panel and post-op replacements to the priced bill rows so the bill, claim and 835 agree."""
    rows = [dict(row) for row in rows]
    for change in replacements:
        removed = [row for row in rows if _code(row.get("CPT/HCPCS Code")) in set(change["remove"])]
        if not removed:
            continue
        template = removed[0]
        money = (lambda value: f"${value:,.2f}") if str(template.get("Gross Charge", "")).startswith("$") else float
        new_row = {**template, "CPT/HCPCS Code": change["add"]["code"], "Service Description": change["add"]["description"],
                   "Gross Charge": money(change["add"]["charge"]), "Quantity": 1}
        if "Unit Charge" in template:
            new_row["Unit Charge"] = money(change["add"]["charge"])
        rows = [row for row in rows if row not in removed] + [new_row]
    return rows
