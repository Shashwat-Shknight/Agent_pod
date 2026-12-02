r"""Measure the CDS before and after the open sources: same cases, same model, two source sets.

    .venv\Scripts\python -m app.scripts.eval_cds                 # baseline (Harrison + MedlinePlus + FDA) vs all sources
    .venv\Scripts\python -m app.scripts.eval_cds --sets all       # one source set only

Reports, per case and in total: verified recommendations (cited and supported), withheld suggestions, problems
with no recommendation, passages retrieved and which sources were cited. Calls the configured LLM.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time

from app.agent.cds_agent import ClinicalDecisionSupportAgent
from app.agent.context import EncounterContext

CASES = (
    ("Community-acquired pneumonia", "Community-acquired pneumonia, right lower lobe, outpatient; otherwise healthy 45-year-old.",
     "Fever, productive cough and pleuritic chest pain for 4 days; crackles right base; SpO2 95%; no comorbidities.", ""),
    ("Type 2 diabetes, uncontrolled", "Type 2 diabetes mellitus with hyperglycemia; obesity.",
     "HbA1c 8.9% on metformin 1000 mg twice daily; BMI 34; eGFR 78.", "HbA1c: 7.6 % (2026-04-01), 8.9 % (2026-10-01) - rising"),
    ("Hypertension, new", "Essential hypertension, stage 2, newly diagnosed.",
     "Clinic blood pressure 162/98 on two visits; no target-organ damage; non-smoker.", ""),
    ("HFrEF with atrial fibrillation", "Heart failure with reduced ejection fraction (EF 30%); atrial fibrillation.",
     "Dyspnea, orthopnea, bilateral edema; irregular pulse 96; on furosemide.", ""),
    ("Uncomplicated cystitis", "Acute uncomplicated cystitis in a non-pregnant woman.",
     "Dysuria and frequency for 2 days; no fever or flank pain; urinalysis positive for leukocyte esterase and nitrite.", ""),
    ("COPD exacerbation", "Acute exacerbation of chronic obstructive pulmonary disease.",
     "Increased dyspnea and purulent sputum for 3 days; former smoker; on tiotropium.", ""),
    ("Major depression", "Major depressive disorder, single episode, moderate.",
     "Low mood, anhedonia and poor sleep for 2 months; PHQ-9 of 16; no suicidal ideation.", ""),
    ("Gout flare", "Acute gout flare of the first metatarsophalangeal joint.",
     "Red, hot, swollen right big toe since last night; serum urate 9.1 mg/dL; eGFR 70.", ""),
    ("Hypothyroidism", "Primary hypothyroidism, newly diagnosed.", "Fatigue and weight gain; TSH 9.8 mIU/L, free T4 low.", ""),
    ("Iron deficiency anemia", "Iron deficiency anemia.", "Hemoglobin 9.8 g/dL, ferritin 8 ng/mL; heavy menstrual bleeding.", ""),
    ("Migraine", "Migraine without aura, frequent episodic.", "Six migraine days a month despite ibuprofen; normal neurologic exam.", ""),
    ("CKD stage 3 with diabetes", "Chronic kidney disease stage 3a; type 2 diabetes; albuminuria.",
     "eGFR 52, urine albumin-to-creatinine ratio 180 mg/g; on lisinopril and metformin.", ""),
    ("Acute low back pain", "Acute nonspecific low back pain.", "Lumbar pain for 1 week after lifting; no red flags; normal neurologic exam.", ""),
    ("Asthma, poorly controlled", "Asthma, moderate persistent, not well controlled.",
     "Night symptoms twice a week and albuterol use daily; on low-dose inhaled fluticasone.", ""),
)
SETS = {"baseline": "harrison,medlineplus,fda_labels", "all": "all"}


def run_case(case: tuple[str, str, str, str]) -> dict:
    name, assessment, findings, history = case
    summary = f"Assessment:\n{assessment}\n\nObjective:\n{findings}\n\nPlan:\nTo be determined."
    context = ClinicalDecisionSupportAgent().analyze_context(
        EncounterContext(assessment=assessment, patient_summary=summary, patient_history=history))
    report = context.metadata.get("grounding") or {}
    text = str(context.recommendations or "")
    return {"case": name, "verified": int(report.get("verified") or 0), "withheld": int(report.get("withheld") or 0),
            "passages": int(report.get("passages") or 0), "abstained": bool(report.get("abstained")),
            "sources": report.get("sources") or [], "no_recommendation": "No recommendation" in text.split("Reasoning")[0],
            "recommendations": text.split("Reasoning")[0].strip()[:1500]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sets", default="baseline,all")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    results = {}
    for label in [item.strip() for item in args.sets.split(",") if item.strip()]:
        os.environ["CDS_SOURCES"] = SETS[label]
        rows = []
        for case in CASES:
            started = time.monotonic()
            try:
                row = run_case(case)
            except Exception as error:  # noqa: BLE001 - one failing case should not stop the evaluation
                row = {"case": case[0], "verified": 0, "withheld": 0, "passages": 0, "abstained": True, "sources": [],
                       "no_recommendation": True, "error": str(error)[:200]}
            row["seconds"] = round(time.monotonic() - started, 1)
            rows.append(row)
            print(f"[{label}] {row['case']:<32} verified {row['verified']}  withheld {row['withheld']}  passages {row['passages']:>2}  "
                  f"sources {', '.join(re.sub('knowledge_base_harrison.docx', 'Harrison', s) for s in row['sources'])}", flush=True)
        results[label] = rows
        total = sum(row["verified"] for row in rows)
        empty = sum(1 for row in rows if row["verified"] == 0)
        print(f"== {label}: {total} verified recommendations, {sum(r['withheld'] for r in rows)} withheld, "
              f"{empty}/{len(rows)} cases with none\n", flush=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as file:
            json.dump(results, file, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
