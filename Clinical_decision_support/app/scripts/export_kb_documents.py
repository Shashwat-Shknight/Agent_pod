"""Turn each open source in knowledge_base/open_sources/*.jsonl into a readable Word document.

The CDS reads the .jsonl files (one passage per line). People read these .docx files instead: one per source,
one heading per document with its link and license, then its sections in order. The index builder does not read
them, so they never double-count.

    .venv\\Scripts\\python -m app.scripts.export_kb_documents
"""
from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path

from docx import Document
from docx.shared import Pt, RGBColor

from app.scripts.build_kb import OPEN_SOURCES_DIR

OUT_DIR = OPEN_SOURCES_DIR / "documents"
FILE_NAMES = {
    "statpearls": "StatPearls", "pmc_oa": "PubMed_Central_Open_Access_Guidelines", "cdc_mmwr": "CDC_MMWR_Guidelines",
    "uspstf": "USPSTF_Recommendations", "cms_ncd": "CMS_National_Coverage_Determinations", "medrt": "MED-RT_Drug_Disease_Relations",
    "medlineplus": "MedlinePlus_Health_Topics", "fda_labels": "FDA_Drug_Labels",
}


def _join(previous: str, text: str) -> str:
    """Passages overlap by up to ~150 characters; drop the repeated start of the next one."""
    for size in range(min(len(previous), len(text), 400), 20, -1):
        if previous.endswith(text[:size]):
            return text[size:].lstrip()
    return text


def _grouped(path: Path) -> OrderedDict:
    documents: OrderedDict = OrderedDict()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        meta = row.get("metadata", {})
        doc = documents.setdefault(meta.get("title") or "Untitled", {"meta": meta, "sections": OrderedDict()})
        parts = doc["sections"].setdefault(meta.get("section") or "", [])
        text = row.get("text", "").strip()
        parts.append(_join(parts[-1], text) if parts else text)
    return documents


def export(path: Path, out_dir: Path = OUT_DIR) -> tuple[Path, int]:
    documents = _grouped(path)
    first = next(iter(documents.values()))["meta"] if documents else {}
    word = Document()
    word.styles["Normal"].font.name = "Calibri"
    word.styles["Normal"].font.size = Pt(10.5)
    word.add_heading(f"{first.get('source', path.stem)} — NuuCare CDS knowledge base", level=0)
    word.add_paragraph(f"{len(documents)} documents. License: {first.get('license', '')}. "
                       f"Downloaded {first.get('retrieved', '')}. Each document links to its original page.")
    for title, doc in documents.items():
        meta = doc["meta"]
        word.add_heading(title, level=1)
        info = word.add_paragraph()
        run = info.add_run(f"Source: {meta.get('url', '')}\nLicense: {meta.get('license', '')}")
        run.font.size, run.font.color.rgb = Pt(9), RGBColor(0x55, 0x55, 0x55)
        for section, parts in doc["sections"].items():
            if section:
                word.add_heading(section, level=2)
            word.add_paragraph(" ".join(part for part in parts if part))
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{FILE_NAMES.get(path.stem, path.stem)}.docx"
    word.save(target)
    return target, len(documents)


def main() -> None:
    for path in sorted(OPEN_SOURCES_DIR.glob("*.jsonl")):
        target, count = export(path)
        print(f"{target.relative_to(OPEN_SOURCES_DIR.parent.parent)}  ({count} documents, {target.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
