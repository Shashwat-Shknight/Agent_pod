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


# Words that qualify a diagnosis but never identify one (a problem made only of these is not a problem).
GENERIC_WORDS = {"acute", "chronic", "disease", "disorder", "with", "without", "stage", "type", "primary", "secondary", "uncontrolled",
                 "new", "newly", "diagnosed", "severe", "moderate", "mild", "single", "episode", "persistent", "controlled", "well",
                 "right", "left", "lower", "upper", "lobe", "frequent", "episodic", "nonspecific", "history", "status", "syndrome",
                 "uncomplicated", "complicated", "woman", "women", "female", "male", "adult", "adults", "patient", "non-pregnant",
                 "onset", "recurrent", "initial", "suspected", "probable", "possible", "likely", "exacerbation", "flare", "early",
                 "late", "outpatient", "inpatient", "otherwise", "healthy", "year-old", "years", "follow-up", "management", "major",
                 "minor", "related", "associated", "unspecified", "other", "first", "joint", "pain", "mellitus"}


# Title words that turn a match into a different disease ("Pulmonary Hypertension" is not essential hypertension).
DIFFERENT_DISEASE = ("pulmonary hypert", "portal", "intracranial", "ocular", "gestational", "pregnan", "neonat", "pediatric", "children",
                     "adolescen", "juvenile", "congenital", "prediabet", "stones", "cancer", "transplant", "nephropathy", "renovascular",
                     "postacute", "obesity-hypoventilation", "veterinar", "calculi")


def _meaningful(text: str) -> set[str]:
    words = {word for word in re.findall(r"[a-z][a-z0-9-]{3,}", text.lower()) if word not in GENERIC_WORDS}
    return words | {word.lower() for word in re.findall(r"\b[A-Z][A-Z0-9]{1,5}\b", text or "") if not word.isdigit()}  # COPD, HIV, CKD


def core_terms(problem: str) -> str:
    """The identifying words of a diagnosis in their original order ("Primary hypothyroidism, newly diagnosed" ->
    "hypothyroidism"): retrieval queries built from these are not swamped by qualifiers."""
    keep = _meaningful(problem)
    words = [word for word in re.findall(r"[A-Za-z][A-Za-z0-9-]+", problem or "") if word.lower() in keep]
    kind = re.search(r"(?i)\btype\s*([12])\b", problem or "")
    return " ".join(([f"type {kind.group(1)}"] if kind else []) + list(dict.fromkeys(words))) or problem


def _split(text: str, pattern: str) -> list[str]:
    parts = [re.sub(r"^[\s\-*•\d.)]+", "", part).strip(" .,:") for part in re.split(pattern, text)]
    return [part for part in parts if len(part) >= 4]


def encounter_problems(encounter: EncounterContext) -> list[str]:
    """Diagnoses from the scribe's assessment, one per line/number/semicolon (falls back to the summary)."""
    assessment = (encounter.assessment or "").strip() or _section(encounter.patient_summary, "Assessment")
    if not assessment:
        return []
    # one per line, semicolon, list number or sentence ("Acute cystitis. Essential hypertension, stage 2.")
    sentence = r"(?<=[A-Za-z0-9)])(?<!\bvs)(?<!\bDr)(?<!\bSt)(?<!\be\.g)(?<!\bi\.e)\.\s+(?=[A-Z])"
    parts = _split(assessment, rf"\n+|;|(?<![\d.])\b\d+[.)]\s+|{sentence}")
    if len(parts) == 1 and "," in parts[0]:  # one sentence listing several diagnoses
        parts = _split(parts[0], r",\s*(?:and\s+)?|\s+and\s+")
    problems = []
    for part in parts:
        if problems and not _meaningful(part):
            problems[-1] = f"{problems[-1]}, {part}"  # a qualifier ("newly diagnosed", "stage 2"), not a new problem
            continue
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
    if source == "PMC Open Access":
        where = ", ".join(str(metadata[key]) for key in ("journal", "year") if metadata.get(key))
        return " · ".join(part for part in (source, title + (f" ({where})" if where else ""), section) if part)
    return " · ".join(part for part in (source, title, section) if part)


HARRISON_SOURCE = "knowledge_base_harrison.docx"  # metadata source of the Harrison's chunks (build_kb)
OVERVIEW_SOURCE = "MedlinePlus"
LABEL_SOURCE = "FDA drug label"
STATPEARLS_SOURCE = "StatPearls"
GUIDELINE_SOURCES = ("PMC Open Access", "CDC MMWR")
MAX_LABEL_DRUGS = 3
LABELS_FILE = KNOWLEDGE_BASE_DIR / "open_sources" / "fda_labels.jsonl"
SOURCE_GROUPS = ("harrison", "statpearls", "guidelines", "uspstf", "medlineplus", "cms_ncd", "medrt", "fda_labels")


def enabled_sources() -> set[str]:
    """Source groups the CDS may cite (CDS_SOURCES in .env, comma-separated; default: all)."""
    import os

    wanted = {item.strip().lower() for item in os.getenv("CDS_SOURCES", "all").split(",") if item.strip()}
    return set(SOURCE_GROUPS) if not wanted or "all" in wanted else wanted & set(SOURCE_GROUPS)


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


def evidence_plan(problems: list[str], drugs: list[str], groups: set[str] | None = None) -> list[tuple[int, str, str, dict, float]]:
    """(tier, topic, query, retrieval options, minimum score) for every evidence request, best sources first.

    Tier 1 gives every problem a textbook passage, a StatPearls management section and a guideline before tier 2 adds a
    second passage, an overview, screening advice and drug-label safety; tier 3 adds coverage rules and drug-disease
    contraindications. Requests are served tier by tier across problems, so no problem is starved by the context cap.
    """
    groups = enabled_sources() if groups is None else groups
    plan = []
    topical = max(0.05, CDS_MIN_RETRIEVAL_SCORE * 0.6)  # the on-topic check guards these, so a lower score is enough
    for problem in problems:
        query = problem_query(problem)
        core = f"{core_terms(problem)} {problem}"  # identifying words weigh double; the full wording keeps context ("low back")
        if "harrison" in groups:
            plan.append((1, problem, query, {"results": 1, "sources": (HARRISON_SOURCE,)}, CDS_MIN_RETRIEVAL_SCORE))
            plan.append((2, problem, query, {"results": max(2, PASSAGES_PER_PROBLEM), "sources": (HARRISON_SOURCE,)},
                         CDS_MIN_RETRIEVAL_SCORE))
        if "statpearls" in groups:
            plan.append((1, problem, f"{core} treatment management",
                         {"results": 6, "sources": (STATPEARLS_SOURCE,), "sections": ("Treatment / Management",), "_topical": True}, topical))
            plan.append((2, problem, f"{core} evaluation diagnosis",
                         {"results": 6, "sources": (STATPEARLS_SOURCE,), "_topical": True,
                          "sections": ("Evaluation", "Treatment / Management", "Pearls and Other Issues", "Enhancing Healthcare Team Outcomes")},
                         topical))
        if "guidelines" in groups:
            plan.append((1, problem, f"{core} recommendations treatment", {"results": 6, "sources": GUIDELINE_SOURCES, "_topical": True}, topical))
            plan.append((3, problem, f"{core} management", {"results": 8, "sources": GUIDELINE_SOURCES, "_topical": True}, topical))
        if "medlineplus" in groups:
            plan.append((2, problem, core, {"results": 4, "sources": (OVERVIEW_SOURCE,), "_topical": True}, topical))
        if "uspstf" in groups:
            plan.append((2, problem, f"{core} screening", {"results": 4, "sources": ("USPSTF",), "_topical": True},
                         max(CDS_MIN_RETRIEVAL_SCORE, 0.18)))
        if "cms_ncd" in groups:
            plan.append((3, problem, f"{core} coverage indications testing", {"results": 4, "sources": ("CMS NCD",), "_topical": True},
                         max(CDS_MIN_RETRIEVAL_SCORE, 0.15)))
        if "medrt" in groups:
            plan.append((3, problem, f"{core} contraindicated",
                         {"results": 3, "sources": ("MED-RT",), "sections": ("Contraindicated with",), "_topical": True},
                         max(CDS_MIN_RETRIEVAL_SCORE, 0.2)))
    if "fda_labels" in groups:
        for drug in drugs:
            plan.append((2, drug, f"{drug} contraindications warnings drug interactions",
                         {"results": 1, "sources": (LABEL_SOURCE,), "title": drug}, CDS_MIN_RETRIEVAL_SCORE))
    return sorted(plan, key=lambda item: item[0])  # stable sort: problem order is kept within a tier




def _on_topic(problem: str, metadata: dict, text: str) -> bool:
    """Screening, coverage and contraindication passages must be about the problem itself, not just similar wording."""
    words = _meaningful(problem)
    # The document's title (or the condition a PMC article was fetched for) must name the problem: words in the body
    # are not enough (a bipolar chapter mentions "depressive"). Stems let "depressive" match "Depression".
    named = f"{metadata.get('title', '')} {metadata.get('topic', '')}".strip().lower() or text[:300].lower()
    lowered = problem.lower()
    stems = {word[: max(5, len(word) - 3)] if len(word) >= 6 else word for word in words}
    if not stems or not any(re.search(rf"\b{re.escape(stem)}", named) for stem in stems):
        return False
    for first, second in (("type 1", "type 2"), ("acute", "chronic")):  # a different form of the disease
        if first in lowered and second in lowered:
            continue  # "acute exacerbation of chronic ..." names both
        for mine, other in ((first, second), (second, first)):
            if mine in lowered and other in named and mine not in named:
                return False
    return not any(re.search(rf"\b{word}", named) and word not in lowered for word in DIFFERENT_DISEASE)


def grounded_passages(encounter: EncounterContext) -> list[dict]:
    """Evidence per diagnosis from every enabled source, numbered P1..Pn (see evidence_plan)."""
    from app.core.config import CDS_MAX_CONTEXT_CHARS
    from app.rag.retriever import retrieve_chunks

    problems = encounter_problems(encounter) or [encounter.patient_summary[:300]]
    passages, seen, total = [], set(), 0
    for _tier, topic, query, options, min_score in evidence_plan(problems, named_drugs(encounter)):
        options = dict(options)
        topical = options.pop("_topical", False)
        for chunk in retrieve_chunks(query, **options):
            if 1 - float(chunk.get("distance", 0)) < min_score:
                continue  # too weak to count as evidence
            metadata = chunk["metadata"]
            if topical and not _on_topic(topic, metadata, chunk["text"]):
                continue
            key = (metadata.get("source"), metadata.get("title"), metadata.get("chunk"), chunk["text"][:80])
            if key in seen:
                continue
            if total + len(chunk["text"]) > CDS_MAX_CONTEXT_CHARS:
                break
            seen.add(key)
            passages.append({"id": len(passages) + 1, "label": _source_label(metadata), "topic": topic, "text": chunk["text"],
                             "url": metadata.get("url", ""), "source": metadata.get("source", ""), "license": metadata.get("license", "")})
            total += len(chunk["text"])
            break  # one new passage per request; asking for 2 results is how a second passage gets added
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
        encounter.metadata["evidence"] = [{key: p[key] for key in ("id", "label", "topic", "url", "license")} for p in passages]
        if not passages:
            encounter.recommendations = grounding.abstain(problems, "the knowledge base returned no evidence for the documented problems.")
            encounter.metadata["grounding"] = {"passages": 0, "verified": 0, "withheld": 0, "abstained": True, "sources": []}
            return encounter
        problem_list = "\n".join(f"- {problem}" for problem in problems) or "- (derive from the summary)"
        history = (encounter.patient_history or "").strip() or "No prior history on file."
        prompt = (
            "You are a Clinical Decision Support Assistant for the treating clinician.\n"
            "Use ONLY the patient summary, the patient history and the numbered passages below. Do not use outside knowledge.\n"
            "Give up to three actionable recommendations for each documented problem (diagnostic work-up, treatment, "
            "monitoring, prevention or screening, referral). Every recommendation MUST cite the passage(s) it relies on "
            "as [P1], [P2] ... and must say only what those passages support. Prefer guideline and textbook passages; "
            "use drug-label and contraindication passages for safety.\n"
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
