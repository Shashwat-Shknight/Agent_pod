"""Denial vocabulary: CARC/RARC catalog, root causes, appeal windows and timely-filing limits.

Every adjustment code on an 835 is classified once, here, from the ``rcm_denials`` rule pack, so the
denial queue, the analytics and the risk model all speak the same language.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from app.rules import packs


def pack() -> dict[str, Any]:
    return packs.load_pack("rcm_denials")


def _policy_text() -> dict[str, str]:
    try:
        return packs.load_pack("rcm_policy").get("carc_text") or {}
    except packs.RulePackError:
        return {}


def normalize(code: str) -> str:
    """'co 197', 'CO197', '197' -> 'CO-197' (a bare number is a contractual obligation)."""
    text = str(code or "").strip().upper().replace(" ", "").replace("_", "-")
    if not text:
        return ""
    if "-" in text:
        return text
    for group in ("CO", "PR", "OA", "PI", "CR"):
        if text.startswith(group) and len(text) > len(group):
            return f"{group}-{text[len(group):]}"
    return f"CO-{text}" if text[0].isdigit() else text


def describe(code: str) -> dict[str, Any]:
    """Everything the screens and models need about one adjustment code."""
    key = normalize(code)
    entry = (pack().get("carc") or {}).get(key) or {}
    group = key.split("-", 1)[0] if "-" in key else ""
    root = entry.get("root_cause")
    cause = (pack().get("root_causes") or {}).get(root or "", {})
    return {
        "code": key,
        "group": group,
        "group_text": (pack().get("group_codes") or {}).get(group, ""),
        "text": entry.get("text") or _policy_text().get(key) or "Adjustment",
        # Unlisted CO codes are treated as denials (provider liability); PR/OA codes are not.
        "denial": bool(entry["denial"]) if "denial" in entry else group == "CO" and key not in {"CO-45", "CO-97"},
        "root_cause": root,
        "owner": cause.get("owner", ""),
        "preventable": bool(cause.get("preventable", False)),
        "prevention": cause.get("prevention", ""),
        "overturn_prior": float(entry.get("overturn_prior", 0.3 if group == "CO" else 0.0)),
        "rework": entry.get("rework", "appeal" if group == "CO" else "none"),
        "action": entry.get("action", ""),
        "rarc": (pack().get("carc_default_rarc") or {}).get(key, ""),
    }


def rarc_text(code: str) -> str:
    return (pack().get("rarc") or {}).get(str(code or "").strip().upper(), "")


def is_denial(code: str) -> bool:
    return describe(code)["denial"]


def denial_codes(codes: list[str] | tuple[str, ...] | str) -> list[str]:
    if isinstance(codes, str):
        codes = [item for item in codes.replace(",", ";").split(";")]
    return [normalize(code) for code in codes if code and is_denial(code)]


def primary_root_cause(codes: list[str] | str) -> str:
    """Root cause of the first denial code the payer listed (the one it adjudicated on)."""
    for code in denial_codes(codes):
        cause = describe(code)["root_cause"]
        if cause:
            return cause
    return ""


def _days(table: str, payer_class: str, default: int) -> int:
    values = pack().get(table) or {}
    try:
        return int(values.get(payer_class, values.get("Commercial", default)))
    except (TypeError, ValueError):
        return default


def appeal_window_days(payer_class: str) -> int:
    return _days("appeal_window_days", payer_class, 180)


def timely_filing_days(payer_class: str) -> int:
    return _days("timely_filing_days", payer_class, 365)


def appeal_deadline(payer_class: str, denial_date: date) -> date | None:
    days = appeal_window_days(payer_class)
    return denial_date + timedelta(days=days) if days > 0 else None


def timely_filing_deadline(payer_class: str, service_date: date) -> date | None:
    days = timely_filing_days(payer_class)
    return service_date + timedelta(days=days) if days > 0 else None


def catalog() -> list[dict[str, Any]]:
    """The full CARC catalog as rows (API and the rules tab)."""
    return [describe(code) for code in (pack().get("carc") or {})]
