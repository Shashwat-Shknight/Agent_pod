"""Charge sheet viewer: the 2025 chargemaster next to the 2026 charge sheet, with downloads."""

from __future__ import annotations

from functools import lru_cache

import pandas as pd
import streamlit as st

from frontend.chargemaster import CHARGE_SHEET_PATH, PROJECT_ROOT, charge_sheet_active
from frontend.ui.components import badge, card_title, render_tiles

OLD_SHEET_PATH = PROJECT_ROOT / "Hospital_IPD_OPD_Charges_Athena_Care_Gap.xlsx"
CDM_COLUMNS = ["Charge Code", "Charge Description", "Department", "Revenue Code", "CPT/HCPCS", "Unit Basis", "Setting",
               "2025 Gross Charge", "2026 Gross Charge", "Change (%)", "2026 Discounted Cash Price",
               "2026 Payer Min", "2026 Payer Max", "Prior Auth Flag", "Status", "Line Origin"]


@lru_cache(maxsize=2)
def _workbook(mtime: float) -> dict[str, pd.DataFrame]:
    sheets = pd.read_excel(CHARGE_SHEET_PATH, sheet_name=None)  # empty cells stay blank (NaN), numbers stay numeric
    return {name: frame for name, frame in sheets.items()}


def workbook() -> dict[str, pd.DataFrame]:
    if not CHARGE_SHEET_PATH.exists():
        return {}
    return _workbook(CHARGE_SHEET_PATH.stat().st_mtime)


def render_charge_sheet(key: str = "charge_sheet"):
    sheets = workbook()
    with st.container(border=True):
        card_title(
            "Charge sheet · 2025 vs 2026",
            "One row per chargeable item · CMS price-transparency layout (gross, cash, payer-specific, min, max)",
            trailing=badge("2026 sheet in use" if charge_sheet_active() else "2025 chargemaster in use",
                           "green" if charge_sheet_active() else "amber"),
        )
        if not sheets:
            st.info("The 2026 charge sheet has not been built yet. Run: python -m app.scripts.build_charge_sheet_2026")
            return
        cdm = sheets.get("CDM 2026", pd.DataFrame())
        old_prices = pd.to_numeric(cdm.get("2025 Gross Charge"), errors="coerce")
        new_prices = pd.to_numeric(cdm.get("2026 Gross Charge"), errors="coerce").fillna(0)
        carried = old_prices.notna()
        old_total, carried_new_total = old_prices[carried].sum(), new_prices[carried].sum()
        render_tiles([
            ("Chargeable items", f"{len(cdm):,}"),
            ("Departments", cdm["Department"].nunique() if "Department" in cdm else 0),
            ("Carried over / added", f"{int(carried.sum())} / {int((~carried).sum())}"),
            ("Price change, carried items", f"{(carried_new_total / old_total - 1):+.2%}" if old_total else "—"),
            ("2026 total (1 unit each)", f"${new_prices.sum():,.0f}"),
            ("Effective", str(cdm["Effective Date"].iloc[0]) if "Effective Date" in cdm and len(cdm) else "—"),
        ])
        search = st.text_input("Search code or description", key=f"{key}_search", placeholder="e.g. 99213, MRI, A1C")
        new_tab, old_tab, compare_tab, payer_tab, check_tab, log_tab = st.tabs(
            ["2026 charge sheet (new)", "2025 chargemaster (old)", "Old vs new by department", "Payer rates 2026",
             "Code validation", "What changed"])

        def filtered(frame):
            if not search.strip() or frame.empty:
                return frame
            text = frame.fillna("").astype(str).agg(" ".join, axis=1).str.lower()
            return frame[text.str.contains(search.strip().lower(), regex=False)]

        with new_tab:
            st.dataframe(filtered(cdm[[c for c in CDM_COLUMNS if c in cdm.columns]]), hide_index=True, width="stretch")
        with old_tab:
            st.dataframe(filtered(sheets.get("Old CDM 2025", pd.DataFrame())), hide_index=True, width="stretch")
        with compare_tab:
            st.dataframe(sheets.get("Old vs New", pd.DataFrame()), hide_index=True, width="stretch")
        with payer_tab:
            rates = sheets.get("Payer Rates 2026", pd.DataFrame())
            payers = sorted(rates["Payer"].unique()) if "Payer" in rates else []
            chosen = st.selectbox("Payer", payers, key=f"{key}_payer") if payers else None
            st.dataframe(filtered(rates[rates["Payer"] == chosen] if chosen else rates), hide_index=True, width="stretch")
        with check_tab:
            checks = sheets.get("Code Validation", pd.DataFrame())
            if not checks.empty:
                summary = checks["Check"].astype(str).str.split(";").str[0].value_counts()
                st.caption(" · ".join(f"{label}: {count}" for label, count in summary.items()))
            st.dataframe(filtered(checks), hide_index=True, width="stretch")
        with log_tab:
            st.dataframe(sheets.get("Change Log", pd.DataFrame()), hide_index=True, width="stretch")
            readme = sheets.get("README", pd.DataFrame())
            if not readme.empty:
                st.caption(" ".join(str(value) for value in readme.iloc[:, 0].tolist() if str(value).strip())[:900])
        with st.container(horizontal=True, gap="small"):
            st.download_button("Download 2026 charge sheet (Excel)", data=CHARGE_SHEET_PATH.read_bytes(),
                               file_name=CHARGE_SHEET_PATH.name, icon=":material/download:", key=f"{key}_dl_new",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if OLD_SHEET_PATH.exists():
                st.download_button("Download 2025 chargemaster (Excel)", data=OLD_SHEET_PATH.read_bytes(),
                                   file_name=OLD_SHEET_PATH.name, icon=":material/download:", key=f"{key}_dl_old",
                                   mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
