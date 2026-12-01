r"""Build the NuuCare bundling workbook (CMS 2026 bundled-billing rules mapped to the 2026 charge sheet).

    .venv\Scripts\python -m app.scripts.build_bundling_workbook

Output: data/NuuCare_Bundling_Rules_2026.xlsx. Everything comes from the `bundling` rule pack (the same rules the
Billing & RCM screen applies) and the 1,000-item charge sheet; the worked examples are produced by running the engine.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from frontend import bundling

ROOT = Path(__file__).resolve().parents[2]
CHARGE_SHEET = ROOT / "data" / "NuuCare_Charge_Sheet_2026.xlsx"
OUTPUT = ROOT / "data" / "NuuCare_Bundling_Rules_2026.xlsx"
HEADER_FILL = PatternFill("solid", fgColor="4B2E83")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TITLE_FONT = Font(bold=True, size=14, color="4B2E83")
ECFR = {
    "TEAM": "https://www.ecfr.gov/current/title-42/chapter-IV/subchapter-H/part-512/subpart-E",
    "3-day": "https://www.ecfr.gov/current/title-42/chapter-IV/subchapter-B/part-412/subpart-A/section-412.2",
    "OPPS": "https://www.ecfr.gov/current/title-42/chapter-IV/subchapter-B/part-419/subpart-A/section-419.2",
}


def _sheet_items() -> dict[str, dict]:
    cdm = pd.read_excel(CHARGE_SHEET, sheet_name="CDM 2026", dtype=str, keep_default_na=False)
    return {row["CPT/HCPCS"] or row["Charge Code"]: row for row in cdm.to_dict("records")}


def _examples() -> list[list]:
    """The same surgery and follow-up X-ray under three payer arrangements, as the engine bills them."""
    surgery_day = date(2026, 11, 10)
    xray_day = surgery_day + timedelta(days=14)
    history = [{"encounter_id": "ENC-TKA", "code": "27447", "date": surgery_day, "inpatient": False, "discharge": None,
                "dx": ["M17.11"], "charge": 30000.0, "source": "example"}]
    visit = [{"code": "99213", "description": "Established patient visit", "charge": 323.0, "dx": ["M17.11"]},
             {"code": "73560", "description": "Knee X-ray, 1-2 views", "charge": 421.0, "dx": ["M17.11"]}]
    rows = []
    for label, payer_class, payer in (("Medicare fee-for-service (TEAM hospital)", "Medicare", "Medicare"),
                                      ("Commercial case-rate contract", "Commercial", "Athena Health Insurance"),
                                      ("Commercial fee-for-service", "Commercial", "Blue Cross Blue Shield")):
        plan = bundling.evaluate(visit, service_date=xray_day, payer_class=payer_class, payer_name=payer, dx_codes=["M17.11"],
                                 history=history, item_lookup=lambda code: None)
        for line in plan["lines"]:
            if line.get("bundled"):
                result = f"Bundled - $0 (CO-97): {line['bundled']}"
            elif line.get("episode"):
                result = f"Paid fee-for-service; counted in the {line['episode']} episode"
            else:
                result = "Separately payable"
            rows.append([label, payer, f"Total knee replacement (27447) on {surgery_day:%d %b %Y}; visit on day 15",
                         line["code"], line["description"], line["charge"], result])
        for finding in plan["findings"]:
            rows.append([label, payer, "", finding["code"], finding["rule"], "", f"{finding['effect']}: {finding['detail']} [{finding['citation']}]"])
    return rows


def build() -> Path:
    cfg = bundling.pack()
    items = _sheet_items()
    desc = lambda code: (items.get(code) or {}).get("Charge Description", "")  # noqa: E731
    workbook = Workbook()
    readme = workbook.active
    readme.title = "README"
    lines = [
        ("NuuCare Bundled Billing Rules 2026", TITLE_FONT),
        (f"Rule pack version {cfg['version']} · effective {cfg['effective']} · built {date.today().isoformat()} · "
         f"mapped to the {len(items):,}-item 2026 charge sheet", None),
        ("", None),
        ("What bundling means", Font(bold=True)),
        ("Several services are paid as one: the bundled service keeps its charge but has no separate payment (allowed $0, CARC CO-97).", None),
        ("", None),
        ("Rules in this workbook (and applied automatically on the Billing & RCM screen)", Font(bold=True)),
        ("1. TEAM episodes (CMS, mandatory in selected areas from 1 Jan 2026): hip/knee replacement, hip/femur fracture surgery, spinal", None),
        ("   fusion, CABG and major bowel surgery. One 30-day episode after discharge; Medicare pays each claim, then reconciles total", None),
        ("   episode spend against one target price. Example: an X-ray 2 weeks after a knee replacement is part of the episode.", None),
        ("2. Global surgical package: the surgeon's procedure payment includes pre-op (day before / day of), related post-op visits", None),
        ("   (90 days major, 10 days minor) and uncomplicated follow-up. Post-op visits are reported as 99024 ($0).", None),
        ("   Diagnostic tests, including post-op X-rays, are NOT in the global package and stay payable.", None),
        ("3. 3-day payment window: outpatient diagnostic and related services in the 3 days before an inpatient admission go on the", None),
        ("   inpatient claim and are paid inside the MS-DRG.", None),
        ("4. OPPS packaging (Medicare outpatient): image guidance, contrast, add-ons, sedation, observation, supplies, devices, room", None),
        ("   time, low-cost drugs, and labs billed with another service have no separate payment.", None),
        ("5. NCCI procedure-to-procedure edits and lab panels: a component billed with its comprehensive code or panel is included;", None),
        ("   all components of a panel are auto-mapped to the panel code.", None),
        ("6. Case rates: commercial bundled-payment contracts pay one rate for the procedure and the hospital services in the window.", None),
        ("", None),
        ("Official sources (retrieved from eCFR on 2026-12-01)", Font(bold=True)),
        (f"42 CFR 512.525 and 512.505 (TEAM): {ECFR['TEAM']}", None),
        (f"42 CFR 412.2(c)(5) (3-day payment window): {ECFR['3-day']}", None),
        (f"42 CFR 419.2(b) (OPPS packaged costs): {ECFR['OPPS']}", None),
        ("CMS Medicare Claims Processing Manual ch.12 s.40 and MLN907166 (global surgery); CMS NCCI Policy Manual (PTP edits)", None),
        ("", None),
        ("Notes", Font(bold=True)),
        ("Global days are curated per code from the PFS relative value file convention; verify against the current CMS RVU file.", None),
        ("The NCCI pairs are a curated subset for codes on this charge sheet; production loads the CMS quarterly NCCI PTP files.", None),
        ("TEAM target prices are hospital-specific and sent by CMS to participants; the prices shown are illustrative.", None),
        ("Case-rate contracts are synthetic demo contracts. Inpatient TEAM anchors are recognised from the surgical CPT (no MS-DRG grouper).", None),
    ]
    for text, font in lines:
        readme.append([text])
        if font:
            readme.cell(row=readme.max_row, column=1).font = font
    readme.column_dimensions["A"].width = 130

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

    team = cfg["team"]
    table("TEAM Episodes", ["Category", "Episode", "Inpatient anchor MS-DRGs", "Outpatient anchor HCPCS", "Inpatient CPT recognised by NuuCare",
                            "Episode window", "Payer", "Model period", "Illustrative target price (outpatient)", "Illustrative target price (inpatient)"],
          [[c["id"], c["name"], ", ".join(c["ms_drgs"]) + (f"; from 1 Oct 2026 also {', '.join(c['ms_drgs_from_2026_10_01'])}" if c.get("ms_drgs_from_2026_10_01") else ""),
            ", ".join(c["hcpcs"]) or "Inpatient only", ", ".join(c["inpatient_cpt"]),
            "Admission/anchor procedure to day 30 after discharge (discharge day = day 1)", "Medicare fee-for-service",
            f"{team['start']} to {team['end']}", c["illustrative_target_price"].get("outpatient"), c["illustrative_target_price"].get("inpatient")]
           for c in team["categories"]],
          money={"Illustrative target price (outpatient)", "Illustrative target price (inpatient)"})
    table("TEAM Included-Excluded", ["Type", "Item (42 CFR 512.525(e)-(f))"],
          [["Included", item] for item in ["Physicians' services", "Inpatient hospital services, including readmissions", "IPF, LTCH and IRF services",
                                           "SNF and home health services", "Hospital outpatient services and outpatient therapy",
                                           "Clinical laboratory services", "DME", "Part B drugs and biologicals (except exclusions)", "Hospice services"]]
          + [["Excluded", item] for item in team["excluded"]])
    surgical = sorted(code for code in cfg["global_surgery"]["days"])
    periods = cfg["global_surgery"]["periods"]
    table("Global Surgery", ["CPT", "Description (2026 charge sheet)", "Department", "Global days", "Period", "Pre-op days included",
                             "Post-op days included", "Related post-op visit reported as"],
          [[code, desc(code), (items.get(code) or {}).get("Department", ""), days, periods[days]["label"], periods[days]["preop_days"],
            periods[days]["postop_days"], cfg["global_surgery"]["postop_visit_code"]["code"] if days in {"010", "090", "MMM"} else ""]
           for code in surgical for days in [cfg["global_surgery"]["days"][code]]])
    gs = cfg["global_surgery"]
    table("Global Package Rules", ["Type", "Rule"],
          [["Included in the package", item] for item in gs["included"]] + [["Not included (separately payable)", item] for item in gs["excluded"]]
          + [[f"Modifier {mod}", text] for mod, text in gs["modifiers"].items()])
    table("NCCI PTP Edits", ["Column 1 (comprehensive)", "Column 1 description", "Column 2 (included)", "Column 2 description", "Modifier indicator",
                             "Meaning", "Reason"],
          [[c1, desc(c1), c2, desc(c2), ind, "Never paid together" if ind == "0" else "Paid together only with 59/XE/XS/XP/XU when distinct", reason]
           for c1, c2, ind, reason in cfg["ncci_pairs"]["pairs"]])
    table("Lab Panels", ["Panel", "Panel name", "Panel charge 2026", "Component", "Component description", "Component charge 2026"],
          [[panel, spec["name"], (items.get(panel) or {}).get("2026 Gross Charge", ""), comp, desc(comp), (items.get(comp) or {}).get("2026 Gross Charge", "")]
           for panel, spec in cfg["lab_panels"].items() if not panel.startswith("_") for comp in spec["components"]])
    packaged = []
    for key, row in items.items():
        cat = bundling.opps_category({"code": row["CPT/HCPCS"], "charge_code": row["Charge Code"]})
        if cat:
            packaged.append([row["CPT/HCPCS"] or "(revenue code)", row["Charge Code"], row["Charge Description"], row["Department"], cat["label"],
                             f"42 CFR {cat['cfr']}", "Only when billed with another outpatient service" if cat.get("conditional") else "Always (Medicare/MA outpatient)"])
    table("OPPS Packaging", ["Code", "Charge code", "Description", "Department", "Packaging category", "Regulation", "When"], sorted(packaged, key=lambda r: (r[4], r[0])))
    window = cfg["three_day_window"]
    classification = []
    for key, row in items.items():
        code = row["CPT/HCPCS"]
        if not code:
            continue
        if code in set(window["excluded_codes"]) or code.startswith(tuple(window["excluded_prefixes"])):
            status = "Excluded (ambulance / maintenance dialysis)"
        elif bundling.is_diagnostic(code, row["Department"]):
            status = "Diagnostic: always moves to the inpatient claim"
        else:
            status = "Non-diagnostic: moves only if related to the admission (else condition code 51)"
        classification.append([code, row["Charge Description"], row["Department"], status])
    table("3-Day Window", ["Code", "Description", "Department", "If done 0-3 days before a Medicare inpatient admission"], sorted(classification))
    table("Case Rates", ["Payer", "Episode", "Anchor codes", "One rate (synthetic)", "Window (days)", "Effect"],
          [[c["payer_match"].title(), c["category"], ", ".join(c["anchors"]), c["rate"], c["window_days"],
            "Anchor claim allowed = case rate; later hospital claims in the window paid $0 (CO-97)"] for c in cfg["case_rates"]["contracts"]],
          money={"One rate (synthetic)"})
    table("Worked Examples", ["Scenario", "Payer", "Situation", "Code", "Line / rule", "Charge", "How NuuCare bills it"], _examples(), money={"Charge"})
    table("Change Log", ["Date", "Change"], [
        [cfg["effective"], "TEAM episodes added from 42 CFR 512.525 (first performance year 2026)"],
        [cfg["effective"], "3-day payment window and OPPS packaging rules from 42 CFR 412.2(c)(5) and 419.2(b)"],
        [cfg["effective"], f"Global surgery days for {len(surgical)} procedure codes on the 2026 charge sheet"],
        [cfg["effective"], f"{len(cfg['ncci_pairs']['pairs'])} NCCI PTP pairs and {len([k for k in cfg['lab_panels'] if not k.startswith('_')])} lab panels"],
        [cfg["effective"], "Bundled lines adjudicate at $0 allowed with CARC CO-97; auto-mapping to panels and 99024"],
    ])
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(OUTPUT)
    print(f"Wrote {OUTPUT}: {len(packaged)} packaged codes, {len(surgical)} global-surgery codes, "
          f"{len(cfg['ncci_pairs']['pairs'])} NCCI pairs")
    return OUTPUT


if __name__ == "__main__":
    build()
