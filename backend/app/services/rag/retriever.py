import math
import re
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models.knowledge import KnowledgeChunk
from app.services.llm.factory import get_embeddings
from app.services.rag.indexer import sync_knowledge_base

_ARABIC_DIACRITICS = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u0621-\u064A0-9]+")
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def normalize_arabic(text: str) -> str:
    """Normalize Arabic letters, digits, diacritics, and English casing for hybrid matching."""
    if not text:
        return ""
    cleaned = _ARABIC_DIACRITICS.sub("", text).translate(_ARABIC_DIGITS).lower()
    cleaned = re.sub(r"[أإآ]", "ا", cleaned)
    cleaned = cleaned.replace("ى", "ي").replace("ة", "ه")
    return cleaned


def _tokenize(text: str) -> set[str]:
    norm = normalize_arabic(text)
    return {tok for tok in _TOKEN_RE.findall(norm) if len(tok) >= 2}


def _keyword_overlap_score(query_tokens: set[str], chunk: KnowledgeChunk) -> float:
    if not query_tokens:
        return 0.0
    haystack = f"{chunk.title or ''} {chunk.section_heading or ''} {chunk.content or ''}"
    doc_tokens = _tokenize(haystack)
    if not doc_tokens:
        return 0.0
    hits = len(query_tokens & doc_tokens)
    return hits / len(query_tokens)


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def retrieve_knowledge(
    db: Session,
    query: str,
    category: Optional[str] = None,
    service_type: Optional[str] = None,
    top_k: Optional[int] = None,
    embeddings: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Retrieve the most relevant knowledge base chunks using pgvector cosine similarity + keyword rerank."""
    if not query or not query.strip():
        return []

    k = top_k or settings.RAG_TOP_K
    if db.query(KnowledgeChunk).count() == 0:
        sync_knowledge_base(db=db, embeddings=embeddings)

    embedder = embeddings or get_embeddings()
    query_vec = [float(x) for x in embedder.embed_query(query)]

    base_query = db.query(KnowledgeChunk)
    if category and category.strip():
        base_query = base_query.filter(KnowledgeChunk.category == category.strip().lower())
    if service_type and service_type.strip():
        base_query = base_query.filter(KnowledgeChunk.service_type == service_type.strip().lower())

    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    candidates: list[tuple[KnowledgeChunk, float]] = []

    if dialect_name == "postgresql":
        candidate_limit = max(k * 3, 15)
        distance_expr = KnowledgeChunk.embedding.cosine_distance(query_vec)
        rows = (
            base_query.add_columns(distance_expr.label("distance"))
            .order_by(distance_expr)
            .limit(candidate_limit)
            .all()
        )
        for chunk, distance in rows:
            dist = float(distance) if distance is not None else 1.0
            candidates.append((chunk, max(0.0, 1.0 - dist)))
    else:
        rows = base_query.all()
        for chunk in rows:
            vec = [float(x) for x in (chunk.embedding or [])]
            candidates.append((chunk, max(0.0, _cosine_similarity(query_vec, vec))))

    query_tokens = _tokenize(query)
    scored: list[dict[str, Any]] = []
    for chunk, vec_score in candidates:
        kw_score = _keyword_overlap_score(query_tokens, chunk)
        hybrid_score = 0.75 * vec_score + 0.25 * kw_score
        scored.append(
            {
                "source_file": chunk.source_file,
                "title": chunk.title,
                "section_heading": chunk.section_heading,
                "category": chunk.category,
                "service_type": chunk.service_type,
                "content": chunk.content,
                "score": round(hybrid_score, 4),
            }
        )

    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:k]
