"""Build the 2026 hospital charge sheet (CDM, ~1,000 items) from the 2025 chargemaster plus a hospital-level catalogue.

    .venv\\Scripts\\python -m app.scripts.build_charge_sheet_2026

Output: data/NuuCare_Charge_Sheet_2026.xlsx with these sheets:
  README                  methodology, sources, column dictionary
  CDM 2026                one row per chargeable item: 2025 price, 2026 price, change, cash price, payer rates
  Old CDM 2025            the 2025 prices exactly as the hospital chargemaster lists them
  Old vs New              change by department
  Payer Rates 2026        negotiated rate per item and payer (long format)
  Standard Charges (CMS)  CMS hospital price-transparency layout (gross, discounted cash, payer-specific, min, max)
  Change Log              what changed and why

Methodology (documented in README): 2026 gross charge = 2025 gross charge x (1 + 2.6%), rounded to the whole
dollar, aligned with the CMS CY 2026 OPPS final rule update (3.3% market basket - 0.7% productivity). Payer
rates keep each payer's contracted share of charges: learned per CPT from the hospital's own expected-allowed
lines for Athena and Care Gap, policy-pack contract rates for the others. Cash price = gross minus the
uninsured discount in the RCM policy pack.
"""

from __future__ import annotations

import gzip
import json
import re
from datetime import date
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.rules import packs
from app.scripts import hospital_cdm_catalog as catalog

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "Hospital_IPD_OPD_Charges_Athena_Care_Gap.xlsx"
SUPPLEMENTAL = ROOT / "data" / "supplemental_cdm.json"
OUTPUT = ROOT / "data" / "NuuCare_Charge_Sheet_2026.xlsx"
UPDATE_RATE = 0.026
EFFECTIVE = "2026-01-01"
PAYERS = (
    # (payer, plan, contract key in the learned/policy tables)
    ("Athena Health Insurance", "Athena PPO", "athena"),
    ("Care Gap Health", "Care Gap Value PPO", "care gap"),
    ("UnitedHealthcare", "Commercial PPO", "unitedhealthcare"),
    ("Blue Cross Blue Shield", "Commercial PPO", "blue cross"),
    ("Aetna", "Commercial POS", "aetna"),
    ("Cigna", "Open Access", "cigna"),
    ("Humana", "Medicare Advantage", "humana"),
    ("Medicare", "Original Medicare (FFS)", "Medicare"),
    ("Medicaid", "State Medicaid", "Medicaid"),
)
HEADER_FILL = PatternFill("solid", fgColor="0B3C49")
HEADER_FONT = Font(bold=True, color="FFFFFF")
SECTION_FONT = Font(bold=True, size=14, color="0B3C49")


def _money(value) -> float | None:
    text = str(value or "").replace("$", "").replace(",", "").strip()
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _code_type(code: str) -> str:
    if re.fullmatch(r"\d{4}[0-9A-Z]", code):
        return "CPT"
    if re.fullmatch(r"[A-Z]\d{4}", code):
        return "HCPCS"
    return "CDM"


def _old_items() -> dict[str, dict]:
    """2025 items keyed by CPT/HCPCS (or charge code), in pricing priority: OPD, IPD, CDM Master, supplemental."""
    items: dict[str, dict] = {}
    learned: dict[str, dict[str, list[float]]] = {}
    for sheet, setting in (("OPD Charges", "Outpatient"), ("IPD Charges", "Inpatient")):
        frame = pd.read_excel(SOURCE, sheet, header=3, dtype=str, keep_default_na=False)
        for _, row in frame.iterrows():
            code = str(row["CPT/HCPCS"]).strip().upper()
            key = code or str(row["Charge Code"]).strip()
            price = _money(row["Unit Charge ($)"])
            if not key or price is None:
                continue
            gross, allowed = _money(row["Extended Gross ($)"]), _money(row["Expected Allowed ($)"])
            payer = str(row["Payer"]).strip().lower()
            if gross and allowed is not None and payer:
                learned.setdefault(key, {}).setdefault(payer, []).append(allowed / gross)
            item = items.get(key)
            if item is None:
                items[key] = {
                    "key": key, "code": code, "charge_code": str(row["Charge Code"]).strip(),
                    "description": str(row["Charge Description"]).strip(), "department": str(row["Department"]).strip(),
                    "revenue_code": str(row["Revenue Code"]).strip().zfill(4) if str(row["Revenue Code"]).strip() else "",
                    "modifier": str(row["Modifier"]).strip(), "unit": "Per unit", "price_2025": price,
                    "settings": {setting}, "source": f"Hospital chargemaster ({sheet})", "prior_auth": "", "necessity": "",
                    "friendly": "",
                }
            else:
                item["settings"].add(setting)
    cdm = pd.read_excel(SOURCE, "CDM Master", header=3, dtype=str, keep_default_na=False)
    for _, row in cdm.iterrows():
        code = str(row["CPT/HCPCS"]).strip().upper()
        key = code or str(row["EAP/CDM Charge Code"]).strip()
        details = {"friendly": str(row["Patient-Friendly Description"]).strip(), "unit": str(row["Unit Basis"]).strip() or "Per unit",
                   "prior_auth": str(row["Prior Auth Flag"]).strip(), "necessity": str(row["Medical Necessity Rule"]).strip()}
        if key in items:
            items[key].update({k: v for k, v in details.items() if v})
            continue
        price = _money(row["Gross Unit Charge ($)"])
        if price is None:
            continue
        items[key] = {
            "key": key, "code": code, "charge_code": str(row["EAP/CDM Charge Code"]).strip(),
            "description": str(row["Charge Description"]).strip(), "department": str(row["Department"]).strip(),
            "revenue_code": str(row["Revenue Code"]).strip().zfill(4) if str(row["Revenue Code"]).strip() else "",
            "modifier": str(row["Modifier"]).strip(), "price_2025": price, "settings": {"Outpatient" if row["Service Area"] == "PB" else "Inpatient"},
            "source": "Hospital chargemaster (CDM Master)", **details,
        }
    for entry in json.loads(SUPPLEMENTAL.read_text(encoding="utf-8"))["items"]:
        code = str(entry["code"]).upper()
        if code in items:
            continue
        items[code] = {
            "key": code, "code": code, "charge_code": entry.get("charge_code", ""), "description": entry["description"],
            "department": entry.get("department", ""), "revenue_code": entry.get("revenue_code", ""), "modifier": "",
            "unit": "Per unit", "price_2025": float(entry["unit_charge"]), "settings": {"Outpatient"},
            "source": "Supplemental CDM", "prior_auth": "Yes" if entry.get("prior_auth") else "No", "necessity": "",
            "friendly": "",
        }
    for key, payers in learned.items():
        if key in items:
            items[key]["learned"] = {payer: sum(values) / len(values) for payer, values in payers.items()}
    return items


TARGET_ITEMS = 1000
# CDM Master rows that duplicate an OPD/IPD charge (same service, second charge code): retired in 2026.
CONSOLIDATE = {"RM-SP-001": "RM-SEMI-DAY", "ICU-DAY-001": "ICU-DAY", "OR-MAJOR-01": "OR-MAJOR-1H",
               "RR-HR-001": "PACU-1H", "IMP-KNEE-01": "IMP-KNEE-CEM"}
# One 2026 charge applies to every encounter type unless the service only exists in one setting.
SETTING_BY_DEPARTMENT = {"Accommodation": "Inpatient", "Inpatient Nursing": "Inpatient", "Intensive Care": "Inpatient",
                         "Emergency Department": "Outpatient", "Hospital Clinic": "Outpatient",
                         "Orthopedics Professional": "Outpatient", "Behavioral Health": "Both"}
# CPT codes deleted in recent years; any of them in the catalogue stops the build.
DELETED_CPT = {
    "99201", "99241", "99251", "99217", "99218", "99219", "99220", "99224", "99225", "99226", "99318", "99343",
    "99354", "99355", "99356", "99357", "99441", "99442", "99443", "11100", "11101", "00740", "00810", "32405",
    "49560", "49561", "49565", "49566", "49570", "49572", "49580", "49582", "49585", "49587", "49590",
    "49652", "49653", "49654", "49655", "49656", "49657", "92585", "74400", "74420",
    *{str(code) for code in range(99324, 99338)},
}
SERVICE_LINES = {
    "Laboratory": "lab", "Pathology": "lab", "Blood Bank": "lab",
    "Radiology": "imaging", "CT": "imaging", "MRI": "imaging", "Ultrasound": "imaging", "Vascular Lab": "imaging",
    "Mammography": "imaging", "Nuclear Medicine": "imaging", "PET": "imaging",
    "Interventional Radiology": "procedures", "Cardiac Cath Lab": "procedures", "Endoscopy": "procedures",
    "Operating Room": "procedures", "Anesthesia": "procedures", "Recovery Room": "procedures",
    "Minor Procedures": "procedures", "Orthopedics": "procedures", "Surgical Services": "procedures", "Urology": "procedures",
    "Women's Health": "procedures", "Labor and Delivery": "procedures", "ENT and Ophthalmic Surgery": "procedures",
    "Pain Management": "procedures", "Wound Care": "procedures", "Pulmonary Procedures": "procedures",
    "Orthopedics Professional": "procedures",
    "Pharmacy": "drugs", "Immunizations": "drugs", "Contrast Agents": "drugs",
    "Supplies": "supplies", "Durable Medical Equipment": "supplies", "Implants": "supplies", "Surgical Supplies": "supplies",
    "Accommodation": "rooms", "Intensive Care": "rooms", "Nursery": "rooms", "Inpatient Nursing": "rooms",
}
# (commercial factor, government factor) applied to each payer's contracted share of charges (synthetic).
LINE_FACTORS = {"lab": (0.80, 0.30), "imaging": (0.95, 0.75), "procedures": (1.05, 0.95), "drugs": (0.90, 0.55),
                "supplies": (0.85, 0.60), "rooms": (1.00, 1.10)}
GOVERNMENT_PAYERS = {"Humana", "Medicare", "Medicaid"}
# 2025 codes CMS has since terminated: (replacement code, description, new billing units per old unit).
CODE_UPDATES = {"J3370": ("J3373", "Vancomycin Hydrochloride Injection, 10 mg", 50)}
# 2025 lines whose description dose differs from the HCPCS billing unit.
UNIT_NOTES = {"J0690": "Per 1 g dose = 2 HCPCS units (J0690 is per 500 mg)"}
STOPWORDS = {"injection", "with", "without", "each", "units", "other", "than", "including", "initial", "level",
             "service", "services", "system", "per", "study", "dose", "first", "additional", "minutes", "hours"}


def _hcpcs_reference() -> tuple[dict[str, dict], str]:
    manifest = json.loads((ROOT / "data" / "reference" / "manifest.json").read_text(encoding="utf-8"))["HCPCS"]
    with gzip.open(ROOT / "data" / "reference" / manifest["file"], "rt", encoding="utf-8") as handle:
        return {entry["code"]: entry for entry in json.load(handle)}, f"{manifest['source']} ({manifest['release_id']})"


def _check_code(code: str, description: str, hcpcs: dict[str, dict]) -> tuple[str, str, str]:
    """(check result, official description, problem) for a catalogue code."""
    if not code:
        return "Revenue-code service (no CPT/HCPCS)", "", ""
    if re.fullmatch(r"[A-V]\d{4}", code):
        entry = hcpcs.get(code)
        if entry is None:
            return "", "", f"{code}: not in the CMS HCPCS file"
        ended = entry.get("to")
        if ended and ended < date.today().isoformat():
            return "", entry.get("long", ""), f"{code}: terminated {ended}"
        official = str(entry.get("long") or entry.get("short") or "")
        words = {w for w in re.findall(r"[a-z][a-z0-9]{4,}", description.lower()) if w not in STOPWORDS}
        if not any(word in official.lower() for word in words):
            return "", official, f"{code}: description '{description}' does not match the official '{official[:80]}'"
        return "Verified against CMS HCPCS file (active)", official, ""
    if re.fullmatch(r"\d{5}", code):
        if code in DELETED_CPT:
            return "", "", f"{code}: deleted CPT code"
        return "CPT, curated; deleted-code check passed", "", ""
    return "", "", f"{code}: not a CPT or HCPCS code format"


def _prior_auth(code: str, ranges: list[dict]) -> str:
    if not re.fullmatch(r"\d{5}", code or ""):
        return "No"
    number = int(code)
    return "Yes" if any(item["low"] <= number <= item["high"] for item in ranges) else "No"


def _necessity(code: str, rules: dict) -> str:
    prefixes = rules.get(code)
    return f"Payable with ICD-10-CM {', '.join(prefixes)}" if prefixes else ""


def _catalog_items(existing: dict[str, dict], hcpcs: dict[str, dict]) -> tuple[list[dict], list[str], list[list]]:
    """New items from the hospital catalogue (codes the 2025 chargemaster already prices keep the 2025 row)."""
    taken_codes = {item["code"] for item in existing.values() if item["code"]}
    taken_charge_codes = {item["charge_code"] for item in existing.values()}
    items, problems, checks, seen = [], [], [], set()
    for department, prefix, revenue, setting, unit, entries in catalog.DEPARTMENTS:
        for entry in entries:
            code_or_cc, description, price = entry[0], entry[1], entry[2]
            rev = entry[3] if len(entry) > 3 else revenue
            unit_ = entry[4] if len(entry) > 4 else unit
            code = "" if code_or_cc.startswith("#") else code_or_cc.upper()
            charge_code = code_or_cc[1:] if code_or_cc.startswith("#") else f"{prefix}-{code}"
            key = code or charge_code
            if key in seen:
                problems.append(f"{key}: listed twice in the catalogue")
                continue
            seen.add(key)
            if code in taken_codes or charge_code in taken_charge_codes:
                continue  # the hospital's own 2025 charge wins
            result, official, problem = _check_code(code, description, hcpcs)
            if problem:
                problems.append(problem)
                continue
            if code_or_cc in catalog.RESERVE:
                continue  # verified and priced, held in reserve (not on the 1,000-item 2026 sheet)
            checks.append([code or charge_code, _code_type(code) if code else "Revenue code", department, description, result, official])
            items.append({
                "key": key, "code": code, "charge_code": charge_code, "description": description, "friendly": description,
                "department": department, "revenue_code": rev, "modifier": "", "unit": unit_, "price_2025": None,
                "price_2026": float(price), "settings": {setting}, "source": "NuuCare hospital-level CDM (2026 expansion)",
                "prior_auth": "", "necessity": "", "origin": "Added 2026",
            })
    return items, problems, checks


def _payer_rate(item: dict, contract_key: str, payer: str, policy: dict) -> tuple[float, str]:
    learned = item.get("learned") or {}
    for learned_payer, ratio in learned.items():
        if contract_key in learned_payer:
            return ratio, "Hospital expected-allowed lines (2025 contract share)"
    base, label = None, ""
    for contract in policy.get("payer_contracts_fallback") or []:
        if contract["match"] == contract_key:
            base, label = contract["allowed_rate"], contract["label"]
    if base is None and contract_key in policy["payer_classes"]:
        base, label = policy["payer_classes"][contract_key]["allowed_rate"], f"{contract_key} default (policy pack)"
    if base is None:
        base, label = policy["payer_classes"]["Commercial"]["allowed_rate"], "Commercial default (policy pack)"
    line = SERVICE_LINES.get(item["department"])
    if line:
        commercial, government = LINE_FACTORS[line]
        factor = government if payer in GOVERNMENT_PAYERS else commercial
        return min(round(base * factor, 4), 0.95), f"{label} x {factor:.2f} {line} service-line factor (synthetic)"
    return base, label


def build() -> Path:
    policy = packs.load_pack("rcm_policy")
    pa_ranges = packs.load_pack("prior_auth").get("cpt_ranges") or []
    necessity_rules = {k: v for k, v in (packs.load_pack("claim_edits").get("medical_necessity") or {}).items() if not k.startswith("_")}
    cash_share = 1.0 - float((policy.get("self_pay") or {}).get("uninsured_discount", 0.0))
    hcpcs, hcpcs_source = _hcpcs_reference()
    old = _old_items()
    old_rows = sorted(old.values(), key=lambda item: (item["department"], item["key"]))
    carried = {key: dict(item) for key, item in old.items() if key not in CONSOLIDATE}
    recoded = []
    for item in carried.values():
        item["origin"] = "Carried over from 2025"
        item["price_2026"] = float(round(item["price_2025"] * (1 + UPDATE_RATE)))
        if item["code"] in UNIT_NOTES:
            item["unit"] = UNIT_NOTES[item["code"]]
        if item["code"] in CODE_UPDATES:
            new_code, new_description, units = CODE_UPDATES[item["code"]]
            ended = (hcpcs.get(item["code"]) or {}).get("to") or "terminated"
            recoded.append(f"{item['code']} (ended {ended}) -> {new_code}, priced per new unit ({units} units = 1 old unit)")
            item["note"] = f"Recoded from {item['code']} (terminated {ended}); price converted to the new unit"
            item["old_code"] = item["code"]
            item.update(code=new_code, description=new_description, friendly=new_description,
                        price_2025=round(item["price_2025"] / units, 2),
                        price_2026=round(item["price_2025"] * (1 + UPDATE_RATE) / units, 2))
    new_items, problems, checks = _catalog_items(carried, hcpcs)
    for item in carried.values():
        result, official, problem = _check_code(item["code"], item["description"], hcpcs)
        if problem and "terminated" in problem:
            problems.append(f"2025 item {problem}: add it to CODE_UPDATES with its replacement")
        checks.append([item["code"] or item["charge_code"], _code_type(item["code"]) if item["code"] else "Revenue code",
                       item["department"], item["description"],
                       (result or "Carried from 2025") + (f"; {item['note']}" if item.get("note") else ""), official])
    if problems:
        raise SystemExit("Charge sheet catalogue failed validation:\n  " + "\n  ".join(problems))
    items = sorted(list(carried.values()) + new_items, key=lambda item: (item["department"], item["key"]))
    rows, payer_rows, cms_rows = [], [], []
    for item in items:
        new = item["price_2026"]
        old_price = item["price_2025"]
        setting = SETTING_BY_DEPARTMENT.get(item["department"]) or (
            "Both" if item["origin"] == "Carried over from 2025" else next(iter(item["settings"])))
        if item["department"] in {"Accommodation", "Intensive Care", "Nursery", "Inpatient Nursing"}:
            setting = "Inpatient"
        rates = {}
        for payer, plan, key in PAYERS:
            share, method = _payer_rate(item, key, payer, policy)
            rates[(payer, plan)] = round(new * share, 2)
            payer_rows.append([item["key"], item["description"], setting, payer, plan, rates[(payer, plan)], round(share * 100, 1), method])
        prior_auth = "Yes" if item["prior_auth"] == "Yes" or _prior_auth(item["code"], pa_ranges) == "Yes" else "No"
        rows.append([
            item["charge_code"], item["description"], item["friendly"] or item["description"], item["department"],
            item["revenue_code"], item["code"], _code_type(item["code"]) if item["code"] else "CDM", item["modifier"],
            item["unit"], setting, old_price, new,
            round(new - old_price, 2) if old_price is not None else None,
            round((new - old_price) / old_price * 100, 2) if old_price is not None else None,
            round(new * cash_share, 2), min(rates.values()), max(rates.values()), prior_auth,
            item["necessity"] or _necessity(item["code"], necessity_rules),
            ("Active - code updated" if item.get("note") else "Active") if old_price is not None else "New 2026",
            EFFECTIVE, item["source"], item["origin"],
        ])
        cms_rows.append([
            item["description"], item["code"] or item["charge_code"], _code_type(item["code"]) if item["code"] else "CDM",
            setting.lower(), new, round(new * cash_share, 2), *[rates[(payer, plan)] for payer, plan, _ in PAYERS],
            min(rates.values()), max(rates.values()), "percent of total billed charges",
            "Synthetic demo rates; payer amounts = contracted share x service-line factor x 2026 gross charge",
        ])
    added = [r for r in rows if r[22] == "Added 2026"]
    carried_rows = [r for r in rows if r[22] != "Added 2026"]
    departments = sorted({r[3] for r in rows})

    workbook = Workbook()
    readme = workbook.active
    readme.title = "README"
    total_new = sum(r[11] for r in rows)
    old_total = sum(r[10] for r in carried_rows if r[10] is not None)
    new_total_carried = sum(r[11] for r in carried_rows)
    lines = [
        ("NuuCare Hospital Charge Sheet 2026", SECTION_FONT),
        (f"Effective {EFFECTIVE} · {len(rows)} chargeable items in {len(departments)} departments · built {date.today().isoformat()}", None),
        (f"{len(carried_rows)} items carried over from the 2025 chargemaster (+2.6%) · {len(added)} items added in the 2026 "
         f"hospital-level expansion · {len(CONSOLIDATE)} duplicate 2025 charge codes retired", None),
        ("", None),
        ("Methodology", Font(bold=True)),
        ("1. Start from the 2025 hospital chargemaster: OPD and IPD charge lines, CDM Master and the supplemental CDM.", None),
        ("2. Carried-over items: 2026 gross charge = 2025 gross charge x 1.026, rounded to the whole dollar.", None),
        ("   Basis: CMS CY 2026 OPPS final rule, +2.6% payment update (3.3% market basket - 0.7% productivity).", None),
        ("3. Hospital-level expansion: room and board, ICU and nursery levels, ED, professional E/M, laboratory, pathology,", None),
        ("   blood bank, imaging (X-ray, CT, MRI, ultrasound, vascular, nuclear medicine, PET), cardiology and cath lab,", None),
        ("   pulmonary, sleep, neurology, endoscopy, surgery and OR time, anesthesia, therapies, behavioral health, dialysis,", None),
        ("   infusion and chemotherapy, radiation oncology, pharmacy (HCPCS units), immunizations, supplies, implants, DME,", None),
        ("   ophthalmology, audiology, allergy and ambulance. Their 2026 gross charges are synthetic demo prices set per item", None),
        ("   to sit with the hospital's existing charges (e.g. CBC $159, CT head $1,949, MRI brain $3,334, ICU day $8,413).", None),
        ("4. Payer-specific negotiated rates = payer's contracted share of charges x a service-line factor:", None),
        ("   Athena and Care Gap: learned per item from the hospital's 2025 expected-allowed lines (no factor).", None),
        ("   Other payers: contract rates from the RCM policy pack x service-line factor (lab, imaging, procedures,", None),
        ("   drugs, supplies, rooms); government payers use lower factors for lab and drugs (fee-schedule based).", None),
        (f"5. Discounted cash price = gross x {cash_share:.0%} (uninsured self-pay discount from the policy pack).", None),
        ("6. De-identified minimum / maximum = lowest / highest payer-specific negotiated rate.", None),
        ("7. Prior-authorization flag from the prior-auth rule pack (CPT ranges); medical-necessity rule from the claim-edit pack.", None),
        ("", None),
        ("Code validation (see the Code Validation sheet)", Font(bold=True)),
        (f"HCPCS Level II codes: verified against the official CMS HCPCS file - {hcpcs_source}: code exists, is active, and the", None),
        ("description matches the official one on a key word. Terminated codes (for example the radiation G6001-G6017", None),
        ("series, ended 2025-12-31) are rejected.", None),
        ("CPT codes: curated from the current CPT code set; codes deleted in recent years are rejected automatically.", None),
        ("Descriptions are NuuCare chargemaster descriptions, not CPT descriptors.", None),
        ("", None),
        ("Sheets", Font(bold=True)),
        ("CDM 2026 - the new charge sheet: one row per chargeable item with 2025 comparison, cash price, payer min/max, flags", None),
        ("Old CDM 2025 - the 2025 chargemaster exactly as the hospital listed it", None),
        ("Old vs New - items and totals by department: carried over, added, retired, change", None),
        ("Payer Rates 2026 - negotiated rate for every item and payer", None),
        ("Standard Charges (CMS) - CMS hospital price-transparency layout (45 CFR 180.50)", None),
        ("Code Validation - the check applied to every code", None),
        ("Change Log - what changed and why", None),
        ("", None),
        ("Totals (1 unit of each item)", Font(bold=True)),
        (f"Carried-over items: 2025 ${old_total:,.0f} -> 2026 ${new_total_carried:,.0f} ({(new_total_carried / old_total - 1):+.2%})", None),
        (f"All 2026 items: ${total_new:,.0f}", None),
        ("", None),
        ("Sources", Font(bold=True)),
        ("CMS, CY 2026 Hospital Outpatient Prospective Payment System final rule fact sheet (Nov 21, 2025)", None),
        ("CMS Hospital Price Transparency: standard charges file requirements (45 CFR 180.50)", None),
        (f"CMS HCPCS Level II code set: {hcpcs_source}", None),
        ("NUBC UB-04 revenue codes", None),
        ("Hospital_IPD_OPD_Charges_Athena_Care_Gap.xlsx (2025 chargemaster) and data/supplemental_cdm.json", None),
        ("", None),
        ("All prices are synthetic demo values for the NuuCare proof of concept. Hospitals set their own chargemaster prices.", Font(italic=True, color="5B7C8D")),
    ]
    for text, font in lines:
        readme.append([text])
        if font:
            readme.cell(row=readme.max_row, column=1).font = font
    readme.column_dimensions["A"].width = 125

    def table(name: str, headers: list[str], data: list[list], money_cols=(), pct_cols=()):
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        for row in data:
            sheet.append(row)
        for col, header in enumerate(headers, start=1):
            cell = sheet.cell(row=1, column=col)
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            width = max(len(str(header)), *(len(str(row[col - 1] if row[col - 1] is not None else "")) for row in data)) if data else len(header)
            sheet.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 10), 52)
            if header in money_cols:
                for r in range(2, len(data) + 2):
                    sheet.cell(row=r, column=col).number_format = '"$"#,##0.00'
            if header in pct_cols:
                for r in range(2, len(data) + 2):
                    sheet.cell(row=r, column=col).number_format = '0.00"%"'
        sheet.freeze_panes = "C2"
        sheet.auto_filter.ref = sheet.dimensions
        return sheet

    cdm_headers = [
        "Charge Code", "Charge Description", "Patient-Friendly Description", "Department", "Revenue Code", "CPT/HCPCS",
        "Code Type", "Modifier", "Unit Basis", "Setting", "2025 Gross Charge", "2026 Gross Charge", "Change ($)", "Change (%)",
        "2026 Discounted Cash Price", "2026 Payer Min", "2026 Payer Max", "Prior Auth Flag", "Medical Necessity Rule",
        "Status", "Effective Date", "Rate Source", "Line Origin",
    ]
    table("CDM 2026", cdm_headers, rows,
          money_cols={"2025 Gross Charge", "2026 Gross Charge", "Change ($)", "2026 Discounted Cash Price", "2026 Payer Min", "2026 Payer Max"},
          pct_cols={"Change (%)"})
    table("Old CDM 2025", ["Charge Code", "Charge Description", "Department", "Revenue Code", "CPT/HCPCS", "Setting", "2025 Gross Charge",
                           "Rate Source", "2026 Status"],
          [[item["charge_code"], item["description"], item["department"], item["revenue_code"], item["code"],
            "Both" if len(item["settings"]) > 1 else next(iter(item["settings"])), item["price_2025"], item["source"],
            f"Retired - duplicate of {CONSOLIDATE[item['key']]}" if item["key"] in CONSOLIDATE else
            f"Recoded to {CODE_UPDATES[item['code']][0]} (CMS terminated {item['code']})" if item["code"] in CODE_UPDATES
            else "Carried over (+2.6%)"]
           for item in old_rows], money_cols={"2025 Gross Charge"})
    summary = []
    for dept_name in departments:
        dept_rows = [r for r in rows if r[3] == dept_name]
        dept_carried = [r for r in dept_rows if r[22] != "Added 2026"]
        retired = sum(1 for item in old_rows if item["key"] in CONSOLIDATE and item["department"] == dept_name)
        old_sum = sum(r[10] for r in dept_carried)
        new_sum_carried = sum(r[11] for r in dept_carried)
        summary.append([dept_name, len(dept_carried) + retired, len(dept_rows), len(dept_carried), len(dept_rows) - len(dept_carried), retired,
                        round(old_sum, 2) if dept_carried else None, round(new_sum_carried, 2) if dept_carried else None,
                        round((new_sum_carried - old_sum) / old_sum * 100, 2) if old_sum else None, round(sum(r[11] for r in dept_rows), 2)])
    for item in old_rows:  # departments that only had retired rows
        if item["key"] in CONSOLIDATE and item["department"] not in departments:
            summary.append([item["department"], 1, 0, 0, 0, 1, None, None, None, 0])
    summary.append(["All departments", len(old_rows), len(rows), len(carried_rows), len(added), len(CONSOLIDATE),
                    round(old_total, 2), round(new_total_carried, 2), round((new_total_carried - old_total) / old_total * 100, 2), round(total_new, 2)])
    table("Old vs New", ["Department", "Items 2025", "Items 2026", "Carried Over", "Added 2026", "Retired",
                         "2025 Total, Carried Items (1 unit each)", "2026 Total, Carried Items (1 unit each)", "Change, Carried Items (%)",
                         "2026 Total, All Items (1 unit each)"], summary,
          money_cols={"2025 Total, Carried Items (1 unit each)", "2026 Total, Carried Items (1 unit each)", "2026 Total, All Items (1 unit each)"},
          pct_cols={"Change, Carried Items (%)"})
    table("Payer Rates 2026", ["Code", "Description", "Setting", "Payer", "Plan", "Negotiated Rate", "% of Gross", "Method"], payer_rows,
          money_cols={"Negotiated Rate"}, pct_cols={"% of Gross"})
    cms_headers = ["description", "code|1", "code|1|type", "setting", "standard_charge|gross", "standard_charge|discounted_cash",
                   *[f"standard_charge|{payer}|{plan}|negotiated_dollar" for payer, plan, _ in PAYERS],
                   "standard_charge|min", "standard_charge|max", "standard_charge|methodology", "additional_generic_notes"]
    table("Standard Charges (CMS)", cms_headers, cms_rows, money_cols=set(cms_headers[4:-2]))
    table("Code Validation", ["Code / Charge Code", "Code Type", "Department", "NuuCare Description", "Check", "Official CMS HCPCS Description"],
          sorted(checks, key=lambda row: (row[2], row[0])))
    table("Change Log", ["Date", "Change", "Detail"], [
        [EFFECTIVE, "Annual update", "Carried-over gross charges +2.6% (CMS CY 2026 OPPS update), rounded to whole dollars"],
        [EFFECTIVE, "Hospital-level expansion", f"{len(added)} chargeable items added across {len({r[3] for r in added})} departments; "
                                                f"total {len(rows)} items"],
        [EFFECTIVE, "Consolidation", "Duplicate 2025 charge codes retired: " + ", ".join(f"{a} -> {b}" for a, b in CONSOLIDATE.items())],
        [EFFECTIVE, "Settings", "One charge per item applies to inpatient and outpatient encounters, except rooms (inpatient) and "
                                "ED/clinic visits (outpatient)"],
        [EFFECTIVE, "Payer rates", "Service-line factors added to policy-pack contract shares (lab, imaging, procedures, drugs, supplies, rooms)"],
        [EFFECTIVE, "Code validation", f"HCPCS Level II verified against {hcpcs_source}; deleted CPT codes rejected"],
        *[[EFFECTIVE, "Code update", entry] for entry in recoded],
        [EFFECTIVE, "Price transparency", "Discounted cash, payer-specific, min and max standard charges (CMS layout)"],
        [EFFECTIVE, "Flags", "Prior-authorization flags from the prior-auth pack; medical-necessity rules from the claim-edit pack"],
    ])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT)
    print(f"{len(rows)} items ({len(carried_rows)} carried over, {len(added)} added, {len(CONSOLIDATE)} retired) in {len(departments)} departments")
    if len(rows) != TARGET_ITEMS:
        print(f"Note: {len(rows)} items; target is {TARGET_ITEMS}.")
    return OUTPUT


if __name__ == "__main__":
    path = build()
    print(f"Wrote {path}")
