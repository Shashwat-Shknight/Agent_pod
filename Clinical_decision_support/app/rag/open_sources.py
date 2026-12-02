"""Turn open clinical sources into knowledge-base passages. Pure functions: no network, testable offline.

Every passage is {"text", "metadata"}. Metadata always carries source, title, section, url, license and the
retrieval date, so a CDS recommendation can cite where its evidence came from and under which license.

Sources (fetched by app.scripts.fetch_open_knowledge):
  StatPearls           NCBI Bookshelf open-access archive (BITS XML)       CC BY-NC-ND 4.0 (non-commercial)
  PMC Open Access      Europe PMC full text (JATS XML), CC BY / CC0 only   commercial use with attribution
  CDC MMWR             CDC Recommendations and Reports via Europe PMC      public domain (U.S. Government)
  USPSTF               A and B recommendation statements                   public domain (U.S. Government)
  CMS NCD              Medicare National Coverage Determinations (API)     public domain (U.S. Government)
  MED-RT               drug-disease relations via NLM RxClass              public domain (U.S. Government)
  MedlinePlus, FDA labels (existing)                                       public domain (U.S. Government)
"""

from __future__ import annotations

import copy
import html
import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Iterable

from langchain_text_splitters import RecursiveCharacterTextSplitter

PUBLIC_DOMAIN = "Public domain (U.S. Government work)"
SPLITTER = RecursiveCharacterTextSplitter(chunk_size=1200, chunk_overlap=150)

# StatPearls sections worth retrieving for decision support (the rest is background or quiz material).
STATPEARLS_SECTIONS = ("Introduction", "Evaluation", "Treatment / Management", "Differential Diagnosis", "Complications",
                       "Deterrence and Patient Education", "Pearls and Other Issues", "Enhancing Healthcare Team Outcomes")
# Article sections kept from guidelines and reviews: what to do, not how the study was run.
ACTIONABLE = re.compile(r"(?i)recommend|treat|therap|manag|pharmacolog|diagnos|evaluat|screen|prevent|monitor|summary|"
                        r"conclusion|key (points|messages)|practice|dosing|drug|antibiotic|antimicrobial|vaccin|follow")
SKIPPED = re.compile(r"(?i)^(methods?|materials|search strategy|statistical|funding|acknowledg|conflicts?|disclosure|"
                     r"author|abbreviation|supplementary|references?|data availability)")


def clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(str(text or "")))
    return re.sub(r"\s+", " ", text).strip()


def chunks(text: str, metadata: dict) -> list[dict]:
    return [{"text": piece, "metadata": {**metadata, "chunk": index}} for index, piece in enumerate(SPLITTER.split_text(text))]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ET.Element | None) -> str:
    return clean(" ".join(element.itertext())) if element is not None else ""


def _find(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element.iter() if _local(child.tag) == name), None)


SKIP_TAGS = {"ref-list", "fig", "graphic", "media", "xref", "label", "fn-group", "supplementary-material", "object-id"}


def _strip(element: ET.Element, names: set[str]) -> None:
    """Remove the named descendants, keeping the text that followed each of them."""
    for parent in list(element.iter()):
        last = None
        for child in list(parent):
            if _local(child.tag) in names:
                if last is not None:
                    last.tail = (last.tail or "") + (child.tail or "")
                else:
                    parent.text = (parent.text or "") + (child.tail or "")
                parent.remove(child)
            else:
                last = child


def _section_text(sec: ET.Element) -> tuple[str, str]:
    sec = copy.deepcopy(sec)
    title_node = next((child for child in sec if _local(child.tag) == "title"), None)
    title = _text(title_node)
    if title_node is not None:
        index = list(sec).index(title_node)
        tail = title_node.tail or ""
        if index:
            previous = list(sec)[index - 1]
            previous.tail = (previous.tail or "") + tail
        else:
            sec.text = (sec.text or "") + tail
        sec.remove(title_node)
    for node in sec.iter():  # nested headings become inline labels
        if _local(node.tag) == "title":
            node.text, node[:] = _text(node) + ": ", []
    _strip(sec, SKIP_TAGS)
    text = clean(" ".join(sec.itertext()))
    text = re.sub(r"\[\s*[,;\-–]*\s*\]|\(\s*[,;]*\s*\)", "", text)  # empty citation brackets left by removed refs
    return title, re.sub(r"\s+", " ", text).strip()


def _sections(container: ET.Element) -> list[tuple[str, str]]:
    """Top-level <sec> elements as (title, text); nested sections fold into their parent with inline headings."""
    secs = [child for child in container if _local(child.tag) == "sec"]
    if not secs:
        text = _section_text(container)[1]
        return [("Body", text)] if text else []
    return [(title, text) for title, text in (_section_text(sec) for sec in secs) if text]


# ------------------------------------------------------------------ StatPearls (NCBI Bookshelf BITS XML)
def statpearls_article(xml: bytes) -> dict | None:
    """Title, sections, license and identifiers of one StatPearls chapter; None when it is not a chapter."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    meta = _find(root, "book-part-meta")
    if meta is None:
        return None
    title = _text(_find(meta, "title"))
    body = _find(root, "body")
    if not title or body is None:
        return None
    ids = {node.get("book-part-id-type") or node.get("pub-id-type") or "": _text(node)
           for node in meta.iter() if _local(node.tag) in {"book-part-id", "object-id"}}
    license_node = _find(root, "license")
    license_text = _text(license_node)
    license_url = (license_node.get("{http://www.w3.org/1999/xlink}href") if license_node is not None else "") or ""
    updated = next((node for node in meta.iter() if _local(node.tag) == "date" and node.get("date-type") in {"updated", "revised"}), None)
    return {
        "title": title, "id": ids.get("pmcid") or ids.get("nbk") or root.get("id", ""), "sections": _sections(body),
        "license": "CC BY-NC-ND 4.0" if "by-nc-nd" in (license_url + license_text).lower() else (license_text[:120] or "See StatPearls"),
        "updated": "-".join(_text(_find(updated, part)) for part in ("year", "month", "day") if _find(updated, part) is not None)
        if updated is not None else "",
    }


def statpearls_passages(article: dict, *, nbk: str = "", retrieved: str | None = None,
                        keep: Iterable[str] = STATPEARLS_SECTIONS, max_chars: int = 30000) -> list[dict]:
    retrieved = retrieved or date.today().isoformat()
    wanted = {name.lower() for name in keep}
    url = f"https://www.ncbi.nlm.nih.gov/books/{nbk}/" if nbk else "https://www.ncbi.nlm.nih.gov/books/NBK430685/"
    out, used = [], 0
    for section, text in article["sections"]:
        if section.lower() not in wanted or len(text) < 120:
            continue
        text = text[: max(0, max_chars - used)]
        if not text:
            break
        used += len(text)
        out += chunks(f"{article['title']} - {section}. {text}", {
            "source": "StatPearls", "title": article["title"], "section": section, "url": url, "retrieved": retrieved,
            "license": article.get("license") or "CC BY-NC-ND 4.0", "updated": article.get("updated", ""),
        })
    return out


# ------------------------------------------------------------------ PMC open access / CDC MMWR (JATS XML)
def jats_article(xml: bytes) -> dict | None:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    meta = _find(root, "article-meta")
    if meta is None:
        return None
    license_node = _find(meta, "license")
    license_url = (license_node.get("{http://www.w3.org/1999/xlink}href") if license_node is not None else "") or ""
    abstract = _find(meta, "abstract")
    body = _find(root, "body")
    journal_meta = _find(root, "journal-meta")
    journal = _text(_find(journal_meta if journal_meta is not None else root, "journal-title"))
    year = next((_text(_find(node, "year")) for node in meta.iter() if _local(node.tag) == "pub-date" and _find(node, "year") is not None), "")
    ids = {node.get("pub-id-type"): _text(node) for node in meta if _local(node.tag) == "article-id"}
    return {
        "title": _text(_find(meta, "article-title")), "abstract": _text(abstract), "sections": _sections(body) if body is not None else [],
        "license_url": license_url, "license": _text(license_node)[:200], "journal": journal, "year": year,
        "pmcid": ids.get("pmc") or ids.get("pmcid") or "", "doi": ids.get("doi", ""),
    }


def license_label(url: str, text: str = "", default: str = "") -> str:
    """Readable license from a license URL or a short code such as Europe PMC's "cc by" / "cc0"."""
    plain = re.sub(r"[\s_]+", "-", str(text or "").strip().lower())
    codes = {"cc-by": "CC BY", "cc0": "CC0 1.0", "cc-by-sa": "CC BY-SA", "cc-by-nc": "CC BY-NC", "cc-by-nc-sa": "CC BY-NC-SA",
             "cc-by-nc-nd": "CC BY-NC-ND", "cc-by-nd": "CC BY-ND"}
    if plain in codes:
        return codes[plain]
    probe = f"{url} {text}".lower()
    for needle, label in (("publicdomain/zero", "CC0 1.0"), ("by-nc-nd", "CC BY-NC-ND"), ("by-nc-sa", "CC BY-NC-SA"), ("by-nc", "CC BY-NC"),
                          ("by-sa", "CC BY-SA"), ("by-nd", "CC BY-ND"), ("licenses/by/", "CC BY"), ("public domain", PUBLIC_DOMAIN)):
        if needle in probe:
            return label
    return default or "See article"


def jats_passages(article: dict, *, source: str, kind: str, retrieved: str | None = None, max_chars: int = 15000,
                  license_override: str = "") -> list[dict]:
    """Abstract plus the actionable sections (recommendations, treatment, diagnosis...), capped per article."""
    retrieved = retrieved or date.today().isoformat()
    pmcid = article.get("pmcid") or ""
    pmcid = pmcid if pmcid.upper().startswith("PMC") else (f"PMC{pmcid}" if pmcid else "")
    url = f"https://europepmc.org/article/PMC/{pmcid}" if pmcid else (f"https://doi.org/{article['doi']}" if article.get("doi") else "")
    meta = {"source": source, "title": article["title"], "url": url, "retrieved": retrieved, "kind": kind,
            "license": license_override or license_label(article.get("license_url", ""), article.get("license", "")),
            "journal": article.get("journal", ""), "year": article.get("year", ""), "pmcid": pmcid}
    picked = [("Abstract", article["abstract"])] if article.get("abstract") else []
    actionable = [(title, text) for title, text in article["sections"] if title and ACTIONABLE.search(title) and not SKIPPED.search(title)]
    others = [(title, text) for title, text in article["sections"] if (title, text) not in actionable and not SKIPPED.search(title or "")]
    out, used = [], 0
    for section, text in picked + actionable + (others if not actionable else []):
        room = max_chars - used
        if room <= 200:
            break
        text = text[:room]
        used += len(text)
        out += chunks(f"{article['title']} - {section}. {text}", {**meta, "section": section or "Body"})
    return out


# ------------------------------------------------------------------ USPSTF A and B recommendations
def uspstf_rows(page: str) -> list[dict]:
    rows = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S):
        cells = [clean(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
        if len(cells) < 4 or not cells[1]:
            continue
        parts = cells[0].split(": ")  # "Topic: Screening: population"
        topic = ": ".join(parts[:2]) if len(parts) >= 3 else parts[0]
        population = parts[-1] if len(parts) >= 3 else (parts[1] if len(parts) == 2 else "")
        rows.append({"topic": topic, "population": population, "recommendation": cells[1], "grade": cells[2].strip(),
                     "date": cells[3].replace("*", "").strip()})
    return rows


def uspstf_passages(rows: list[dict], *, url: str, retrieved: str | None = None) -> list[dict]:
    retrieved = retrieved or date.today().isoformat()
    grade_text = {"A": "high certainty that the net benefit is substantial", "B": "high certainty that the net benefit is moderate, "
                  "or moderate certainty that the net benefit is moderate to substantial"}
    out = []
    for row in rows:
        text = (f"USPSTF recommendation, {row['topic']} ({row['population']}): {row['recommendation']} Grade {row['grade']} "
                f"({grade_text.get(row['grade'], 'see USPSTF grade definitions')}). Current recommendation released {row['date']}.")
        out += chunks(text, {"source": "USPSTF", "title": row["topic"], "section": f"Grade {row['grade']} · {row['population']}"[:120],
                             "url": url, "retrieved": retrieved, "license": PUBLIC_DOMAIN, "grade": row["grade"]})
    return out


# ------------------------------------------------------------------ CMS National Coverage Determinations
def ncd_passages(record: dict, *, retrieved: str | None = None, max_chars: int = 12000) -> list[dict]:
    retrieved = retrieved or date.today().isoformat()
    title = clean(record.get("title"))
    display = str(record.get("document_display_id") or "")
    parts = [(label, clean(record.get(key))) for key, label in (
        ("item_service_description", "Item/service description"), ("indications_limitations", "Indications and limitations of coverage"))]
    text = " ".join(f"{label}: {body}" for label, body in parts if body)[:max_chars]
    if len(text) < 150:
        return []
    url = (f"https://www.cms.gov/medicare-coverage-database/view/ncd.aspx?ncdid={record.get('document_id')}"
           f"&ncdver={record.get('document_version')}")
    return chunks(f"Medicare National Coverage Determination {display}: {title}. {text}", {
        "source": "CMS NCD", "title": f"NCD {display} {title}".strip(), "section": "Coverage", "url": url, "retrieved": retrieved,
        "license": PUBLIC_DOMAIN + "; CPT codes, if any, are copyright AMA", "effective": clean(record.get("effective_date")),
    })


# ------------------------------------------------------------------ MED-RT drug-disease relations (NLM RxClass)
def medrt_passages(topic: str, disease: str, class_id: str, may_treat: list[str], contraindicated: list[str], *,
                   retrieved: str | None = None) -> list[dict]:
    """Two kinds of passage: drugs that may treat the disease (a broad index, not a recommendation) and drugs
    contraindicated with it (safety evidence the CDS may cite)."""
    retrieved = retrieved or date.today().isoformat()
    meta = {"source": "MED-RT", "title": disease, "retrieved": retrieved, "license": PUBLIC_DOMAIN,
            "url": f"https://mor.nlm.nih.gov/RxClass/search?query={class_id}&searchBy=class&sourceIds=MEDRT"}
    origin = "MED-RT (Medication Reference Terminology, U.S. Department of Veterans Affairs)"
    out = []
    if contraindicated:
        out += chunks(f"{disease} ({topic}): medications contraindicated with {disease} in {origin}: "
                      f"{', '.join(sorted(set(contraindicated)))}.", {**meta, "section": "Contraindicated with"})
    if may_treat:
        out += chunks(f"{disease} ({topic}): medications that may treat {disease} in {origin}: {', '.join(sorted(set(may_treat)))}.",
                      {**meta, "section": "May treat"})
    return out
