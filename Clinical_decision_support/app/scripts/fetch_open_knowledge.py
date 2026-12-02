r"""Fetch open clinical knowledge into the CDS knowledge base (run when online; the snapshot is committed).

    .venv\Scripts\python -m app.scripts.fetch_open_knowledge                      # every source
    .venv\Scripts\python -m app.scripts.fetch_open_knowledge --only uspstf,cms_ncd # some sources
    .venv\Scripts\python -m app.scripts.fetch_open_knowledge --statpearls-archive C:\path\statpearls_NBK430685.tar.gz

Sources, with their public APIs (no keys needed):
  statpearls   NCBI Bookshelf open-access archive   https://ftp.ncbi.nlm.nih.gov/pub/litarch/ (file_list.csv)
  pmc_oa       Europe PMC REST (CC BY / CC0 only)   https://www.ebi.ac.uk/europepmc/webservices/rest/
  cdc_mmwr     CDC MMWR Recommendations and Reports, full text via Europe PMC
  uspstf       USPSTF A and B recommendations       https://www.uspreventiveservicestaskforce.org/
  cms_ncd      Medicare Coverage Database API       https://api.coverage.cms.gov/
  medrt        NLM RxClass (MED-RT relations)       https://rxnav.nlm.nih.gov/RxClassAPIs.html
  medlineplus  MedlinePlus web service              https://wsearch.nlm.nih.gov/ws/query
  fda_labels   openFDA drug labels                  https://api.fda.gov/drug/label.json

Writes knowledge_base/open_sources/<source>.jsonl, knowledge_base/kb_manifest.json and the catalog of every
document with its link (knowledge_base/KB_Source_Catalog.xlsx). The next CDS request re-indexes automatically
because the manifest version changes; laptops without internet use the committed snapshot.
"""

from __future__ import annotations

import argparse
import json
import re
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path

import requests

from app.rag import open_sources as osrc

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "knowledge_base" / "open_sources"
MANIFEST = ROOT / "knowledge_base" / "kb_manifest.json"
CATALOG = ROOT / "knowledge_base" / "KB_Source_Catalog.xlsx"
CACHE = Path.home() / ".cache" / "nuucare_kb"
STATPEARLS_URL = "https://ftp.ncbi.nlm.nih.gov/pub/litarch/3d/12/statpearls_NBK430685.tar.gz"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "NuuCare-knowledge-builder/1.0"
TODAY = date.today().isoformat()

# name, MedlinePlus topic, MeSH / MED-RT disease name, title phrase for guideline search, words that mean another disease
TOPICS = (
    ("Hypertension", "High Blood Pressure", "Hypertension", '"hypertension"', "pulmonary|portal|intracranial|ocular|pregnan|preeclampsia|child|pediatric"),
    ("Heart failure", "Heart Failure", "Heart Failure", '"heart failure"', "pediatric|child"),
    ("Atrial fibrillation", "Atrial Fibrillation", "Atrial Fibrillation", '"atrial fibrillation"', ""),
    ("Coronary artery disease", "Coronary Artery Disease", "Coronary Artery Disease", '"coronary artery disease" OR "chronic coronary"', ""),
    ("Acute coronary syndrome", "Heart Attack", "Acute Coronary Syndrome", '"acute coronary syndrome" OR "myocardial infarction"', ""),
    ("Stable angina", "Angina", "Angina, Stable", '"angina"', ""),
    ("Hyperlipidemia", "Cholesterol", "Hyperlipidemias", '"dyslipidemia" OR "hypercholesterolemia" OR "hyperlipidemia"', "familial|child"),
    ("Peripheral arterial disease", "Peripheral Arterial Disease", "Peripheral Arterial Disease", '"peripheral artery disease" OR "peripheral arterial disease"', ""),
    ("Deep vein thrombosis", "Deep Vein Thrombosis", "Venous Thrombosis", '"venous thromboembolism" OR "deep vein thrombosis"', "cancer|pregnan|child"),
    ("Pulmonary embolism", "Pulmonary Embolism", "Pulmonary Embolism", '"pulmonary embolism"', "pregnan"),
    ("Aortic stenosis", "Heart Valve Diseases", "Aortic Valve Stenosis", '"aortic stenosis"', ""),
    ("Syncope", "Fainting", "Syncope", '"syncope"', "child"),
    ("Pulmonary hypertension", "Pulmonary Hypertension", "Hypertension, Pulmonary", '"pulmonary hypertension"', "newborn|neonat|child"),
    ("Asthma", "Asthma", "Asthma", '"asthma"', "child|pediatric|paediatric"),
    ("Chronic obstructive pulmonary disease", "COPD", "Pulmonary Disease, Chronic Obstructive", '"chronic obstructive pulmonary disease" OR "COPD"', ""),
    ("Community-acquired pneumonia", "Pneumonia", "Pneumonia", '"community-acquired pneumonia"', "child|pediatric|paediatric"),
    ("Obstructive sleep apnea", "Sleep Apnea", "Sleep Apnea, Obstructive", '"obstructive sleep apnea" OR "obstructive sleep apnoea"', "child"),
    ("Acute bronchitis", "Acute Bronchitis", "Bronchitis", '"acute bronchitis" OR "acute cough"', ""),
    ("Influenza", "Flu", "Influenza, Human", '"influenza"', "avian|swine|vaccine effectiveness"),
    ("COVID-19", "COVID-19", "COVID-19", '"COVID-19" AND (treatment OR management)', "vaccine hesitancy"),
    ("Urinary tract infection", "Urinary Tract Infections", "Urinary Tract Infections", '"urinary tract infection" OR "urinary tract infections"', "child|catheter"),
    ("Pyelonephritis", "Kidney Infections", "Pyelonephritis", '"pyelonephritis"', "child"),
    ("Cellulitis", "Cellulitis", "Cellulitis", '"cellulitis" OR "skin and soft tissue infection"', ""),
    ("Sepsis", "Sepsis", "Sepsis", '"sepsis" OR "septic shock"', "neonat|child|pediatric"),
    ("Acute sinusitis", "Sinusitis", "Sinusitis", '"rhinosinusitis" OR "sinusitis"', "fungal|child"),
    ("Streptococcal pharyngitis", "Strep Throat", "Pharyngitis", '"pharyngitis" OR "sore throat"', ""),
    ("Acute otitis media", "Ear Infections", "Otitis Media", '"otitis media"', ""),
    ("Clostridioides difficile infection", "C. diff Infections", "Clostridium Infections", '"Clostridioides difficile" OR "Clostridium difficile"', ""),
    ("HIV infection", "HIV", "HIV Infections", '"HIV" AND (treatment OR antiretroviral OR prophylaxis)', ""),
    ("Herpes zoster", "Shingles", "Herpes Zoster", '"herpes zoster"', ""),
    ("Lyme disease", "Lyme Disease", "Lyme Disease", '"Lyme disease"', ""),
    ("Sexually transmitted infections", "Sexually Transmitted Infections", "Gonorrhea", '"sexually transmitted infections" OR "gonorrhoea" OR "chlamydia"', ""),
    ("Type 2 diabetes", "Diabetes Type 2", "Diabetes Mellitus, Type 2", '"type 2 diabetes"', "child|youth|pregnan|gestational"),
    ("Type 1 diabetes", "Diabetes Type 1", "Diabetes Mellitus, Type 1", '"type 1 diabetes"', ""),
    ("Diabetic ketoacidosis", "Diabetic Ketoacidosis", "Diabetic Ketoacidosis", '"diabetic ketoacidosis"', ""),
    ("Hypoglycemia", "Hypoglycemia", "Hypoglycemia", '"hypoglycemia" OR "hypoglycaemia"', "neonat"),
    ("Prediabetes", "Prediabetes", "Prediabetic State", '"prediabetes"', ""),
    ("Hypothyroidism", "Hypothyroidism", "Hypothyroidism", '"hypothyroidism"', "congenital|pregnan"),
    ("Hyperthyroidism", "Hyperthyroidism", "Hyperthyroidism", '"hyperthyroidism" OR "Graves"', "pregnan"),
    ("Obesity", "Obesity", "Obesity", '"obesity" AND (management OR treatment)', "child|adolescent|pediatric|hypoventilation|set-point|stigma"),
    ("Osteoporosis", "Osteoporosis", "Osteoporosis", '"osteoporosis"', ""),
    ("Vitamin D deficiency", "Vitamin D", "Vitamin D Deficiency", '"vitamin D deficiency"', ""),
    ("Adrenal insufficiency", "Adrenal Insufficiency and Addison's Disease", "Adrenal Insufficiency", '"adrenal insufficiency"', ""),
    ("Chronic kidney disease", "Chronic Kidney Disease", "Renal Insufficiency, Chronic", '"chronic kidney disease"', "child"),
    ("Acute kidney injury", "Kidney Failure", "Acute Kidney Injury", '"acute kidney injury"', "child|neonat"),
    ("Hyponatremia", "Sodium", "Hyponatremia", '"hyponatremia" OR "hyponatraemia"', ""),
    ("Hyperkalemia", "Potassium", "Hyperkalemia", '"hyperkalemia" OR "hyperkalaemia"', ""),
    ("Kidney stones", "Kidney Stones", "Kidney Calculi", '"kidney stones" OR "nephrolithiasis" OR "urolithiasis"', "child"),
    ("Gastroesophageal reflux disease", "GERD", "Gastroesophageal Reflux", '"gastroesophageal reflux" OR "gastro-oesophageal reflux"', "infant|child"),
    ("Peptic ulcer disease", "Peptic Ulcer", "Peptic Ulcer", '"peptic ulcer"', ""),
    ("Helicobacter pylori infection", "Helicobacter Pylori Infections", "Helicobacter Infections", '"Helicobacter pylori"', ""),
    ("Irritable bowel syndrome", "Irritable Bowel Syndrome", "Irritable Bowel Syndrome", '"irritable bowel syndrome"', ""),
    ("Crohn disease", "Crohn's Disease", "Crohn Disease", '"Crohn\'s disease" OR "Crohn disease"', "child|pediatric"),
    ("Ulcerative colitis", "Ulcerative Colitis", "Colitis, Ulcerative", '"ulcerative colitis"', "child|pediatric"),
    ("Acute pancreatitis", "Pancreatitis", "Pancreatitis", '"acute pancreatitis"', ""),
    ("Cirrhosis", "Cirrhosis", "Liver Cirrhosis", '"cirrhosis"', "biliary"),
    ("Fatty liver disease", "Fatty Liver Disease", "Fatty Liver", '"fatty liver disease" OR "MASLD" OR "NAFLD"', "child"),
    ("Hepatitis C", "Hepatitis C", "Hepatitis C", '"hepatitis C"', ""),
    ("Hepatitis B", "Hepatitis B", "Hepatitis B", '"hepatitis B"', ""),
    ("Gastrointestinal bleeding", "Gastrointestinal Bleeding", "Gastrointestinal Hemorrhage", '"gastrointestinal bleeding" OR "gastrointestinal haemorrhage"', ""),
    ("Diverticulitis", "Diverticulosis and Diverticulitis", "Diverticulitis", '"diverticulitis"', ""),
    ("Constipation", "Constipation", "Constipation", '"constipation"', "child|infant"),
    ("Acute gastroenteritis", "Gastroenteritis", "Gastroenteritis", '"gastroenteritis" OR "acute diarrhea" OR "acute diarrhoea"', "child"),
    ("Migraine", "Migraine", "Migraine Disorders", '"migraine"', "child|pediatric"),
    ("Ischemic stroke", "Stroke", "Stroke", '"ischemic stroke" OR "ischaemic stroke"', ""),
    ("Transient ischemic attack", "Transient Ischemic Attack", "Ischemic Attack, Transient", '"transient ischemic attack" OR "transient ischaemic attack"', ""),
    ("Epilepsy", "Epilepsy", "Epilepsy", '"epilepsy" OR "seizure"', "child|neonat|dog"),
    ("Parkinson disease", "Parkinson's Disease", "Parkinson Disease", '"Parkinson\'s disease" OR "Parkinson disease"', ""),
    ("Dementia", "Dementia", "Alzheimer Disease", '"dementia" OR "Alzheimer"', ""),
    ("Peripheral neuropathy", "Peripheral Nerve Disorders", "Peripheral Nervous System Diseases", '"diabetic neuropathy" OR "peripheral neuropathy"', ""),
    ("Low back pain", "Back Pain", "Low Back Pain", '"low back pain"', ""),
    ("Tension-type headache", "Headache", "Tension-Type Headache", '"tension-type headache"', "child"),
    ("Major depressive disorder", "Depression", "Depressive Disorder, Major", '"major depressive disorder" OR "depression" AND (treatment OR management)', "child|adolescent|postpartum"),
    ("Generalized anxiety disorder", "Anxiety", "Anxiety Disorders", '"generalized anxiety disorder" OR "anxiety disorders"', "child"),
    ("Bipolar disorder", "Bipolar Disorder", "Bipolar Disorder", '"bipolar disorder"', "child"),
    ("Insomnia", "Insomnia", "Sleep Initiation and Maintenance Disorders", '"insomnia"', "child"),
    ("Alcohol use disorder", "Alcohol Use Disorder (AUD)", "Alcoholism", '"alcohol use disorder" OR "alcohol withdrawal"', ""),
    ("Opioid use disorder", "Opioid Misuse and Addiction", "Opioid-Related Disorders", '"opioid use disorder"', ""),
    ("Tobacco use", "Quitting Smoking", "Tobacco Use Disorder", '"smoking cessation" OR "tobacco cessation"', ""),
    ("Attention-deficit/hyperactivity disorder", "Attention Deficit Hyperactivity Disorder", "Attention Deficit Disorder with Hyperactivity", '"ADHD" OR "attention-deficit"', ""),
    ("Osteoarthritis", "Osteoarthritis", "Osteoarthritis", '"osteoarthritis"', ""),
    ("Rheumatoid arthritis", "Rheumatoid Arthritis", "Arthritis, Rheumatoid", '"rheumatoid arthritis"', ""),
    ("Gout", "Gout", "Gout", '"gout"', ""),
    ("Fibromyalgia", "Fibromyalgia", "Fibromyalgia", '"fibromyalgia"', ""),
    ("Iron deficiency anemia", "Anemia", "Anemia, Iron-Deficiency", '"iron deficiency anemia" OR "iron deficiency anaemia"', "child|pregnan"),
    ("Vitamin B12 deficiency", "Vitamin B", "Vitamin B 12 Deficiency", '"vitamin B12 deficiency"', ""),
    ("Benign prostatic hyperplasia", "Enlarged Prostate (BPH)", "Prostatic Hyperplasia", '"benign prostatic hyperplasia" OR "lower urinary tract symptoms"', ""),
    ("Erectile dysfunction", "Erectile Dysfunction", "Erectile Dysfunction", '"erectile dysfunction"', ""),
    ("Menopause", "Menopause", "Hot Flashes", '"menopause" OR "menopausal"', ""),
    ("Polycystic ovary syndrome", "Polycystic Ovary Syndrome", "Polycystic Ovary Syndrome", '"polycystic ovary syndrome"', "adolescent"),
    ("Urinary incontinence", "Urinary Incontinence", "Urinary Incontinence", '"urinary incontinence"', "child"),
    ("Atopic dermatitis", "Eczema", "Dermatitis, Atopic", '"atopic dermatitis" OR "eczema"', "infant"),
    ("Psoriasis", "Psoriasis", "Psoriasis", '"psoriasis"', ""),
    ("Acne", "Acne", "Acne Vulgaris", '"acne"', ""),
    ("Allergic rhinitis", "Hay Fever", "Rhinitis, Allergic", '"allergic rhinitis"', "child"),
    ("Glaucoma", "Glaucoma", "Glaucoma", '"glaucoma"', "congenital"),
    ("Anaphylaxis", "Anaphylaxis", "Anaphylaxis", '"anaphylaxis"', ""),
    ("Chest pain", "Chest Pain", "Chest Pain", '"chest pain"', "child"),
    ("Falls in older adults", "Falls", "Accidental Falls", '"falls" AND (prevention OR "older adults")', ""),
    ("Diabetic foot ulcer", "Diabetic Foot", "Diabetic Foot", '"diabetic foot"', ""),
    ("Diabetic retinopathy", "Diabetic Eye Problems", "Diabetic Retinopathy", '"diabetic retinopathy"', ""),
    ("Hypertriglyceridemia", "Triglycerides", "Hypertriglyceridemia", '"hypertriglyceridemia" OR "hypertriglyceridaemia"', ""),
)
DRUGS = (
    "metformin", "insulin glargine", "insulin lispro", "empagliflozin", "dapagliflozin", "semaglutide", "liraglutide", "dulaglutide",
    "tirzepatide", "sitagliptin", "glipizide", "glimepiride", "pioglitazone", "lisinopril", "enalapril", "losartan", "valsartan",
    "olmesartan", "sacubitril and valsartan", "amlodipine", "diltiazem", "verapamil", "hydrochlorothiazide", "chlorthalidone",
    "metoprolol", "carvedilol", "bisoprolol", "atenolol", "spironolactone", "eplerenone", "furosemide", "torsemide", "hydralazine",
    "isosorbide mononitrate", "nitroglycerin", "digoxin", "amiodarone", "apixaban", "rivaroxaban", "dabigatran", "warfarin",
    "enoxaparin", "heparin", "clopidogrel", "ticagrelor", "aspirin", "atorvastatin", "rosuvastatin", "simvastatin", "pravastatin",
    "ezetimibe", "albuterol", "fluticasone", "budesonide and formoterol", "tiotropium", "montelukast", "ipratropium", "amoxicillin",
    "amoxicillin and clavulanate potassium", "azithromycin", "doxycycline", "cephalexin", "ceftriaxone", "levofloxacin",
    "ciprofloxacin", "nitrofurantoin", "sulfamethoxazole and trimethoprim", "clindamycin", "metronidazole", "vancomycin",
    "oseltamivir", "valacyclovir", "nirmatrelvir and ritonavir", "sertraline", "escitalopram", "citalopram", "fluoxetine",
    "bupropion", "venlafaxine", "duloxetine", "mirtazapine", "trazodone", "quetiapine", "aripiprazole", "lithium carbonate",
    "lamotrigine", "levetiracetam", "buspirone", "zolpidem", "hydroxyzine", "levothyroxine", "methimazole", "omeprazole",
    "pantoprazole", "famotidine", "ondansetron", "ibuprofen", "naproxen", "acetaminophen", "celecoxib", "tramadol", "oxycodone",
    "buprenorphine and naloxone", "naloxone", "naltrexone", "varenicline", "sumatriptan", "rizatriptan", "topiramate", "propranolol",
    "amitriptyline", "gabapentin", "pregabalin", "prednisone", "methylprednisolone", "dexamethasone", "methotrexate",
    "hydroxychloroquine", "colchicine", "allopurinol", "febuxostat", "alendronate", "tamsulosin", "finasteride", "sildenafil",
    "tadalafil", "oxybutynin", "mirabegron", "estradiol", "donepezil", "memantine", "carbidopa and levodopa", "ropinirole",
    "cyclobenzaprine", "potassium chloride", "epinephrine", "cetirizine",
)
LABEL_SECTIONS = (
    ("indications_and_usage", "Indications and usage"), ("dosage_and_administration", "Dosage and administration"),
    ("contraindications", "Contraindications"), ("warnings_and_cautions", "Warnings and precautions"), ("warnings", "Warnings"),
    ("drug_interactions", "Drug interactions"), ("adverse_reactions", "Adverse reactions"),
)
SOURCES = {
    "statpearls": {"label": "StatPearls", "publisher": "StatPearls Publishing via NCBI Bookshelf (NLM)",
                   "website": "https://www.ncbi.nlm.nih.gov/books/NBK430685/", "api": "https://ftp.ncbi.nlm.nih.gov/pub/litarch/ (open-access archive)",
                   "license": "CC BY-NC-ND 4.0 (non-commercial, no derivatives): demo use; license from StatPearls for production"},
    "pmc_oa": {"label": "PMC Open Access guidelines & reviews", "publisher": "Journals in PubMed Central, via Europe PMC",
               "website": "https://europepmc.org/", "api": f"{EPMC}/search", "license": "CC BY or CC0 only (commercial use with attribution)"},
    "cdc_mmwr": {"label": "CDC MMWR Recommendations and Reports", "publisher": "Centers for Disease Control and Prevention",
                 "website": "https://www.cdc.gov/mmwr/", "api": f"{EPMC}/search (JOURNAL:\"MMWR Recomm Rep\")", "license": osrc.PUBLIC_DOMAIN},
    "uspstf": {"label": "USPSTF A and B recommendations", "publisher": "U.S. Preventive Services Task Force (AHRQ)",
               "website": "https://www.uspreventiveservicestaskforce.org/uspstf/recommendation-topics/uspstf-a-and-b-recommendations",
               "api": "Recommendation table (HTML)", "license": osrc.PUBLIC_DOMAIN},
    "cms_ncd": {"label": "CMS National Coverage Determinations", "publisher": "Centers for Medicare & Medicaid Services",
                "website": "https://www.cms.gov/medicare-coverage-database/", "api": "https://api.coverage.cms.gov/v1/",
                "license": osrc.PUBLIC_DOMAIN + "; CPT codes, if any, are copyright AMA"},
    "medrt": {"label": "MED-RT drug-disease relations", "publisher": "U.S. Department of Veterans Affairs, via NLM RxClass",
              "website": "https://mor.nlm.nih.gov/RxClass/", "api": "https://rxnav.nlm.nih.gov/REST/rxclass/", "license": osrc.PUBLIC_DOMAIN},
    "medlineplus": {"label": "MedlinePlus health topics", "publisher": "National Library of Medicine",
                    "website": "https://medlineplus.gov/", "api": "https://wsearch.nlm.nih.gov/ws/query", "license": osrc.PUBLIC_DOMAIN},
    "fda_labels": {"label": "FDA drug labels", "publisher": "U.S. Food and Drug Administration (openFDA)",
                   "website": "https://dailymed.nlm.nih.gov/", "api": "https://api.fda.gov/drug/label.json", "license": osrc.PUBLIC_DOMAIN},
}


def _get(url: str, *, params: dict | None = None, timeout: int = 60, tries: int = 3, pause: float = 0.25) -> requests.Response:
    for attempt in range(tries):
        try:
            response = SESSION.get(url, params=params, timeout=timeout)
            if response.status_code in {429, 500, 502, 503, 504} and attempt < tries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            time.sleep(pause)
            return response
        except requests.RequestException:
            if attempt == tries - 1:
                raise
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(url)


# ------------------------------------------------------------------ fetchers: each returns (passages, missing)
def fetch_medlineplus() -> tuple[list[dict], list[str]]:
    out, missing = [], []
    for term in dict.fromkeys(topic[1] for topic in TOPICS):
        response = _get("https://wsearch.nlm.nih.gov/ws/query", params={"db": "healthTopics", "term": term, "retmax": 1})
        try:
            document = ET.fromstring(response.content[:2_000_000]).find(".//document")
        except ET.ParseError:
            document = None
        fields = {c.get("name"): osrc.clean("".join(c.itertext())) for c in document.findall("content")} if document is not None else {}
        summary = fields.get("FullSummary") or ""
        if len(summary) < 200:
            missing.append(term)
            continue
        title = fields.get("title") or term
        out += osrc.chunks(f"{title}. {summary}", {"source": "MedlinePlus", "title": title, "section": "Health topic summary",
                                                   "url": document.get("url", ""), "retrieved": TODAY, "license": osrc.PUBLIC_DOMAIN})
    return out, missing


def fetch_fda_labels() -> tuple[list[dict], list[str]]:
    out, missing = [], []
    for drug in DRUGS:
        response = _get("https://api.fda.gov/drug/label.json", params={"search": f'openfda.generic_name:"{drug}"', "limit": 1})
        results = response.json().get("results") if response.status_code == 200 else []
        if not results:
            missing.append(drug)
            continue
        label = results[0]
        set_id = label.get("set_id", "")
        url = f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={set_id}" if set_id else "https://open.fda.gov/apis/drug/label/"
        for key, section in LABEL_SECTIONS:
            if key == "warnings" and label.get("warnings_and_cautions"):
                continue
            text = osrc.clean(" ".join(label.get(key) or []))
            if len(text) >= 80:
                out += osrc.chunks(f"{drug.title()} - {section}. {text[:6000]}", {
                    "source": "FDA drug label", "title": drug.title(), "section": section, "url": url, "retrieved": TODAY,
                    "license": osrc.PUBLIC_DOMAIN, "effective_time": label.get("effective_time", "")})
    return out, missing


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]+", " ", text.lower().replace("'s", "").replace("’s", "")).split()


# StatPearls chapter titles that differ from the topic name (tried right after the name)
STATPEARLS_TITLES = {
    'Hypertension': ['Essential Hypertension'],
    'COVID-19': ['Features, Evaluation, and Treatment of Coronavirus (COVID-19)'],
    'Falls in older adults': ['Falls and Fall Prevention in Older Adults'],
    "Tension-type headache": ["Muscle Contraction Tension Headache", "Tension Headache"], "Urinary tract infection": ["Urinary Tract Infection", "Acute Cystitis", "Cystitis"],
    "Polycystic ovary syndrome": ["Polycystic Ovarian Disease", "Polycystic Ovary Syndrome"], "Pyelonephritis": ["Acute Pyelonephritis"],
    "Tobacco use": ["Nicotine Addiction", "Tobacco Use Disorder", "Smoking Cessation"], "HIV infection": ["HIV and AIDS", "HIV Antiretroviral Therapy"],
    "Migraine": ["Migraine Headache"], "Diabetic ketoacidosis": ["Diabetic Ketoacidosis"], "Vitamin D deficiency": ["Vitamin D Deficiency"],
    "Major depressive disorder": ["Major Depressive Disorder"], "Generalized anxiety disorder": ["Generalized Anxiety Disorder"],
    "Iron deficiency anemia": ["Iron Deficiency and Microcytic Hypochromic Anemia", "Iron Deficiency Anemia"], "Atopic dermatitis": ["Atopic Dermatitis"], "Sepsis": ["Sepsis", "Bacterial Sepsis"],
    "Epilepsy": ["Epilepsy"], "Dementia": ["Dementia"], "Obesity": ["Obesity Medications: Evidence-Based Management", "Counseling Patients With Obesity"], "Menopause": ["Menopause"], "Chest pain": ["Chest Pain"],
    "Kidney stones": ["Nephrolithiasis", "Urolithiasis"], "Alcohol use disorder": ["Alcohol Use Disorder", "Alcoholism"],
    "Gastrointestinal bleeding": ["Upper Gastrointestinal Bleeding", "Gastrointestinal Bleeding"], "Diverticulitis": ["Diverticular Disease of the Colon", "Diverticulitis"],
    "Fatty liver disease": ["Nonalcoholic Fatty Liver Disease", "Metabolic Dysfunction-Associated Steatotic Liver Disease"],
    "Osteoporosis": ["Osteoporosis"], "Diabetic foot ulcer": ["Diabetic Foot Ulcer", "Diabetic Foot Infections"],
    "Acute gastroenteritis": ["Acute Gastroenteritis", "Gastroenteritis"], "Acute coronary syndrome": ["Acute Coronary Syndrome"],
}
TITLE_PENALTIES = re.compile(r"(?i)\(archived\)|medications?\b|supplements?|prevention|pregnan|pediatric|children|neonat|"
                             r"xanthogranulomatous|euglycemic|nursing|anesthe|in pregnancy|imaging|radiolog|pathology")


def _title_score(title: str, candidates: list[str]) -> int:
    """How well a chapter title names the topic: exact beats prefix beats containment; earlier candidates (the topic's own
    name) beat later ones (MeSH, MedlinePlus wording); archived, drug-list and special-population chapters are penalised."""
    words = _words(title)
    if not words or "review questions" in title.lower():
        return 0
    best = 0
    for rank, candidate in enumerate(candidates):
        wanted = _words(candidate)
        if not wanted:
            continue
        if words == wanted:
            return 100 - 2 * rank  # an exact title is never penalised (explicit titles are listed right after the name)
        elif words[: len(wanted)] == wanted:
            score = 80 - 2 * rank - (len(words) - len(wanted))
        elif set(wanted) <= set(words):
            score = 55 - 2 * rank - (len(words) - len(wanted))
        else:
            continue
        best = max(best, score)
    return max(0, best - (35 if TITLE_PENALTIES.search(title) else 0))


def _management_bonus(article: dict) -> int:
    sections = {title: len(text) for title, text in article["sections"]}
    if sections.get("Treatment / Management", 0) > 500:
        return 6
    return 0 if sections.get("Evaluation", 0) > 300 else -25


def _statpearls_nbk(title: str) -> str:
    """NCBI Bookshelf accession (NBK...) of a StatPearls chapter, for its link (E-utilities esearch + esummary)."""
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    found = _get(f"{base}/esearch.fcgi", params={"db": "books", "term": f'statpearls[book] AND "{title}"[title]', "retmode": "json",
                                                  "retmax": 5}, pause=0.4)
    ids = (found.json().get("esearchresult") or {}).get("idlist") or [] if found.status_code == 200 else []
    if not ids:
        return ""
    summary = _get(f"{base}/esummary.fcgi", params={"db": "books", "id": ",".join(ids), "retmode": "json"}, pause=0.4)
    result = summary.json().get("result") or {} if summary.status_code == 200 else {}
    exact = [result[uid] for uid in result.get("uids", []) if _words(result[uid].get("title", "")) == _words(title)]
    return str((exact or [result.get(uid, {}) for uid in result.get("uids", [])][:1] or [{}])[0].get("accessionid") or "")


def fetch_statpearls(archive: Path | None = None) -> tuple[list[dict], list[str]]:
    """Stream the NCBI open-access StatPearls archive and keep the best chapter for every topic."""
    archive = archive or CACHE / "statpearls_NBK430685.tar.gz"
    if not archive.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        print(f"  downloading {STATPEARLS_URL} (about 2 GB) to {archive}")
        with SESSION.get(STATPEARLS_URL, stream=True, timeout=120) as response, archive.open("wb") as file:
            response.raise_for_status()
            for block in response.iter_content(1 << 20):
                file.write(block)
    candidates = {topic[0]: [topic[0]] + STATPEARLS_TITLES.get(topic[0], []) + [topic[2], topic[1]]
                  + [part.strip().strip('"') for part in topic[3].split(" OR ") if "AND" not in part] for topic in TOPICS}
    exclusions = {topic[0]: topic[4] for topic in TOPICS if topic[4]}  # e.g. pediatric or unrelated chapters
    best: dict[str, tuple[int, dict, str]] = {}
    seen = 0
    with tarfile.open(archive, "r|gz") as tar:
        for member in tar:
            if not member.isfile() or not member.name.endswith((".nxml", ".xml")) or "/nurse-" in member.name:
                continue  # nursing editions duplicate the clinical chapter
            handle = tar.extractfile(member)
            if handle is None:
                continue
            raw = handle.read()
            seen += 1
            match = re.search(rb"<title[^>]*>(.*?)</title>", raw[:20000], flags=re.S)
            title = osrc.clean(match.group(1).decode("utf-8", "ignore")) if match else ""
            scores = {topic: (0 if exclusions.get(topic) and re.search(exclusions[topic], title, re.I) else _title_score(title, names))
                      for topic, names in candidates.items()}
            topic, score = max(scores.items(), key=lambda item: item[1]) if scores else ("", 0)
            if score < 40 or (topic in best and best[topic][0] >= score + 6):
                continue
            article = osrc.statpearls_article(raw)
            if not article or not article["sections"]:
                continue
            score += _management_bonus(article)
            if topic in best and best[topic][0] >= score:
                continue
            chapter_ids = [nbk for nbk in re.findall(r"NBK\d+", raw.decode("utf-8", "ignore")) if nbk != "NBK430685"]
            best[topic] = (score, article, chapter_ids[0] if chapter_ids else "")
    print(f"  StatPearls archive: {seen} chapters scanned, {len(best)} topics matched")
    out = []
    for topic, (_, article, nbk) in sorted(best.items()):
        out += osrc.statpearls_passages(article, nbk=nbk or _statpearls_nbk(article["title"]), retrieved=TODAY)
    return out, [topic[0] for topic in TOPICS if topic[0] not in best]


def _epmc_search(query: str, *, page_size: int = 8, sort: str = "CITED desc") -> list[dict]:
    response = _get(f"{EPMC}/search", params={"query": query, "format": "json", "resultType": "core", "pageSize": page_size, "sort": sort})
    if response.status_code != 200:
        return []
    return response.json().get("resultList", {}).get("result", [])


_NCBI_LOCK = threading.Lock()
_NCBI_LAST = [0.0]


def _ncbi_slot() -> None:
    """NCBI E-utilities allow 3 requests per second without an API key: space calls across threads."""
    with _NCBI_LOCK:
        wait = 0.36 - (time.monotonic() - _NCBI_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _NCBI_LAST[0] = time.monotonic()


def _epmc_article(pmcid: str) -> dict | None:
    """Open-access full text (JATS) of a PMC article: NCBI E-utilities first (fast and stable), then Europe PMC."""
    try:
        _ncbi_slot()
        response = _get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                        params={"db": "pmc", "id": pmcid.upper().removeprefix("PMC"), "retmode": "xml"}, timeout=60, tries=2, pause=0.0)
        if response.status_code == 200 and b"<article" in response.content[:5000]:
            article = osrc.jats_article(response.content)
            if article and (article["sections"] or article["abstract"]):
                return article
    except requests.RequestException:
        pass
    try:
        response = _get(f"{EPMC}/{pmcid}/fullTextXML", timeout=45, tries=1)
    except requests.RequestException:
        return None
    return osrc.jats_article(response.content) if response.status_code == 200 and response.content.strip().startswith(b"<") else None


GOOD_TITLE = re.compile(r"(?i)guideline|management|treatment|therapy|therapeutic|recommendation|consensus|diagnosis|approach|"
                        r"update|practice|clinical review|overview")
WEAK_TITLE = re.compile(r"(?i)pattern|trend|prevalence|incidence|cost|economic|research priorit|protocol|survey|perception|knowledge|"
                        r"attitude|adherence|cohort|association|real-world|retrospective|bibliometric|vaccination against|concordance|"
                        r"usage|utili[sz]ation|mendelian|machine learning|artificial intelligence|covid-19 pandemic")


ANIMAL = re.compile(r"(?i)veterinar|canine|feline|\bdogs?\b|\bcats?\b|equine|bovine|murine|\bmice\b|\brats?\b|animal model")


def _article_rank(hit: dict) -> tuple[int, int]:
    """Clinical-guidance titles first (management, treatment, guideline), studies of trends or costs last; then citations."""
    title = hit.get("title") or ""
    return (2 * bool(GOOD_TITLE.search(title)) - 3 * bool(WEAK_TITLE.search(title)), int(hit.get("citedByCount") or 0))


def _pmc_topic(topic: tuple, used: set[str], lock: threading.Lock) -> tuple[str, list[dict], int]:
    name, _, _, phrase, exclude = topic
    licenses = "(LICENSE:cc-by OR LICENSE:cc0)"
    out, picked = [], 0
    for kind, clause in (("guideline", '(PUB_TYPE:"practice guideline" OR PUB_TYPE:"guideline" OR TITLE:guideline OR TITLE:consensus OR TITLE:recommendations)'),
                         ("review", "PUB_TYPE:review")):
        query = f"TITLE:({phrase}) AND {clause} AND {licenses} AND PUB_YEAR:[2016 TO 2026] AND LANG:eng"
        # Newest 25 open-license hits (fast on Europe PMC), then the most cited of those: current and well used.
        hits = sorted(_epmc_search(query, page_size=25, sort="P_PDATE_D desc"), key=_article_rank, reverse=True)
        attempts = 0
        for hit in hits:
            pmcid, title = hit.get("pmcid") or "", hit.get("title") or ""
            if not pmcid or hit.get("isOpenAccess") != "Y" or (exclude and re.search(exclude, title, re.I)) or ANIMAL.search(title):
                continue
            with lock:
                if pmcid in used:
                    continue
                used.add(pmcid)
            if attempts >= 3:
                break
            attempts += 1
            article = _epmc_article(pmcid)
            if not article or (not article["sections"] and not article["abstract"]):
                continue
            article["pmcid"] = pmcid
            passages = osrc.jats_passages(article, source="PMC Open Access", kind=kind, retrieved=TODAY,
                                          license_override=osrc.license_label(article.get("license_url", ""), hit.get("license", "")))
            for passage in passages:
                passage["metadata"]["topic"] = name
                passage["metadata"]["cited_by"] = int(hit.get("citedByCount") or 0)
            out += passages
            picked += 1
            break
    return name, out, picked


def fetch_pmc_oa(workers: int = 6) -> tuple[list[dict], list[str]]:
    """Per topic: the most-cited recent open guideline and open review (CC BY / CC0, 2016 onwards), fetched in parallel."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    used: set[str] = set()
    lock = threading.Lock()
    results: dict[str, tuple[list[dict], int]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_pmc_topic, topic, used, lock): topic[0] for topic in TOPICS}
        for future in as_completed(futures):
            try:
                name, passages, picked = future.result()
            except Exception as error:  # noqa: BLE001 - one topic failing should not lose the others
                name, passages, picked = futures[future], [], 0
                print(f"    pmc_oa {name}: failed ({type(error).__name__})", flush=True)
            results[name] = (passages, picked)
            print(f"    pmc_oa {name}: {picked} article(s) [{len(results)}/{len(TOPICS)}]", flush=True)
    out = [passage for topic in TOPICS for passage in results.get(topic[0], ([], 0))[0]]
    return out, [topic[0] for topic in TOPICS if not results.get(topic[0], ([], 0))[1]]


CLINICAL_MMWR = re.compile(r"(?i)recommend|treatment|prophylaxis|vaccin|guideline|prescrib|screening|testing|management|prevention of")
NON_CLINICAL_MMWR = re.compile(r"(?i)program evaluation|operational guidance|investigating|surveillance|framework|laborator(y|ies) guidance")


SUPERSEDED_MMWR = re.compile(r"(?i)sexually transmitted diseases treatment guidelines, 2015|prescribing opioids for chronic pain .* 2016|"
                             r"contraceptive use, 2016")


def mmwr_series(title: str) -> str:
    """A recurring recommendation (e.g. yearly influenza vaccines) without its year, so only the newest is kept."""
    text = re.sub(r"(?i)\b(19|20)\d{2}(\s*[-\u2013]\s*\d{2,4})?\b|influenza season|united states|[^a-z ]", " ", title.lower())
    return " ".join(text.split()[:8])


def fetch_cdc_mmwr() -> tuple[list[dict], list[str]]:
    hits = _epmc_search('JOURNAL:"MMWR Recomm Rep" AND PUB_YEAR:[2014 TO 2026]', page_size=100, sort="P_PDATE_D desc")
    out, skipped, series = [], [], set()
    for hit in hits:  # newest first, so the first of a series is the current one
        title, pmcid = hit.get("title") or "", hit.get("pmcid") or ""
        if not pmcid or not CLINICAL_MMWR.search(title) or NON_CLINICAL_MMWR.search(title) or SUPERSEDED_MMWR.search(title) \
                or mmwr_series(title) in series:
            skipped.append(title[:80])
            continue
        series.add(mmwr_series(title))
        article = _epmc_article(pmcid)
        if not article:
            skipped.append(title[:80])
            continue
        article["pmcid"] = pmcid
        out += osrc.jats_passages(article, source="CDC MMWR", kind="guideline", retrieved=TODAY, max_chars=30000,
                                  license_override=osrc.PUBLIC_DOMAIN)
    return out, skipped


def fetch_uspstf() -> tuple[list[dict], list[str]]:
    url = SOURCES["uspstf"]["website"]
    rows = osrc.uspstf_rows(_get(url).text)
    return osrc.uspstf_passages(rows, url=url, retrieved=TODAY), ([] if rows else ["A and B table"])


def fetch_cms_ncd() -> tuple[list[dict], list[str]]:
    listing = _get("https://api.coverage.cms.gov/v1/reports/national-coverage-ncd/").json().get("data") or []
    out, missing = [], []
    for item in listing:
        response = _get("https://api.coverage.cms.gov/v1/data/ncd/", params={"ncdid": item["document_id"], "ncdver": item["document_version"]})
        data = (response.json().get("data") or [{}])[0] if response.status_code == 200 else {}
        passages = osrc.ncd_passages({**item, **data}, retrieved=TODAY)
        if not passages:
            missing.append(f"{item.get('document_display_id')} {item.get('title')}")
        out += passages
    return out, missing


def _rxclass_members(class_id: str, rela: str) -> list[str]:
    response = _get("https://rxnav.nlm.nih.gov/REST/rxclass/classMembers.json",
                    params={"classId": class_id, "relaSource": "MEDRT", "rela": rela, "ttys": "IN"}, pause=0.08)
    members = (response.json().get("drugMemberGroup") or {}).get("drugMember") or [] if response.status_code == 200 else []
    return [member["minConcept"]["name"] for member in members]


def fetch_medrt() -> tuple[list[dict], list[str]]:
    out, missing = [], []
    for name, _, mesh, _, _ in TOPICS:
        response = _get("https://rxnav.nlm.nih.gov/REST/rxclass/class/byName.json", params={"className": mesh, "classTypes": "DISEASE"}, pause=0.08)
        concepts = ((response.json().get("rxclassMinConceptList") or {}).get("rxclassMinConcept") or []) if response.status_code == 200 else []
        if not concepts:
            missing.append(mesh)
            continue
        class_id = concepts[0]["classId"]
        passages = osrc.medrt_passages(name, concepts[0]["className"], class_id, _rxclass_members(class_id, "may_treat"),
                                       _rxclass_members(class_id, "CI_with"), retrieved=TODAY)
        if not passages:
            missing.append(mesh)
        out += passages
    return out, missing


FETCHERS = {"statpearls": fetch_statpearls, "pmc_oa": fetch_pmc_oa, "cdc_mmwr": fetch_cdc_mmwr, "uspstf": fetch_uspstf,
            "cms_ncd": fetch_cms_ncd, "medrt": fetch_medrt, "medlineplus": fetch_medlineplus, "fda_labels": fetch_fda_labels}


# ------------------------------------------------------------------ outputs
def load_passages(name: str) -> list[dict]:
    path = OUT_DIR / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []


def documents(passages: list[dict]) -> list[dict]:
    docs: dict[tuple, dict] = {}
    for passage in passages:
        meta = passage["metadata"]
        key = (meta.get("source"), meta.get("title"), meta.get("url"))
        doc = docs.setdefault(key, {"source": meta.get("source"), "title": meta.get("title"), "url": meta.get("url"), "sections": set(),
                                    "passages": 0, "license": meta.get("license"), "retrieved": meta.get("retrieved"),
                                    "detail": " · ".join(str(meta[k]) for k in ("journal", "year", "kind", "topic") if meta.get(k))})
        doc["sections"].add(meta.get("section") or "")
        doc["passages"] += 1
    return [{**doc, "sections": "; ".join(sorted(section for section in doc["sections"] if section))} for doc in docs.values()]


def write_manifest(results: dict[str, dict]) -> dict:
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    sources = manifest.get("sources") if isinstance(manifest.get("sources"), dict) else {}
    sources["harrison"] = {**(sources.get("harrison") or {}), "label": "Harrison's Principles of Internal Medicine (cardiovascular section)",
                           "publisher": "McGraw Hill", "file": "knowledge_base_harrison.docx",
                           "license": "Copyrighted textbook (McGraw Hill): internal demo only"}
    for name, info in SOURCES.items():
        passages = load_passages(name)
        entry = {**info, **sources.get(name, {}), **info}
        entry.update(passages=len(passages), documents=len(documents(passages)))
        if name in results:
            entry.update(retrieved=TODAY, not_found=results[name]["missing"][:60])
        if passages:
            sources[name] = entry
    manifest = {"version": datetime.now().strftime("%Y.%m.%d.%H%M"), "built": TODAY, "sources": sources}
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def write_documents() -> None:
    """Readable Word copies of each source (knowledge_base/open_sources/documents/*.docx) for people to open."""
    from app.scripts.export_kb_documents import main as export_documents
    export_documents()


def write_catalog(manifest: dict) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sources"
    headers = ["Source", "Publisher", "Documents", "Passages", "License", "Website", "API used"]
    sheet.append(headers)
    for name, info in manifest["sources"].items():
        sheet.append([info.get("label", name), info.get("publisher", ""), info.get("documents", ""), info.get("passages", ""),
                      info.get("license", ""), info.get("website", info.get("file", "")), info.get("api", "")])
    docs_sheet = workbook.create_sheet("Documents")
    docs_sheet.append(["Source", "Title", "Link", "Sections", "Passages", "Details", "License", "Retrieved"])
    for name in SOURCES:
        for doc in sorted(documents(load_passages(name)), key=lambda item: str(item["title"])):
            docs_sheet.append([doc["source"], doc["title"], doc["url"], doc["sections"], doc["passages"], doc["detail"], doc["license"],
                               doc["retrieved"]])
    for ws in (sheet, docs_sheet):
        for cell in ws[1]:
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0F6E56")
        for column in ws.columns:
            ws.column_dimensions[column[0].column_letter].width = min(70, max(12, max(len(str(c.value or "")) for c in column[:200]) + 2))
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    workbook.save(CATALOG)
    return CATALOG


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="comma-separated sources: " + ", ".join(FETCHERS))
    parser.add_argument("--statpearls-archive", default="", help="path to statpearls_NBK430685.tar.gz (downloaded if missing)")
    args = parser.parse_args(argv)
    chosen = [name.strip() for name in args.only.split(",") if name.strip()] or list(FETCHERS)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    results = {}
    for name in chosen:
        started = time.monotonic()
        print(f"{name}: fetching ...", flush=True)
        try:
            passages, missing = FETCHERS[name](Path(args.statpearls_archive)) if name == "statpearls" and args.statpearls_archive \
                else FETCHERS[name]()
        except (requests.RequestException, ValueError, OSError, tarfile.TarError) as error:
            print(f"{name}: FAILED ({type(error).__name__}: {error}); the previous snapshot is kept")
            continue
        if passages:
            (OUT_DIR / f"{name}.jsonl").write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in passages) + "\n", encoding="utf-8")
        results[name] = {"passages": len(passages), "missing": missing}
        print(f"{name}: {len(documents(passages))} documents, {len(passages)} passages in {time.monotonic() - started:.0f}s"
              + (f"; not found: {', '.join(missing[:12])}{' ...' if len(missing) > 12 else ''}" if missing else ""), flush=True)
    manifest = write_manifest(results)
    print(f"Manifest {manifest['version']} written; catalog: {write_catalog(manifest)}")
    write_documents()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
