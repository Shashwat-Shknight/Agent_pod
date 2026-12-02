"""Open knowledge sources: parsers (offline fixtures) and the multi-source CDS evidence plan."""

from app.agent import cds_agent
from app.agent.context import EncounterContext
from app.rag import open_sources as osrc

STATPEARLS = b"""<?xml version="1.0" encoding="UTF-8"?>
<book-part-wrapper id="article-27357" xmlns:xlink="http://www.w3.org/1999/xlink">
  <book-meta><book-title-group><book-title>StatPearls</book-title></book-title-group>
    <permissions><license xlink:href="https://creativecommons.org/licenses/by-nc-nd/4.0/"><license-p>CC BY-NC-ND 4.0</license-p></license></permissions>
  </book-meta>
  <book-part><book-part-meta><title-group><title>Community-Acquired Pneumonia</title></title-group></book-part-meta>
    <body>
      <sec><title>Etiology</title><p>Streptococcus pneumoniae is the most common cause of community-acquired pneumonia in adults.</p></sec>
      <sec><title>Treatment / Management</title>
        <p>Outpatients without comorbidities are treated with amoxicillin or doxycycline <xref ref-type="bibr">[12]</xref>.</p>
        <sec><title>Inpatient</title><list><list-item><p>Hospitalized patients receive a beta-lactam plus a macrolide for at least five days.</p></list-item></list></sec>
      </sec>
      <sec><title>Review Questions</title><p>Which antibiotic is preferred for outpatient pneumonia in a healthy adult?</p></sec>
    </body>
  </book-part>
</book-part-wrapper>"""

JATS = b"""<?xml version="1.0"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><journal-meta><journal-title-group><journal-title>Hypertension</journal-title></journal-title-group></journal-meta>
<article-meta><article-id pub-id-type="pmcid">PMC8654104</article-id><article-id pub-id-type="doi">10.1161/x</article-id>
<title-group><article-title>Hypertension Pharmacological Treatment in Adults: A WHO Guideline</article-title></title-group>
<pub-date><year>2022</year></pub-date>
<permissions><license xlink:href="https://creativecommons.org/licenses/by/4.0/"><license-p>CC BY</license-p></license></permissions>
<abstract><p>The guideline recommends starting drug treatment when systolic blood pressure is 140 mm Hg or higher.</p></abstract>
</article-meta></front>
<body><sec><title>Methods</title><p>We searched databases for randomized trials of antihypertensive drugs.</p></sec>
<sec><title>Recommendations</title><p>Use thiazide-type diuretics, ACE inhibitors, ARBs or long-acting dihydropyridine calcium channel blockers as first-line drugs.</p></sec>
</body></article>"""

USPSTF = """<table><tr><th>Topic</th><th>Description</th><th>Grade</th><th>Date</th></tr>
<tr><td><a>Hypertension in Adults: Screening: adults 18 years or older without known hypertension</a></td>
<td>The USPSTF recommends screening for hypertension in adults 18 years or older with office blood pressure measurement.</td>
<td>A</td><td>April 2021 *</td></tr></table>"""


def test_statpearls_keeps_management_sections_with_license_and_link():
    article = osrc.statpearls_article(STATPEARLS)
    assert article["title"] == "Community-Acquired Pneumonia" and article["license"] == "CC BY-NC-ND 4.0"
    passages = osrc.statpearls_passages(article, nbk="NBK430749", retrieved="2026-12-02")
    sections = {passage["metadata"]["section"] for passage in passages}
    assert sections == {"Treatment / Management"}  # etiology and quiz questions are not decision support
    text = passages[0]["text"]
    assert "amoxicillin or doxycycline" in text and "Inpatient:" in text and "beta-lactam plus a macrolide" in text
    assert "[12]" not in text and "[]" not in text  # citation markers removed cleanly
    assert passages[0]["metadata"]["url"] == "https://www.ncbi.nlm.nih.gov/books/NBK430749/"


def test_open_access_article_keeps_abstract_and_recommendations_not_methods():
    article = osrc.jats_article(JATS)
    assert article["pmcid"] == "PMC8654104" and article["journal"] == "Hypertension" and article["year"] == "2022"
    passages = osrc.jats_passages(article, source="PMC Open Access", kind="guideline", retrieved="2026-12-02")
    sections = [passage["metadata"]["section"] for passage in passages]
    assert sections == ["Abstract", "Recommendations"]
    assert passages[0]["metadata"]["license"] == "CC BY" and passages[0]["metadata"]["url"].endswith("PMC8654104")
    assert osrc.license_label("https://creativecommons.org/publicdomain/zero/1.0/") == "CC0 1.0"


def test_uspstf_ncd_and_medrt_passages():
    rows = osrc.uspstf_rows(USPSTF)
    assert rows == [{"topic": "Hypertension in Adults: Screening", "population": "adults 18 years or older without known hypertension",
                     "recommendation": rows[0]["recommendation"], "grade": "A", "date": "April 2021"}]
    passage = osrc.uspstf_passages(rows, url="https://example.test", retrieved="2026-12-02")[0]
    assert "Grade A" in passage["text"] and passage["metadata"]["source"] == "USPSTF"
    ncd = osrc.ncd_passages({"title": "Glycated Hemoglobin/Glycated Protein", "document_display_id": "190.21", "document_id": 98,
                             "document_version": 2, "indications_limitations": "Glycated hemoglobin is covered for diabetes management. " * 5})
    assert ncd[0]["metadata"]["title"] == "NCD 190.21 Glycated Hemoglobin/Glycated Protein" and "ncdid=98" in ncd[0]["metadata"]["url"]
    medrt = osrc.medrt_passages("Heart failure", "Heart Failure", "D006333", ["furosemide"], ["cilostazol", "dronedarone"])
    assert [item["metadata"]["section"] for item in medrt] == ["Contraindicated with", "May treat"]
    assert "cilostazol, dronedarone" in medrt[0]["text"]


def test_evidence_plan_serves_every_problem_from_the_best_sources_first():
    plan = cds_agent.evidence_plan(["Heart failure", "Gout"], ["Furosemide"])
    tier_one = [(item[1], item[3]["sources"]) for item in plan if item[0] == 1]
    assert tier_one[:3] == [("Heart failure", ("knowledge_base_harrison.docx",)), ("Heart failure", ("StatPearls",)),
                            ("Heart failure", cds_agent.GUIDELINE_SOURCES)]
    assert {topic for topic, _ in tier_one} == {"Heart failure", "Gout"}  # both problems get tier-1 evidence first
    assert any(item[3]["sources"] == ("MED-RT",) and item[3]["sections"] == ("Contraindicated with",) for item in plan)
    assert any(item[1] == "Furosemide" and item[3]["sources"] == ("FDA drug label",) for item in plan)
    only = cds_agent.evidence_plan(["Gout"], [], groups={"harrison", "medlineplus"})
    assert {item[3]["sources"][0] for item in only} == {"knowledge_base_harrison.docx", "MedlinePlus"}


def test_grounded_passages_mix_sources_and_keep_links(monkeypatch):
    import app.rag.retriever as retriever

    def fake_chunks(query, results=1, sources=None, title=None, sections=None):
        source = (sources or ("knowledge_base_harrison.docx",))[0]
        return [{"text": f"{source} evidence for {query}", "distance": 0.5,
                 "metadata": {"source": source, "title": f"{source}: {query}", "section": (sections or ("",))[0], "chunk": len(query),
                              "url": f"https://example.test/{source}", "license": "test"}}]

    monkeypatch.setattr(retriever, "retrieve_chunks", fake_chunks)
    monkeypatch.setenv("CDS_SOURCES", "all")
    passages = cds_agent.grounded_passages(EncounterContext(assessment="1) Community-acquired pneumonia"))
    sources = [passage["source"] for passage in passages]
    assert sources[:3] == ["knowledge_base_harrison.docx", "StatPearls", "PMC Open Access"]
    assert {"MedlinePlus", "USPSTF", "CMS NCD", "MED-RT"} <= set(sources)
    assert all(passage["url"] for passage in passages if passage["source"] != "knowledge_base_harrison.docx")
    assert passages[1]["label"].startswith("StatPearls · StatPearls: Community-acquired pneumonia") and "Treatment / Management" in passages[1]["label"]


def test_on_topic_rejects_neighbouring_diseases():
    on_topic = cds_agent._on_topic
    assert on_topic("Essential hypertension, stage 2", {"title": "Essential Hypertension"}, "")
    assert not on_topic("Essential hypertension, stage 2", {"title": "Pulmonary Hypertension"}, "")
    assert not on_topic("Type 2 diabetes mellitus with hyperglycemia", {"title": "Prediabetes"}, "")
    assert not on_topic("Type 2 diabetes mellitus with hyperglycemia", {"title": "Type 1 Diabetes"}, "")
    assert not on_topic("Chronic kidney disease stage 3a", {"title": "Acute Kidney Injury"}, "")
    assert not on_topic("Major depressive disorder", {"title": "Bipolar Disorder"}, "the depressive phase of bipolar disorder")
    assert on_topic("Major depressive disorder", {"title": "Depression"}, "")
    assert cds_agent.encounter_problems(EncounterContext(assessment="Primary hypothyroidism, newly diagnosed.")) == [
        "Primary hypothyroidism, newly diagnosed"]
    assert cds_agent.encounter_problems(EncounterContext(assessment="Acute uncomplicated cystitis. Essential hypertension, stage 2.")) == [
        "Acute uncomplicated cystitis", "Essential hypertension, stage 2"]
    assert cds_agent.encounter_problems(EncounterContext(assessment="Asthma vs. COPD exacerbation.")) == ["Asthma vs. COPD exacerbation"]
    assert cds_agent.core_terms("Type 2 diabetes mellitus with hyperglycemia") == "type 2 diabetes hyperglycemia"


def test_statpearls_title_matching_prefers_the_real_clinical_chapter():
    from app.scripts.fetch_open_knowledge import STATPEARLS_TITLES, _title_score

    names = ["Migraine"] + STATPEARLS_TITLES["Migraine"] + ["Migraine Disorders", "Migraine"]
    assert _title_score("Migraine Headache", names) > _title_score("Migraine Medications", names)
    hypertension = ["Hypertension"] + STATPEARLS_TITLES["Hypertension"] + ["Hypertension", "High Blood Pressure"]
    assert _title_score("Essential Hypertension", hypertension) > _title_score("Portal Hypertension", hypertension)
    assert _title_score("Osteoporosis (Archived)", ["Osteoporosis in Females"]) < 40  # outdated chapters lose
    assert _title_score("Hypertension (Nursing)", ["Hypertension"]) < _title_score("Hypertension", ["Hypertension"])
