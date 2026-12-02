"""CDS evidence guard: unsupported or uncited recommendations never reach the clinician."""

from app.agent import grounding
from app.agent.cds_agent import ClinicalDecisionSupportAgent
from app.agent.context import EncounterContext

PASSAGES = {
    1: "Metformin is first-line therapy for type 2 diabetes; titrate the dose to improve glycemic control and HbA1c.",
    2: "ACE inhibitors such as lisinopril lower blood pressure and protect the kidney in patients with albuminuria.",
}


def test_supported_cited_items_are_kept_and_unsupported_ones_withheld():
    answer = (
        "Recommendation\n"
        "1. **Titrate metformin**: increase metformin to improve glycemic control and HbA1c [P1]\n"
        "2. **Start an ACE inhibitor**: lisinopril lowers blood pressure and protects the kidney [P2]\n"
        "3. **Order a cardiac MRI**: perform cardiac magnetic resonance imaging for cardiomyopathy screening [P1]\n"
        "4. **Refer to podiatry**: annual foot examination by podiatry\n\n"
        "Reasoning\nBased on the passages.\n\nSafety Note\nDecision support only."
    )
    text, report = grounding.verify(answer, PASSAGES)
    assert report["verified"] == 2 and report["withheld"] == 2 and not report["abstained"]
    assert "Titrate metformin" in text and "lisinopril" in text
    assert "cardiac MRI" not in text.split("Safety Note")[0] and "podiatry" not in text.split("Safety Note")[0]
    assert "Evidence guard: 2 suggestion(s) withheld" in text
    assert "1. **Titrate metformin**" in text and "2. **Start an ACE inhibitor**" in text  # renumbered


def test_citation_to_a_passage_that_does_not_exist_is_withheld():
    text, report = grounding.verify("Recommendation\n1. **Do X**: metformin glycemic control [P9]\n", PASSAGES)
    assert report["verified"] == 0 and report["abstained"] and "No recommendation" in text


def test_cds_abstains_when_retrieval_finds_no_evidence(monkeypatch):
    monkeypatch.setattr("app.rag.retriever.retrieve_chunks", lambda query, results=2, **kwargs: [])
    called = []
    monkeypatch.setattr("app.agent.cds_agent.call_llm", lambda **kwargs: called.append(1) or "anything")
    context = ClinicalDecisionSupportAgent().analyze_context(EncounterContext(assessment="1) Rare condition"))
    assert not called  # the model is never asked without evidence
    assert "No recommendation" in context.recommendations and context.metadata["grounding"]["passages"] == 0


def test_cds_uses_history_and_verifies_the_answer(monkeypatch):
    monkeypatch.setattr("app.rag.retriever.retrieve_chunks", lambda query, results=2, **kwargs: [
        {"text": PASSAGES[1], "metadata": {"source": "knowledge_base_harrison.docx", "chunk": 7}, "distance": 0.2}])
    prompts = []

    def fake_llm(prompt, system_prompt=None):
        prompts.append(prompt)
        return ("Recommendation\n1. **Titrate metformin**: titrate metformin for glycemic control and HbA1c [P1]\n"
                "2. **Start insulin pump**: insulin pump therapy\n\nReasoning\nHbA1c rising.\n\nSafety Note\nOnly support.")

    monkeypatch.setattr("app.agent.cds_agent.call_llm", fake_llm)
    context = ClinicalDecisionSupportAgent().analyze_context(
        EncounterContext(assessment="1) Type 2 diabetes", patient_history="HbA1c: 7.1 % (2026-05-01), 8.4 % (2026-10-01) - rising"))
    assert "HbA1c: 7.1 %" in prompts[0] and "[P1]" in prompts[0]
    assert context.metadata["grounding"]["verified"] == 1 and context.metadata["grounding"]["withheld"] == 1
    assert "insulin pump" not in context.recommendations.split("Safety Note")[0]


def test_citation_in_reasoning_only_counts_when_strongly_supported():
    from app.agent.grounding import verify
    passages = {1: "Nitrofurantoin 100 mg twice daily for 5 days is first-line therapy for acute uncomplicated cystitis.",
                2: "Thiazide diuretics lower blood pressure."}
    text = ("Recommendation\n1. Start nitrofurantoin 100 mg twice daily for 5 days for acute cystitis\n"
            "2. Order a renal ultrasound and refer to urology\n\n"
            "Reasoning\nNitrofurantoin is first line [P1]. Diuretics help [P2].\n\nSafety Note\nNone.")
    final, report = verify(text, passages)
    assert report["verified"] == 1 and report["withheld"] == 1
    assert "nitrofurantoin 100 mg twice daily for 5 days for acute cystitis [P1]" in final
    assert report["withheld_items"][0]["reason"] == "no valid passage citation"
