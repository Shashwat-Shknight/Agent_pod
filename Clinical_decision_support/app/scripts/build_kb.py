r"""Build the CDS knowledge-base index: Harrison's (licensed reference) + the open sources.

    .venv\Scripts\python -m app.scripts.build_kb

Open sources (StatPearls, PMC open-access guidelines and reviews, CDC MMWR recommendations, USPSTF, CMS
National Coverage Determinations, MED-RT, MedlinePlus, FDA drug labels) are fetched by
app.scripts.fetch_open_knowledge into knowledge_base/open_sources/*.jsonl and committed, so this build
works offline. The index records the manifest version; the retriever rebuilds when it changes.
"""

from pathlib import Path
import pickle
import json

from scipy.sparse import save_npz

from app.core.config import KNOWLEDGE_BASE_DIR
from app.core.config import EMBEDDING_BATCH_SIZE
from app.core.config import EMBEDDING_BACKEND
from app.core.config import KB_BACKEND_FILE
from app.core.config import KB_CHUNKS_FILE
from app.core.config import VECTOR_DB_MATRIX
from app.core.config import VECTOR_DB_VECTORIZER
from app.rag.chunker import chunk_word_blocks
from app.rag.embeddings import generate_sentence_embeddings, generate_tfidf_embeddings
from app.rag.word_loader import load_word_blocks

OPEN_SOURCES_DIR = KNOWLEDGE_BASE_DIR / "open_sources"
KB_MANIFEST = KNOWLEDGE_BASE_DIR / "kb_manifest.json"
KB_INDEX_VERSION_FILE = KB_BACKEND_FILE.with_name("kb_version.txt")


def manifest_version() -> str:
	"""Version of the knowledge sources on disk ('harrison-only' when no open sources are present)."""
	try:
		return str(json.loads(KB_MANIFEST.read_text(encoding="utf-8")).get("version") or "harrison-only")
	except (OSError, ValueError):
		return "harrison-only"


def indexed_version() -> str:
	try:
		return KB_INDEX_VERSION_FILE.read_text(encoding="utf-8").strip()
	except OSError:
		return ""


def load_open_source_chunks(directory: Path = OPEN_SOURCES_DIR) -> list[dict]:
	chunks = []
	for path in sorted(directory.glob("*.jsonl")) if directory.exists() else []:
		for line in path.read_text(encoding="utf-8").splitlines():
			line = line.strip()
			if not line:
				continue
			record = json.loads(line)
			if record.get("text"):
				metadata = {key: value for key, value in (record.get("metadata") or {}).items()
							if isinstance(value, (str, int, float, bool))}
				chunks.append({"text": record["text"], "metadata": metadata})
	return chunks


def _save_tfidf(texts, chunks):
	vectorizer, matrix = generate_tfidf_embeddings(texts)
	with VECTOR_DB_VECTORIZER.open("wb") as file:
		pickle.dump(vectorizer, file)
	save_npz(VECTOR_DB_MATRIX, matrix)
	KB_CHUNKS_FILE.write_text(json.dumps(chunks), encoding="utf-8")


def build_knowledge_base(docx_path: str = str(KNOWLEDGE_BASE_DIR / "knowledge_base_harrison.docx"), include_open_sources: bool = True):
	VECTOR_DB_VECTORIZER.parent.mkdir(parents=True, exist_ok=True)
	blocks = load_word_blocks(docx_path)
	chunks = chunk_word_blocks(blocks, source=Path(docx_path).name)
	open_chunks = load_open_source_chunks() if include_open_sources else []
	chunks = chunks + open_chunks
	if not chunks:
		raise ValueError("Knowledge base has no extractable text.")
	texts = [chunk["text"] for chunk in chunks]
	backend = EMBEDDING_BACKEND
	if backend == "tfidf":
		_save_tfidf(texts, chunks)
		print("Using sparse TF-IDF retrieval; no model download is required.")
	else:
		try:
			embeddings = generate_sentence_embeddings(texts, EMBEDDING_BATCH_SIZE)
			backend = "sentence_transformer"
		except Exception as error:
			if backend != "auto":
				raise RuntimeError(
					"Sentence Transformer could not be loaded. Set EMBEDDING_BACKEND=tfidf "
					"for offline indexing or configure Hugging Face access."
				) from error
			backend = "tfidf"
			_save_tfidf(texts, chunks)
			print("Sentence Transformer unavailable; using sparse TF-IDF retrieval.")
	if backend == "sentence_transformer":  # chromadb only needed for this optional backend
		from app.rag.vector_store import reset_collection, store_chunks

		reset_collection()
		store_chunks(chunks, embeddings)
	KB_BACKEND_FILE.write_text(backend, encoding="utf-8")
	KB_INDEX_VERSION_FILE.write_text(manifest_version(), encoding="utf-8")
	from collections import Counter

	per_source = Counter(str(chunk["metadata"].get("source")) for chunk in open_chunks)
	print(f"Indexed Harrison's blocks: {len(blocks)}; open-source passages: {len(open_chunks)} "
		  f"({', '.join(f'{name} {count}' for name, count in per_source.most_common())}); version {manifest_version()}")
	return len(chunks)


if __name__ == "__main__":
	print(f"Knowledge base created with {build_knowledge_base()} chunks.")
