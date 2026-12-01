r"""Build the NuuCare smart bundled billing workbook: item-by-item vs package pricing and the lowest compliant price.

    .venv\Scripts\python -m app.scripts.build_package_workbook

Output: data/NuuCare_Smart_Bundled_Billing_2026.xlsx. Everything comes from the `billing_packages` rule pack (the
same rules the Billing & RCM screen and the Package & Price Advisor apply) and the 2026 charge sheet; the worked
examples are produced by running the pricing engine.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.rcm import bundling, pricing
from app.rcm import engine as rcm

ROOT = Path(__file__).resolve().parents[2]
CHARGE_SHEET = ROOT / "data" / "NuuCare_Charge_Sheet_2026.xlsx"
OUTPUT = ROOT / "data" / "NuuCare_Smart_Bundled_Billing_2026.xlsx"
HEADER_FILL = PatternFill("solid", fgColor="0F6E56")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TITLE_FONT = Font(bold=True, size=14, color="0F6E56")
DOS = date(2026, 12, 2)


def _prices() -> dict[str, dict]:
    cdm = pd.read_excel(CHARGE_SHEET, sheet_name="CDM 2026", dtype=str, keep_default_na=False)
    return {row["CPT/HCPCS"]: row for row in cdm.to_dict("records") if row["CPT/HCPCS"]}


def _coverage(payer: str, plan: str, deductible: float, copay: float) -> dict:
    return {"Payer_Name": payer, "Plan_Type": plan, "Member_ID": "DEMO", "Status": "Active", "Effective_Date": "2026-01-01",
            "Termination_Date": "2027-12-31", "Annual_Deductible_USD": deductible, "Copay_USD": copay}


SCENARIOS = (
    ("Self-pay diabetes visit", None, ["99213", "83036", "80053", "82043", "36415"], "E11.9", None, False),
    ("Self-pay short visit (package costs more)", None, ["99212", "83036"], "E11.9", None, False),
    ("Self-pay wellness check + knee MRI (two packages)", None, ["99396", "80053", "80061", "85025", "73721"], "M17.11", 45, False),
    ("Self-pay diabetes visit, financial assistance", None, ["99213", "83036", "80053", "82043", "36415"], "E11.9", None, True),
    ("Summit Commercial diabetes visit (contracted package rate)", ("Summit Commercial", "HMO", 500, 0),
     ["99213", "83036", "80053", "82043", "36415"], "E11.9", None, False),
    ("Care Gap knee MRI (contracted package rate)", ("Care Gap Health", "PPO", 1000, 20), ["73721", "99213"], "M17.11", None, False),
    ("Athena knee MRI, deductible not met (patient election)", ("Athena Health Insurance", "PPO", 1500, 20), ["73721", "99213"], "M17.11", None, False),
    ("Medicare Advantage diabetes visit (packages not allowed)", ("Northstar Medicare Advantage", "Medicare Advantage", 1000, 20),
     ["99213", "83036", "80053", "82043", "36415"], "E11.9", None, False),
)


def _examples(prices: dict[str, dict]) -> tuple[list[list], list[list]]:
    summary, lines_out = [], []
    for label, cov, codes, dx, age, fap in SCENARIOS:
        benefits = rcm.plan_benefits(_coverage(*cov) if cov else None, DOS)
        lines = [{"code": code, "description": prices[code]["Charge Description"], "charge": float(prices[code]["2026 Gross Charge"]),
                  "dx": [dx]} for code in codes]
        plan = bundling.evaluate(lines, service_date=DOS, payer_class=benefits["payer_class"], payer_name=benefits["payer"], dx_codes=[dx],
                                 item_lookup=lambda code: None)
        result = pricing.compare(plan["lines"], benefits=benefits, service_date=DOS, age=age, primary_dx=dx, fap_eligible=fap)
        best = pricing.option_by_id(result, result["recommended"])
        itemized = pricing.option_by_id(result, "itemized")
        choice = pricing.option_by_id(result, result["patient_choice"]) if result["patient_choice"] else None
        summary.append([label, benefits["payer"], benefits["payer_class"], " ".join(codes), sum(line["charge"] for line in lines),
                        itemized["patient"], best["label"], best["patient"], result["savings"]["patient"], best["hospital"],
                        f"{choice['label']}: {choice['patient']:,.2f} (saves {choice['patient_saves']:,.2f})" if choice else "",
                        result["summary"]])
        for option in result["options"]:
            for line in option["lines"]:
                lines_out.append([label, option["label"], "Recommended" if option["id"] == result["recommended"] else
                                  "Patient election" if option["requires_election"] else "Compliant" if option["compliant"] else "Not compliant",
                                  line["code"], line["description"], line["charge"], line["allowed"], line["payer"], line["patient"],
                                  line["package"], " ".join(line["carc"])])
    return summary, lines_out


def build() -> Path:
    cfg = pricing.pack()
    prices = _prices()
    workbook = Workbook()
    readme = workbook.active
    readme.title = "README"
    text = [
        ("NuuCare Smart Bundled Billing 2026", TITLE_FONT),
        (f"Rule pack billing_packages {cfg['version']} · effective {cfg['effective']} · built {date.today().isoformat()} · "
         f"prices from the {len(prices):,}-code 2026 charge sheet", None),
        ("", None),
        ("What it does (Billing & RCM screen, Package & Price Advisor, and the /rcm/pricing API)", Font(bold=True)),
        ("1. Maps the coded services to the 2026 chargemaster and applies the CMS bundling rules (NCCI, panels, global surgery, OPPS, TEAM).", None),
        ("2. Compares billing each service with every hospital package that fits (several non-overlapping packages may combine).", None),
        ("3. Checks each option against the payer: self-pay may buy any package; a commercial plan only through a contracted package", None),
        ("   rate (then it is the only compliant way to bill); Medicare, Medicare Advantage, Medicaid and TRICARE never use packages.", None),
        ("4. Recommends the lowest compliant price for the patient (ties: higher hospital revenue), and offers an insured patient the", None),
        ("   option to pay a cheaper package price in full with the plan not billed (45 CFR 164.522(a)(1)(vi)).", None),
        ("5. Backs the price with payer evidence: the 271 eligibility answer, prior claims, and what the payer allowed on past 835s.", None),
        ("6. Caps the price at AGB for financial-assistance patients and quotes self-pay prices in a good faith estimate.", None),
        ("", None),
        ("Sources", Font(bold=True)),
        *[(source, None) for source in cfg["sources"]],
    ]
    for line, font in text:
        readme.append([line])
        if font:
            readme.cell(row=readme.max_row, column=1).font = font
    readme.column_dimensions["A"].width = 140

    def table(name, headers, data, money=()):
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        for row in data:
            sheet.append(row)
        for col, header in enumerate(headers, start=1):
            cell = sheet.cell(row=1, column=col)
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            width = max([len(str(header))] + [len(str(row[col - 1] if row[col - 1] is not None else "")) for row in data]) if data else len(header)
            sheet.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 10), 70)
            if header in money:
                for r in range(2, len(data) + 2):
                    sheet.cell(row=r, column=col).number_format = '"$"#,##0.00'
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions

    catalog = []
    for package_id, spec in pricing.packages().items():
        typical = spec.get("typical_services") or []
        gross = sum(float(prices[code]["2026 Gross Charge"]) for code in typical if code in prices)
        cash = sum(float(prices[code]["2026 Discounted Cash Price"]) for code in typical if code in prices)
        catalog.append([package_id, spec["name"], spec.get("category", ""), "/".join(spec.get("setting") or []),
                        "; ".join(f"{group['label']}: {' / '.join(group['any'])}" for group in spec.get("required") or []),
                        " ".join(spec.get("included") or []), spec["price"], " ".join(typical), gross, cash, round(cash - spec["price"], 2),
                        f"{spec['age'][0]}-{spec['age'][1]}" if spec.get("age") else "Any", spec.get("frequency_days"),
                        " to ".join(spec.get("valid") or []), "Yes" if spec.get("shoppable") else "", spec.get("basis", ""), spec.get("patient_text", "")])
    table("Package Catalog", ["Package", "Name", "Category", "Setting", "Required (one of each)", "Also included if performed", "Package price",
                              "Typical services", "Typical gross charges", "Typical discounted cash", "Self-pay saves (typical)", "Ages",
                              "Once per (days)", "Valid", "CMS shoppable", "Clinical basis", "What the patient is told"], catalog,
          money={"Package price", "Typical gross charges", "Typical discounted cash", "Self-pay saves (typical)"})
    table("Payer Package Rates", ["Payer (contains)", "Package", "Package name", "Contracted rate", "Contract"],
          [[entry["payer_match"].title(), entry["package"], pricing.packages()[entry["package"]]["name"], entry["rate"], entry["label"]]
           for entry in cfg["payer_package_rates"]["rates"]], money={"Contracted rate"})
    table("Payer Rules", ["Payer class", "Hospital packages", "Why", "Source"],
          [[klass, {"allowed": "Allowed", "contract": "Only via a contracted package rate", "never": "Never"}[rule["packages"]], rule["text"], rule["citation"]]
           for klass, rule in cfg["payer_classes"].items()])
    table("Compliance Rules", ["Rule", "Title", "What it checks", "Source"],
          [[rule_id, meta["title"], meta["text"], meta["citation"]] for rule_id, meta in cfg["rules"].items()]
          + [["Election", "Patient pays, plan not billed", cfg["self_pay_election"]["text"] + " " + " ".join(cfg["self_pay_election"]["caveats"]),
              cfg["self_pay_election"]["citation"]],
             ["AGB", "Amounts generally billed", cfg["agb"]["method"], cfg["agb"]["citation"]]])
    summary, lines = _examples(prices)
    table("Worked Examples", ["Scenario", "Payer", "Payer class", "Services", "Gross charges", "Item by item: patient pays", "Recommended",
                              "Patient pays", "Patient saves", "Hospital expected", "Patient election (if offered)", "Why"], summary,
          money={"Gross charges", "Item by item: patient pays", "Patient pays", "Patient saves", "Hospital expected"})
    table("Example Lines", ["Scenario", "Pricing option", "Status", "Code", "Service", "Charge", "Allowed / price", "Plan pays", "Patient",
                            "Package", "Adjustment codes"], lines, money={"Charge", "Allowed / price", "Plan pays", "Patient"})
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT)
    print(f"Wrote {OUTPUT}: {len(catalog)} packages, {len(cfg['payer_package_rates']['rates'])} payer package rates, {len(summary)} worked examples")
    return OUTPUT


if __name__ == "__main__":
    build()
