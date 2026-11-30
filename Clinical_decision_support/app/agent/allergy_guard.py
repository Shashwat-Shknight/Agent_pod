"""Deterministic allergy guard for CDS output (rule pack: clinical_lexicon -> allergy_cross_reactivity).

The language model can miss that a suggested drug belongs to a class the patient reacts to (for example
a thiazide diuretic, a non-antibiotic sulfonamide, for a patient with a sulfa allergy), or can claim that
nothing conflicts. This guard checks every kept recommendation against the documented allergies:
  * 'avoid' agents (same class): the recommendation is withheld
  * 'caution' agents (related class, low cross-reactivity): kept, with an allergy alert in the Safety Note
It also removes Safety Note sentences that wrongly reassure about the allergen the guard flagged.
"""

from __future__ import annotations

import re
from typing import Any

from app.rules import packs

_NONE = re.compile(r"\b(?:nkda|no known (?:drug )?allerg\w*|none recorded|none)\b", re.I)
_DENIAL = re.compile(r"\b(?:none|no|not|never|without|avoid\w*|free of|excludes?)\b", re.I)


def _table() -> dict[str, Any]:
    try:
        return packs.load_pack("clinical_lexicon").get("allergy_cross_reactivity") or {}
    except packs.RulePackError:
        return {}


def allergen_key(substance: str) -> str:
    """Pack key for a documented allergy ('Sulfa drugs' -> 'sulfa'), or '' when the pack has no entry."""
    table = _table()
    text = str(substance or "").strip().lower()
    for alias, key in (table.get("aliases") or {}).items():
        if re.search(rf"\b{re.escape(alias)}", text):
            return key
    for key in table:
        if key.startswith("_") or key == "aliases":
            continue
        if re.search(rf"\b{re.escape(key)}", text):
            return key
    return ""


def agents_for(substance: str) -> tuple[list[str], list[str], str]:
    """(avoid, caution, caution_note) for an allergy; an unknown substance avoids itself only."""
    key = allergen_key(substance)
    entry = _table().get(key) if key else None
    if not entry:
        name = str(substance or "").strip().lower()
        return ([name] if name else []), [], ""
    return list(entry.get("avoid") or []), list(entry.get("caution") or []), str(entry.get("caution_note") or "")


def allergies_from_text(text: str) -> list[str]:
    """Allergies listed in the EHR history line ('Allergies: Sulfa drugs; Penicillin') or 'allergic to X' phrases."""
    found = []
    for match in re.finditer(r"(?im)^\s*allerg(?:y|ies)\s*:\s*(.+)$", text or ""):
        value = match.group(1)
        if _NONE.search(value) and not re.search(r"[;,]", value):
            continue
        found += [part.strip(" .") for part in re.split(r"[;,]", value) if part.strip(" .") and not _NONE.fullmatch(part.strip(" ."))]
    for match in re.finditer(r"(?i)\ballergic to ([a-z][a-z \-]{2,40}?)(?:[.,;()]|\band\b|$)", text or ""):
        found.append(match.group(1).strip())
    return list(dict.fromkeys(item for item in found if item))


_WARNING_CLAUSE = re.compile(
    r"\b(?:avoid\w*|allerg\w*|contraindicat\w*|do not|don't|instead of|rather than|not recommended|discontinue\w*|stop)\b", re.I)


def _advised_text(text: str) -> str:
    """The recommendation without clauses that warn against a drug ('avoid sulfonylureas given the sulfa allergy')."""
    clauses = re.split(r"[.;,()\[\]]|\bbut\b|\bwhile\b", str(text or "").lower())
    return " ".join(clause for clause in clauses if not _WARNING_CLAUSE.search(clause))


def conflicts(text: str, allergies: list[str]) -> list[dict[str, str]]:
    """Agents advised in `text` that conflict with any allergy, most severe level first."""
    lowered = _advised_text(text)
    out = []
    for allergy in allergies:
        avoid, caution, note = agents_for(allergy)
        for level, agents in (("avoid", avoid), ("caution", caution)):
            for agent in agents:
                if agent and re.search(rf"\b{re.escape(agent)}", lowered):
                    out.append({"allergy": allergy, "allergen": allergen_key(allergy) or allergy.lower(), "agent": agent,
                                "level": level, "note": note if level == "caution" else ""})
                    break
    return sorted(out, key=lambda item: item["level"] != "avoid")


def drop_false_reassurance(safety: str, alerts: list[dict[str, str]]) -> str:
    """Remove sentences that claim no conflict with an allergen the guard just flagged."""
    allergens = {alert["allergen"] for alert in alerts} | {alert["allergy"].lower() for alert in alerts}
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", safety or ""):
        lowered = sentence.lower()
        if any(word and word in lowered for word in allergens) and _DENIAL.search(lowered):
            continue
        if sentence.strip():
            kept.append(sentence.strip())
    return "\n".join(kept)


def alert_text(alerts: list[dict[str, str]]) -> str:
    lines = []
    for alert in alerts:
        if alert["action"] == "withheld":
            lines.append(f"Allergy guard: '{alert['item']}' was withheld because it names {alert['agent']} and the patient "
                         f"has a documented {alert['allergy']} allergy.")
        else:
            lines.append(f"Allergy guard: '{alert['item']}' names {alert['agent']}; the patient has a documented {alert['allergy']} "
                         f"allergy. {alert.get('note') or 'Verify the reaction history before prescribing.'}")
    return "\n".join(lines)
