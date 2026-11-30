"""Fetch open, public-domain clinical knowledge into the knowledge base (run when online; output is committed).

    .venv\\Scripts\\python -m app.scripts.fetch_open_knowledge

Sources (U.S. Government works, public domain, commercial use allowed):
  * MedlinePlus health topics (National Library of Medicine web service) - condition overviews
  * FDA structured product labels via openFDA - indications, dosing, contraindications, warnings,
    interactions, adverse reactions

Writes knowledge_base/open_sources/*.jsonl and knowledge_base/kb_manifest.json. The next CDS request
re-indexes automatically because the manifest version changes; laptops without internet use the
committed snapshot.
"""

from __future__ import annotations

import html
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import requests
from langchain_text_splitters import RecursiveCharacterTextSplitter

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "knowledge_base" / "open_sources"
MANIFEST = ROOT / "knowledge_base" / "kb_manifest.json"
PUBLIC_DOMAIN = "Public domain (U.S. Government work)"
CONDITIONS = (
    "Diabetes Type 2", "High Blood Pressure", "Cholesterol", "Asthma", "COPD", "Heart Failure", "Atrial Fibrillation",
    "Chronic Kidney Disease", "Depression", "Anxiety", "Obesity", "Osteoarthritis", "Migraine", "Pneumonia", "Flu",
    "Urinary Tract Infections", "Hypothyroidism", "Anemia", "Chest Pain", "Back Pain", "Sleep Apnea", "Osteoporosis",
    "Gout", "GERD", "Stroke", "Coronary Artery Disease", "Peripheral Nerve Disorders", "Quitting Smoking",
    "Vitamin D", "Enlarged Prostate (BPH)", "Diabetic Foot", "Diabetic Eye Problems", "Prediabetes", "Kidney Failure",
)
DRUGS = (
    "metformin", "insulin glargine", "empagliflozin", "semaglutide", "glipizide", "lisinopril", "losartan", "amlodipine",
    "hydrochlorothiazide", "metoprolol", "carvedilol", "atorvastatin", "rosuvastatin", "albuterol", "fluticasone",
    "tiotropium", "apixaban", "warfarin", "sertraline", "escitalopram", "levothyroxine", "omeprazole", "ibuprofen",
    "naproxen", "acetaminophen", "sumatriptan", "propranolol", "amitriptyline", "furosemide", "spironolactone",
    "prednisone", "amoxicillin", "azithromycin", "gabapentin", "allopurinol", "alendronate", "tamsulosin", "clopidogrel",
)
LABEL_SECTIONS = (
    ("indications_and_usage", "Indications and usage"),
    ("dosage_and_administration", "Dosage and administration"),
    ("contraindications", "Contraindications"),
    ("warnings_and_cautions", "Warnings and precautions"),
    ("warnings", "Warnings"),
    ("drug_interactions", "Drug interactions"),
    ("adverse_reactions", "Adverse reactions"),
)
SPLITTER = RecursiveCharacterTextSplitter(chunk_size=1200, chunk_overlap=150)
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "NuuCare-knowledge-builder/1.0"


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(str(text or "")))
    return re.sub(r"\s+", " ", text).strip()


def _chunks(text: str, metadata: dict) -> list[dict]:
    return [{"text": piece, "metadata": {**metadata, "chunk": index}} for index, piece in enumerate(SPLITTER.split_text(text))]


def medlineplus(term: str) -> list[dict]:
    response = SESSION.get("https://wsearch.nlm.nih.gov/ws/query", params={"db": "healthTopics", "term": term, "retmax": 1}, timeout=30)
    response.raise_for_status()
    root = ET.fromstring(response.content[:2_000_000])
    document = root.find(".//document")
    if document is None:
        return []
    fields = {content.get("name"): _clean("".join(content.itertext())) for content in document.findall("content")}
    summary = fields.get("FullSummary") or fields.get("snippet") or ""
    title = fields.get("title") or term
    if len(summary) < 200:
        return []
    return _chunks(f"{title}. {summary}", {
        "source": "MedlinePlus", "title": title, "section": "Health topic summary", "url": document.get("url", ""),
        "retrieved": date.today().isoformat(), "license": PUBLIC_DOMAIN,
    })


def fda_label(drug: str) -> list[dict]:
    response = SESSION.get("https://api.fda.gov/drug/label.json",
                           params={"search": f'openfda.generic_name:"{drug}"', "limit": 1}, timeout=30)
    if response.status_code == 404:
        return []
    response.raise_for_status()
    results = response.json().get("results") or []
    if not results:
        return []
    label = results[0]
    set_id = label.get("set_id", "")
    url = f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={set_id}" if set_id else "https://open.fda.gov/apis/drug/label/"
    title = drug.title()
    out = []
    for key, section in LABEL_SECTIONS:
        if key == "warnings" and label.get("warnings_and_cautions"):
            continue
        text = _clean(" ".join(label.get(key) or []))
        if len(text) < 80:
            continue
        out += _chunks(f"{title} - {section}. {text[:6000]}", {
            "source": "FDA drug label", "title": title, "section": section, "url": url,
            "retrieved": date.today().isoformat(), "license": PUBLIC_DOMAIN, "effective_time": label.get("effective_time", ""),
        })
    return out


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, items, fetch in (("medlineplus", CONDITIONS, medlineplus), ("fda_labels", DRUGS, fda_label)):
        records, missing = [], []
        for item in items:
            try:
                got = fetch(item)
            except (requests.RequestException, ET.ParseError, ValueError) as error:
                print(f"  {name}: {item} failed: {error}")
                got = []
            if not got:
                missing.append(item)
            records += got
            time.sleep(0.25)
        (OUT_DIR / f"{name}.jsonl").write_text("\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
                                                encoding="utf-8")
        counts[name] = {"topics": len(items) - len(missing), "passages": len(records), "missing": missing}
        print(f"{name}: {counts[name]['topics']} topics, {len(records)} passages" + (f" (not found: {', '.join(missing)})" if missing else ""))
    manifest = {
        "version": date.today().strftime("%Y.%m.%d"),
        "built": date.today().isoformat(),
        "sources": {
            "harrison": {"file": "knowledge_base_harrison.docx", "license": "Licensed reference (internal demo)"},
            "medlineplus": {**counts["medlineplus"], "license": PUBLIC_DOMAIN, "url": "https://medlineplus.gov/"},
            "fda_labels": {**counts["fda_labels"], "license": PUBLIC_DOMAIN, "url": "https://open.fda.gov/apis/drug/label/"},
        },
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Manifest {manifest['version']} written to {MANIFEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
