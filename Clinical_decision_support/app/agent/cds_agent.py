import json
import re
from functools import lru_cache

from app.llm_client import call_llm
from app.agent import allergy_guard
from app.agent import grounding
from app.agent.context import EncounterContext

from app.core.config import CDS_MAX_PROBLEMS as MAX_PROBLEMS
from app.core.config import CDS_PASSAGES_PER_PROBLEM as PASSAGES_PER_PROBLEM
from app.core.config import CDS_MIN_RETRIEVAL_SCORE
from app.core.config import KNOWLEDGE_BASE_DIR
from app.rules import packs


def query_expansions() -> list[tuple[str, str]]:
    """Wording that steers retrieval toward the management sections of Harrison's (clinical_lexicon pack)."""
    return [(item["pattern"], item["query"]) for item in packs.load_pack("clinical_lexicon").get("cds_query_expansions") or []]


_NEXT_HEADING = r"Plan|Objective|Current Medications|Past Medical History|History of Present Illness|Chief Complaint|Subjective"


def _section(text: str, heading: str) -> str:
    match = re.search(rf"(?is)\b{heading}\s*:\s*(.*?)(?:\n\s*(?:{_NEXT_HEADING})\s*:|\Z)", text or "")
    return match.group(1).strip() if match else ""


def _split(text: str, pattern: str) -> list[str]:
    parts = [re.sub(r"^[\s\-*•\d.)]+", "", part).strip(" .,:") for part in re.split(pattern, text)]
    return [part for part in parts if len(part) >= 4]


def encounter_problems(encounter: EncounterContext) -> list[str]:
    """Diagnoses from the scribe's assessment, one per line/number/semicolon (falls back to the summary)."""
    assessment = (encounter.assessment or "").strip() or _section(encounter.patient_summary, "Assessment")
    if not assessment:
        return []
    parts = _split(assessment, r"\n+|;|(?<![\d.])\b\d+[.)]\s+")
    if len(parts) == 1 and "," in parts[0]:  # one sentence listing several diagnoses
        parts = _split(parts[0], r",\s*(?:and\s+)?|\s+and\s+")
    problems = []
    for part in parts:
        if part.lower() not in {p.lower() for p in problems}:
            problems.append(part)
    return problems[:MAX_PROBLEMS]


def problem_query(problem: str) -> str:
    lowered = problem.lower()
    for pattern, expansion in query_expansions():
        if re.search(pattern, lowered):
            return f"{problem} {expansion}"
    return problem


def _source_label(metadata: dict) -> str:
    source = str(metadata.get("source") or "knowledge base")
    if "harrison" in source.lower():
        return f"Harrison's Principles of Internal Medicine, passage {metadata.get('chunk', metadata.get('block', '?'))}"
    title = str(metadata.get("title") or "").strip()
    section = str(metadata.get("section") or "").strip()
    return " · ".join(part for part in (source, title, section) if part)


HARRISON_SOURCE = "knowledge_base_harrison.docx"  # metadata source of the Harrison's chunks (build_kb)
OVERVIEW_SOURCE = "MedlinePlus"
LABEL_SOURCE = "FDA drug label"
MAX_LABEL_DRUGS = 3
LABELS_FILE = KNOWLEDGE_BASE_DIR / "open_sources" / "fda_labels.jsonl"


@lru_cache(maxsize=2)
def _label_titles(_stamp: float) -> tuple[str, ...]:
    titles = set()
    for line in LABELS_FILE.read_text(encoding="utf-8").splitlines() if LABELS_FILE.exists() else []:
        if line.strip():
            titles.add(json.loads(line).get("metadata", {}).get("title", ""))
    return tuple(sorted(title for title in titles if title))


def named_drugs(encounter: EncounterContext) -> list[str]:
    """Drugs with an FDA label in the knowledge base that this visit or the patient's history names."""
    titles = _label_titles(LABELS_FILE.stat().st_mtime if LABELS_FILE.exists() else 0.0)
    text = " ".join((encounter.patient_summary, encounter.plan, encounter.assessment, encounter.patient_history)).lower()
    return [title for title in titles if re.search(rf"\b{re.escape(title.lower())}\b", text)][:MAX_LABEL_DRUGS]


def grounded_passages(encounter: EncounterContext) -> list[dict]:
    """Evidence per diagnosis, numbered P1..Pn.

    Source-balanced so the open sources add to Harrison's rather than crowd it out:
      * Harrison's management passages for each problem (primary reference),
      * one MedlinePlus overview per problem,
      * FDA label safety sections (contraindications, warnings, interactions) for drugs the visit or history names.
    """
    from app.core.config import MAX_CONTEXT_CHARS
    from app.rag.retriever import retrieve_chunks

    problems = encounter_problems(encounter) or [encounter.patient_summary[:300]]
    passages, seen, total = [], set(), 0
    requests = []
    for problem in problems:
        requests.append((problem, problem_query(problem), {"results": PASSAGES_PER_PROBLEM, "sources": (HARRISON_SOURCE,)}))
        requests.append((problem, f"{problem} {problem_query(problem)}", {"results": 1, "sources": (OVERVIEW_SOURCE,)}))
    for drug in named_drugs(encounter):
        requests.append((drug, f"{drug} contraindications warnings drug interactions",
                         {"results": 1, "sources": (LABEL_SOURCE,), "title": drug}))
    for topic, query, options in requests:
        for chunk in retrieve_chunks(query, **options):
            if 1 - float(chunk.get("distance", 0)) < CDS_MIN_RETRIEVAL_SCORE:
                continue  # too weak to count as evidence
            metadata = chunk["metadata"]
            key = (metadata.get("source"), metadata.get("title"), metadata.get("chunk"), chunk["text"][:80])
            if key in seen:
                continue
            seen.add(key)
            if total + len(chunk["text"]) > MAX_CONTEXT_CHARS:
                break
            passages.append({"id": len(passages) + 1, "label": _source_label(metadata), "topic": topic,
                             "text": chunk["text"], "url": metadata.get("url", "")})
            total += len(chunk["text"])
    return passages


def format_passages(passages: list[dict]) -> str:
    return "\n\n".join(f"Source: [P{p['id']}] {p['label']} · Topic: {p['topic']}\n{p['text']}" for p in passages)


def grounded_guideline_context(encounter: EncounterContext) -> str:
    passages = grounded_passages(encounter)
    return format_passages(passages) or "No highly relevant context found in the current knowledge base."


class ClinicalDecisionSupportAgent:
    name = "clinical_decision_support"

    def analyze(self, patient_summary):
        encounter = EncounterContext(patient_summary=patient_summary)
        self.analyze_context(encounter)
        return encounter.recommendations

    def analyze_context(self, encounter: EncounterContext) -> EncounterContext:
        problems = encounter_problems(encounter)
        passages = grounded_passages(encounter)
        encounter.retrieved_guidelines = format_passages(passages) or "No highly relevant context found in the current knowledge base."
        sources = sorted({p["label"].split(",")[0].split(" · ")[0] for p in passages})
        if not passages:
            encounter.recommendations = grounding.abstain(problems, "the knowledge base returned no evidence for the documented problems.")
            encounter.metadata["grounding"] = {"passages": 0, "verified": 0, "withheld": 0, "abstained": True, "sources": []}
            return encounter
        problem_list = "\n".join(f"- {problem}" for problem in problems) or "- (derive from the summary)"
        history = (encounter.patient_history or "").strip() or "No prior history on file."
        prompt = (
            "You are a Clinical Decision Support Assistant for the treating clinician.\n"
            "Use ONLY the patient summary, the patient history and the numbered passages below. Do not use outside knowledge.\n"
            "Give one or two actionable recommendations for each documented problem. Every recommendation MUST cite the "
            "passage(s) it relies on as [P1], [P2] ... and must say only what those passages support.\n"
            "If no passage supports a recommendation for a problem, do not advise; skip that problem.\n"
            "Use the history for trends and context (for example a rising HbA1c or an existing drug): titrate or continue a "
            "drug the patient already takes instead of starting it, and never suggest an agent the patient is allergic to.\n"
            "Do not assign or mention billing codes (ICD-10, CPT, HCC); coding is done by the coding team.\n\n"
            "Answer in exactly this format:\n"
            "Recommendation\n"
            "1. **<short action title>**: <what to do and why> [P#]\n"
            "2. ...\n\n"
            "Reasoning\n<how the documented findings, history and passages support the recommendations>\n\n"
            "Safety Note\n<allergies, interactions or red flags to watch; state that this is decision support only>\n\n"
            f"Documented problems:\n{problem_list}\n\n"
            f"Patient history (from the EHR):\n{history}\n\n"
            f"Patient Summary:\n{encounter.patient_summary}\n\n"
            f"Numbered passages:\n{encounter.retrieved_guidelines}\n"
        )
        try:
            answer = str(call_llm(
                prompt=prompt,
                system_prompt="You are a Clinical Decision Support Assistant. Cite a passage for every recommendation; never add facts.",
            )).strip()
        except Exception as error:  # noqa: BLE001 - surfaced as an explicit no-recommendation
            answer = ""
            encounter.metadata["llm_error"] = str(error)[:300]
        if not answer:
            encounter.recommendations = grounding.abstain(problems, "the language model did not respond, so no advice was generated.")
            encounter.metadata["grounding"] = {"passages": len(passages), "verified": 0, "withheld": 0, "abstained": True,
                                               "sources": sources}
            return encounter
        allergies = allergy_guard.allergies_from_text(f"{encounter.patient_history}\n{encounter.patient_summary}")
        verified, report = grounding.verify(answer, {p["id"]: p["text"] for p in passages}, allergies)
        encounter.recommendations = verified
        encounter.metadata["grounding"] = {**report, "sources": sources}
        return encounter

    def generate(self, patient_summary):
        return self.analyze(patient_summary)
