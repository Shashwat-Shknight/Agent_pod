"""ICD-10-CM combination-code rules (rule pack `coding_rules`).

The matcher codes each condition on its own (I10, N18.4, E11.9). The official guidelines require
combination codes when conditions co-exist: hypertension + CKD -> I12.x, hypertension + heart failure
-> I11.0, both -> I13.x, type 2 diabetes + CKD -> E11.22. Unspecified codes are dropped when a specific
code from the same family is present. Every change is recorded on the item (`Combination Rule`) so the
coder sees why a code changed.
"""

from __future__ import annotations

from typing import Any

from app.rules import packs

CODE = "ICD-10 Code"
DESCRIPTION = "Matched Disease/Injury"
TERM = "Extracted Condition"


def _code(item: dict[str, Any]) -> str:
    return str(item.get(CODE) or "").strip().upper()


def _matches(code: str, pattern: str) -> bool:
    for option in pattern.upper().split("|"):
        option = option.strip()
        if option.endswith("*") and code.startswith(option[:-1]):
            return True
        if code == option:
            return True
    return False


def _present(codes: list[str], pattern: str) -> bool:
    return any(_matches(code, pattern) for code in codes)


def apply_combinations(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return ICD items with combination codes applied (input order kept; the combination takes the first replaced slot)."""
    try:
        pack = packs.load_pack("coding_rules")
    except packs.RulePackError:
        return items
    items = [dict(item) for item in items if isinstance(item, dict)]
    for rule in pack.get("combinations") or []:
        codes = [_code(item) for item in items]
        if rule["add"]["code"] in codes or not all(_present(codes, group) for group in rule["when_all"]):
            continue
        replaced = [item for item in items if _code(item) in {code.upper() for code in rule["replace"]}]
        if not replaced:
            continue
        slot = items.index(replaced[0])
        terms = "; ".join(str(item.get(TERM) or _code(item)) for item in replaced)
        combined = {
            TERM: terms,
            DESCRIPTION: rule["add"]["description"],
            CODE: rule["add"]["code"],
            "Combination Rule": f"{rule['id']} (ICD-10-CM guideline {rule['guideline']}): replaces "
                                + ", ".join(_code(item) for item in replaced) + ". " + rule.get("keep_note", ""),
        }
        items = [item for item in items if item not in replaced]
        items.insert(min(slot, len(items)), combined)
    for rule in pack.get("drop_unspecified") or []:
        codes = [_code(item) for item in items]
        if rule["code"] in codes and any(_matches(code, rule["when_any"]) for code in codes if code != rule["code"]):
            items = [item for item in items if _code(item) != rule["code"]]
    return items


def explain(items: list[dict[str, Any]]) -> list[str]:
    return [str(item["Combination Rule"]) for item in items if item.get("Combination Rule")]
