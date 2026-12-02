"""Evidence guard for CDS: every recommendation must cite a retrieved passage that actually supports it.

The language model is asked to cite passages as [P1], [P2]... After it answers, each numbered
recommendation is checked:
  * it cites at least one passage that exists, and
  * enough of its clinical content words appear in the cited passages (lexical support).
Recommendations that fail are withheld and listed in the Safety Note, so nothing unsupported reaches
the clinician as advice. When retrieval finds no evidence at all, CDS abstains instead of guessing.
"""

from __future__ import annotations

import re
from typing import Any

MIN_SUPPORT = 0.30  # share of a recommendation's content words found in its cited passages
REASONING_MIN_SUPPORT = 0.45  # stricter bar when the item's only citation is in the Reasoning section
CITATION = re.compile(r"\[P(\d+)\]")
ITEM = re.compile(r"(?m)^\s*(\d+)[.)]\s+")
STOPWORDS = {
    "with", "that", "this", "from", "have", "were", "which", "their", "there", "these", "those", "about", "should",
    "would", "could", "patient", "patients", "consider", "recommend", "recommended", "start", "continue", "given",
    "based", "including", "also", "into", "than", "then", "when", "while", "after", "before", "because", "every",
    "other", "such", "each", "more", "most", "less", "over", "under", "within", "without", "their", "they", "them",
    "will", "been", "being", "does", "done", "make", "made", "using", "used", "current", "currently", "documented",
    "passage", "passages", "evidence", "cited", "citing", "harrison", "harrison's", "medlineplus", "label",
}


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z][a-z0-9-]{3,}", text.lower()) if word not in STOPWORDS}


def _sections(text: str) -> dict[str, str]:
    parts = re.split(r"(?im)^\s*\**\s*(Recommendation|Reasoning|Safety Note)s?\s*\**\s*:?\s*$", text or "")
    sections = {"Recommendation": "", "Reasoning": "", "Safety Note": "", "_lead": parts[0].strip() if parts else ""}
    for index in range(1, len(parts) - 1, 2):
        sections[parts[index].title() if parts[index].lower() != "safety note" else "Safety Note"] = parts[index + 1].strip()
    return sections


def verify(text: str, passages: dict[int, str], allergies: list[str] | None = None) -> tuple[str, dict[str, Any]]:
    """Return (recommendation text with unsupported items withheld, grounding report).

    ``allergies`` (from the EHR) add a deterministic allergy guard: a suggestion naming an agent the patient
    must avoid is withheld; one naming a related class is kept with an allergy alert in the Safety Note.
    """
    from app.agent import allergy_guard

    sections = _sections(text)
    body = sections["Recommendation"] or sections["_lead"]
    starts = list(ITEM.finditer(body))
    items = [body[match.end(): starts[index + 1].start() if index + 1 < len(starts) else len(body)].strip()
             for index, match in enumerate(starts)]
    reasoning_cited = [number for number in dict.fromkeys(int(n) for n in CITATION.findall(sections["Reasoning"])) if number in passages]
    kept, withheld, alerts = [], [], []
    for item in items:
        cited = [int(number) for number in CITATION.findall(item)]
        valid = [number for number in cited if number in passages]
        title = re.sub(r"\*\*|__", "", item.split(":", 1)[0]).strip()[:90]
        claim = _words(CITATION.sub(" ", item))
        if not valid:
            # The model sometimes cites in its Reasoning instead of on the item: accept the one passage cited there
            # that best supports the item, but only with a stricter bar, and show that citation on the item.
            best = max(reasoning_cited, key=lambda number: len(claim & _words(passages[number])), default=None)
            if best is None or len(claim & _words(passages[best])) / max(len(claim), 1) < REASONING_MIN_SUPPORT:
                withheld.append({"title": title, "reason": "no valid passage citation"})
                continue
            valid = [best]
            item = f"{item} [P{best}]"
        support = len(claim & _words(" ".join(passages[number] for number in valid))) / max(len(claim), 1)
        if support < MIN_SUPPORT:
            withheld.append({"title": title, "reason": f"only {support:.0%} of its content is in the cited passages"})
            continue
        conflicts = allergy_guard.conflicts(item, allergies or [])
        if any(conflict["level"] == "avoid" for conflict in conflicts):
            conflict = next(conflict for conflict in conflicts if conflict["level"] == "avoid")
            withheld.append({"title": title, "reason": f"names {conflict['agent']}, and the patient is allergic to {conflict['allergy']}"})
            alerts.append({**conflict, "item": title, "action": "withheld"})
            continue
        alerts += [{**conflict, "item": title, "action": "kept with alert"} for conflict in conflicts]
        kept.append((item, round(support, 2), valid))
    rebuilt = "\n".join(f"{index}. {item}" for index, (item, _, _) in enumerate(kept, start=1))
    safety = sections["Safety Note"]
    if alerts:
        safety = allergy_guard.drop_false_reassurance(safety, alerts)
        safety = allergy_guard.alert_text(alerts) + ("\n\n" + safety if safety else "")
    if withheld:
        safety = (safety + "\n\n" if safety else "") + (
            f"Evidence guard: {len(withheld)} suggestion(s) withheld because the retrieved evidence did not support them: "
            + "; ".join(f"{item['title']} ({item['reason']})" for item in withheld) + ".")
    if not kept:
        rebuilt = "No recommendation: the retrieved evidence did not support any specific action for the documented problems."
    report = {
        "passages": len(passages),
        "verified": len(kept),
        "withheld": len(withheld),
        "withheld_items": withheld,
        "support": [support for _, support, _ in kept],
        "abstained": not kept,
        "allergy_alerts": alerts,
    }
    final = f"Recommendation\n{rebuilt}\n\nReasoning\n{sections['Reasoning'] or '-'}\n\nSafety Note\n{safety or 'Decision support only.'}"
    return final, report


def abstain(problems: list[str], reason: str) -> str:
    listed = ", ".join(problems) or "the documented problems"
    return (
        "Recommendation\n"
        f"No recommendation: {reason}\n\n"
        "Reasoning\n"
        f"CDS answers only from the knowledge base. Nothing in it was relevant enough for {listed}, so no advice is given.\n\n"
        "Safety Note\n"
        "Decision support only. Use clinical judgment and current guidelines for these problems."
    )
