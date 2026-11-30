"""Build the 2026 charge sheet (CDM) from the 2025 hospital chargemaster, with old and new prices side by side.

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

import json
import re
from datetime import date
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.rules import packs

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


def _payer_rate(item: dict, contract_key: str, policy: dict) -> tuple[float, str]:
    learned = item.get("learned") or {}
    for payer, ratio in learned.items():
        if contract_key in payer:
            return ratio, "Hospital expected-allowed lines (2025 contract share)"
    for contract in policy.get("payer_contracts_fallback") or []:
        if contract["match"] == contract_key:
            return contract["allowed_rate"], contract["label"]
    if contract_key in policy["payer_classes"]:
        return policy["payer_classes"][contract_key]["allowed_rate"], f"{contract_key} default (policy pack)"
    return policy["payer_classes"]["Commercial"]["allowed_rate"], "Commercial default (policy pack)"


def build() -> Path:
    policy = packs.load_pack("rcm_policy")
    cash_share = 1.0 - float((policy.get("self_pay") or {}).get("uninsured_discount", 0.0))
    items = sorted(_old_items().values(), key=lambda item: (item["department"], item["key"]))
    rows, payer_rows, cms_rows = [], [], []
    for item in items:
        old = item["price_2025"]
        new = float(round(old * (1 + UPDATE_RATE)))
        setting = "Both" if len(item["settings"]) > 1 else next(iter(item["settings"]))
        rates = {}
        for payer, plan, key in PAYERS:
            share, method = _payer_rate(item, key, policy)
            rates[(payer, plan)] = round(new * share, 2)
            payer_rows.append([item["key"], item["description"], setting, payer, plan, rates[(payer, plan)], round(share * 100, 1), method])
        rows.append([
            item["charge_code"], item["description"], item["friendly"] or item["description"], item["department"],
            item["revenue_code"], item["code"], _code_type(item["code"]) if item["code"] else "CDM", item["modifier"],
            item["unit"], setting, old, new, round(new - old, 2), round((new - old) / old * 100, 2), round(new * cash_share, 2),
            min(rates.values()), max(rates.values()), item["prior_auth"] or "No", item["necessity"] or "", "Active", EFFECTIVE, item["source"],
        ])
        cms_rows.append([
            item["description"], item["code"] or item["charge_code"], _code_type(item["code"]) if item["code"] else "CDM",
            setting.lower(), new, round(new * cash_share, 2), *[rates[(payer, plan)] for payer, plan, _ in PAYERS],
            min(rates.values()), max(rates.values()), "percent of total billed charges",
            "Synthetic demo rates; payer amounts = contracted share x 2026 gross charge",
        ])

    workbook = Workbook()
    readme = workbook.active
    readme.title = "README"
    lines = [
        ("NuuCare Charge Sheet 2026", SECTION_FONT),
        (f"Effective {EFFECTIVE} · {len(rows)} chargeable items · built {date.today().isoformat()}", None),
        ("", None),
        ("Methodology", Font(bold=True)),
        ("1. Start from the 2025 hospital chargemaster: OPD and IPD charge lines, CDM Master and the supplemental CDM.", None),
        ("2. 2026 gross charge = 2025 gross charge x 1.026, rounded to the whole dollar.", None),
        ("   Basis: CMS CY 2026 OPPS final rule, +2.6% payment update (3.3% market basket - 0.7% productivity).", None),
        ("3. Payer-specific negotiated rates keep each payer's contracted share of charges:", None),
        ("   Athena and Care Gap: learned per item from the hospital's 2025 expected-allowed lines.", None),
        ("   Other payers: contract rates from the RCM policy pack (app/rules/packs/rcm_policy.json).", None),
        (f"4. Discounted cash price = gross x {cash_share:.0%} (uninsured self-pay discount from the policy pack).", None),
        ("5. De-identified minimum / maximum = lowest / highest payer-specific negotiated rate.", None),
        ("", None),
        ("Sheets", Font(bold=True)),
        ("CDM 2026 - new prices with 2025 comparison, cash price, payer min/max, prior-auth and medical-necessity flags", None),
        ("Old CDM 2025 - the 2025 prices as listed in the hospital chargemaster", None),
        ("Old vs New - change by department", None),
        ("Payer Rates 2026 - negotiated rate for every item and payer", None),
        ("Standard Charges (CMS) - CMS hospital price-transparency layout (45 CFR 180.50)", None),
        ("", None),
        ("Sources", Font(bold=True)),
        ("CMS, CY 2026 Hospital Outpatient Prospective Payment System final rule fact sheet (Nov 21, 2025)", None),
        ("CMS Hospital Price Transparency: standard charges file requirements (45 CFR 180.50)", None),
        ("Hospital_IPD_OPD_Charges_Athena_Care_Gap.xlsx (2025 chargemaster) and data/supplemental_cdm.json", None),
        ("", None),
        ("All prices are synthetic demo values for the NuuCare proof of concept. Hospitals set their own chargemaster prices.", Font(italic=True, color="5B7C8D")),
    ]
    for text, font in lines:
        readme.append([text])
        if font:
            readme.cell(row=readme.max_row, column=1).font = font
    readme.column_dimensions["A"].width = 120

    def table(name: str, headers: list[str], data: list[list], money_cols=(), pct_cols=()):
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        for row in data:
            sheet.append(row)
        for col, header in enumerate(headers, start=1):
            cell = sheet.cell(row=1, column=col)
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            width = max(len(str(header)), *(len(str(row[col - 1])) for row in data)) if data else len(header)
            sheet.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 10), 48)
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
        "Status", "Effective Date", "Rate Source",
    ]
    table("CDM 2026", cdm_headers, rows,
          money_cols={"2025 Gross Charge", "2026 Gross Charge", "Change ($)", "2026 Discounted Cash Price", "2026 Payer Min", "2026 Payer Max"},
          pct_cols={"Change (%)"})
    table("Old CDM 2025", ["Charge Code", "Charge Description", "Department", "Revenue Code", "CPT/HCPCS", "Setting", "2025 Gross Charge", "Rate Source"],
          [[r[0], r[1], r[3], r[4], r[5], r[9], r[10], r[21]] for r in rows], money_cols={"2025 Gross Charge"})
    by_department: dict[str, list] = {}
    for r in rows:
        by_department.setdefault(r[3] or "Unassigned", []).append(r)
    summary = [[dept, len(items_), round(sum(i[10] for i in items_), 2), round(sum(i[11] for i in items_), 2),
                round((sum(i[11] for i in items_) - sum(i[10] for i in items_)) / sum(i[10] for i in items_) * 100, 2)]
               for dept, items_ in sorted(by_department.items())]
    total_old, total_new = sum(r[10] for r in rows), sum(r[11] for r in rows)
    summary.append(["All departments", len(rows), round(total_old, 2), round(total_new, 2), round((total_new - total_old) / total_old * 100, 2)])
    table("Old vs New", ["Department", "Items", "2025 Total Gross (1 unit each)", "2026 Total Gross (1 unit each)", "Change (%)"], summary,
          money_cols={"2025 Total Gross (1 unit each)", "2026 Total Gross (1 unit each)"}, pct_cols={"Change (%)"})
    table("Payer Rates 2026", ["Code", "Description", "Setting", "Payer", "Plan", "Negotiated Rate", "% of Gross", "Method"], payer_rows,
          money_cols={"Negotiated Rate"}, pct_cols={"% of Gross"})
    cms_headers = ["description", "code|1", "code|1|type", "setting", "standard_charge|gross", "standard_charge|discounted_cash",
                   *[f"standard_charge|{payer}|{plan}|negotiated_dollar" for payer, plan, _ in PAYERS],
                   "standard_charge|min", "standard_charge|max", "standard_charge|methodology", "additional_generic_notes"]
    table("Standard Charges (CMS)", cms_headers, cms_rows, money_cols=set(cms_headers[4:-2]))
    table("Change Log", ["Date", "Change", "Detail"], [
        [EFFECTIVE, "Annual update", "All gross charges +2.6% (CMS CY 2026 OPPS update), rounded to whole dollars"],
        [EFFECTIVE, "Consolidation", "OPD, IPD, CDM Master and supplemental CDM merged into one sheet with one row per item"],
        [EFFECTIVE, "Price transparency", "Discounted cash, payer-specific, min and max standard charges added (CMS layout)"],
        [EFFECTIVE, "Flags", "Prior-authorization and medical-necessity flags carried from the CDM Master"],
    ])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT)
    return OUTPUT


if __name__ == "__main__":
    path = build()
    print(f"Wrote {path}")
