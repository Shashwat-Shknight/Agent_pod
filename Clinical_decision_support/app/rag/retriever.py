import re
import pickle
import json

from scipy.sparse import load_npz
from sklearn.metrics.pairwise import cosine_similarity

from app.core.config import MAX_CONTEXT_CHARS
from app.core.config import KB_BACKEND_FILE
from app.core.config import KB_CHUNKS_FILE
from app.core.config import RETRIEVAL_CANDIDATES
from app.core.config import RETRIEVAL_RESULTS
from app.core.config import VECTOR_DB_MATRIX
from app.core.config import VECTOR_DB_VECTORIZER
import threading
from functools import lru_cache

from app.rag.embeddings import get_embedding_model

_BUILD_LOCK = threading.Lock()


def _ensure_index():
    """Build the knowledge-base index on first use (fresh clone): TF-IDF unless configured otherwise.

    The sources (knowledge_base/*.docx and open_sources/*.jsonl) are in git; the index (chroma_db/) is a local
    artifact rebuilt automatically when knowledge_base/kb_manifest.json gets a new version.
    """
    from app.scripts.build_kb import build_knowledge_base, indexed_version, manifest_version

    with _BUILD_LOCK:
        if KB_BACKEND_FILE.exists() and indexed_version() == manifest_version():
            return
        build_knowledge_base()  # first use, or the knowledge sources changed (new manifest version)


def _token_set(text):
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _deduplicate(chunks):
    selected = []
    selected_tokens = []
    for chunk in chunks:
        tokens = _token_set(chunk["text"])
        if any(len(tokens & previous) / max(len(tokens), 1) > 0.85 for previous in selected_tokens):
            continue
        selected.append(chunk)
        selected_tokens.append(tokens)
    return selected


def _matches(metadata, sources, title, sections=()):
    return ((not sources or metadata.get("source") in sources)
            and (not title or str(metadata.get("title", "")).lower() == title.lower())
            and (not sections or metadata.get("section") in sections))


def retrieve_chunks(query, candidates=RETRIEVAL_CANDIDATES, results=RETRIEVAL_RESULTS, sources=None, title=None, sections=None):
    """Top passages for a query; `sources` limits to those metadata sources, `title` to one document (e.g. a drug label),
    `sections` to named sections (e.g. StatPearls "Treatment / Management")."""
    _ensure_index()
    sources = tuple(sources or ())
    sections = tuple(sections or ())
    backend = KB_BACKEND_FILE.read_text(encoding="utf-8").strip() if KB_BACKEND_FILE.exists() else "tfidf"
    if backend == "tfidf":
        return _retrieve_tfidf(query, results, sources, title, sections)
    from app.rag.vector_store import get_collection

    collection = get_collection()
    if collection.count() == 0:
        raise FileNotFoundError("Knowledge base is empty. Please run: python -m app.scripts.build_kb")

    query_embedding = get_embedding_model().encode(
        [query], normalize_embeddings=True, convert_to_numpy=True
    )[0].tolist()
    filters = (([{"source": {"$in": list(sources)}}] if sources else []) + ([{"title": {"$eq": title}}] if title else [])
               + ([{"section": {"$in": list(sections)}}] if sections else []))
    where = filters[0] if len(filters) == 1 else ({"$and": filters} if filters else None)
    response = collection.query(
        query_embeddings=[query_embedding],
        n_results=max(candidates, results),
        include=["documents", "metadatas", "distances"],
        **({"where": where} if where else {}),
    )
    documents = response.get("documents", [[]])[0]
    metadatas = response.get("metadatas", [[]])[0]
    distances = response.get("distances", [[]])[0]
    chunks = [
        {"text": text, "metadata": metadata or {}, "distance": distance}
        for text, metadata, distance in zip(documents, metadatas, distances)
    ]
    return _deduplicate(chunks)[:results]


@lru_cache(maxsize=2)
def _tfidf_index(_stamp):
    with VECTOR_DB_VECTORIZER.open("rb") as file:
        vectorizer = pickle.load(file)
    return vectorizer, load_npz(VECTOR_DB_MATRIX), json.loads(KB_CHUNKS_FILE.read_text(encoding="utf-8"))


def _retrieve_tfidf(query, results, sources=(), title=None, sections=()):
    if not VECTOR_DB_VECTORIZER.exists() or not VECTOR_DB_MATRIX.exists() or not KB_CHUNKS_FILE.exists():
        raise FileNotFoundError("TF-IDF knowledge-base artifacts are missing. Please rebuild the knowledge base.")
    stamp = tuple(path.stat().st_mtime_ns for path in (VECTOR_DB_VECTORIZER, VECTOR_DB_MATRIX, KB_CHUNKS_FILE))
    vectorizer, matrix, chunks = _tfidf_index(stamp)  # loaded once per index build, not per query
    scores = cosine_similarity(vectorizer.transform([query]), matrix).ravel()
    picked = []
    for index in scores.argsort()[::-1]:
        if scores[index] <= 0 or len(picked) >= max(results * 3, results + 5):
            break
        if _matches(chunks[index]["metadata"], sources, title, sections):
            picked.append({"text": chunks[index]["text"], "metadata": chunks[index]["metadata"], "distance": 1 - scores[index]})
    return _deduplicate(picked)[:results]


def retrieve_documents(query, top_k=5):
    chunks = retrieve_chunks(query, results=top_k)
    if not chunks:
        return "No highly relevant context found in the current knowledge base."
    context = []
    total_chars = 0
    for chunk in chunks:
        metadata = chunk["metadata"]
        if metadata.get("title") and "harrison" not in str(metadata.get("source", "")).lower():
            location = " · ".join(str(metadata[key]) for key in ("title", "section") if metadata.get(key))
            if metadata.get("url"):
                location += f" · {metadata['url']}"
        elif "page" in metadata:
            location = f"page {metadata['page']}"
        else:
            location = f"block {metadata.get('block', '?')}"
        heading = metadata.get("heading")
        if heading:
            location += f", section {heading}"
        citation = f"Source: {metadata.get('source', 'knowledge base')}, {location}"
        entry = f"{citation}\n{chunk['text']}"
        if total_chars + len(entry) > MAX_CONTEXT_CHARS:
            break
        context.append(entry)
        total_chars += len(entry)
    return "\n\n".join(context)
