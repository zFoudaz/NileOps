import argparse
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.knowledge import KnowledgeChunk, KnowledgeIndexState
from app.services.llm.factory import get_embeddings
from app.services.rag.chunker import (
    compute_kb_hash,
    load_and_chunk_knowledge_base,
    resolve_kb_dir,
)

logger = logging.getLogger(__name__)
EMBEDDING_BATCH_SIZE = 16


def sync_knowledge_base(
    db: Session,
    embeddings: Optional[Any] = None,
    kb_dir: Optional[Union[str, Path]] = None,
    force: bool = False,
    embedding_model: Optional[str] = None,
) -> dict[str, Any]:
    """Ensure pgvector chunks match the current knowledge base files and embedding model."""
    resolved_dir = resolve_kb_dir(kb_dir)
    model_name = (embedding_model or settings.EMBEDDING_MODEL).strip()
    kb_hash = compute_kb_hash(resolved_dir)

    state = db.query(KnowledgeIndexState).filter(KnowledgeIndexState.id == 1).first()
    existing_count = db.query(KnowledgeChunk).count()

    if (
        not force
        and state is not None
        and state.embedding_model == model_name
        and state.kb_hash == kb_hash
        and existing_count == state.chunk_count
        and existing_count > 0
    ):
        return {
            "status": "up_to_date",
            "chunk_count": existing_count,
            "embedding_model": model_name,
            "kb_hash": kb_hash,
        }

    chunks = load_and_chunk_knowledge_base(resolved_dir)
    if not chunks:
        db.query(KnowledgeChunk).delete()
        if state is None:
            state = KnowledgeIndexState(
                id=1,
                embedding_model=model_name,
                kb_hash=kb_hash,
                chunk_count=0,
            )
            db.add(state)
        else:
            state.embedding_model = model_name
            state.kb_hash = kb_hash
            state.chunk_count = 0
            state.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {
            "status": "empty",
            "chunk_count": 0,
            "embedding_model": model_name,
            "kb_hash": kb_hash,
        }

    embedder = embeddings or get_embeddings(model=model_name)
    vectors: list[list[float]] = []
    texts = [chunk.content for chunk in chunks]
    for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[start : start + EMBEDDING_BATCH_SIZE]
        vectors.extend(embedder.embed_documents(batch))

    if len(vectors) != len(chunks):
        raise ValueError(f"Embedding count mismatch: expected {len(chunks)}, got {len(vectors)}")

    db.query(KnowledgeChunk).delete()
    db.flush()

    for chunk, vec in zip(chunks, vectors):
        db.add(
            KnowledgeChunk(
                source_file=chunk.source_file,
                chunk_index=chunk.chunk_index,
                title=chunk.title,
                section_heading=chunk.section_heading,
                category=chunk.category,
                service_type=chunk.service_type,
                content=chunk.content,
                metadata_json=chunk.metadata_json,
                embedding_model=model_name,
                content_hash=chunk.content_hash,
                embedding=[float(x) for x in vec],
            )
        )

    now = datetime.now(timezone.utc)
    if state is None:
        state = KnowledgeIndexState(
            id=1,
            embedding_model=model_name,
            kb_hash=kb_hash,
            chunk_count=len(chunks),
            updated_at=now,
        )
        db.add(state)
    else:
        state.embedding_model = model_name
        state.kb_hash = kb_hash
        state.chunk_count = len(chunks)
        state.updated_at = now

    db.commit()
    logger.info(
        "Reindexed %d knowledge chunks using embedding model '%s'",
        len(chunks),
        model_name,
    )
    return {
        "status": "reindexed",
        "chunk_count": len(chunks),
        "embedding_model": model_name,
        "kb_hash": kb_hash,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync NileOps knowledge base embeddings to PostgreSQL pgvector.")
    parser.add_argument("--force", action="store_true", help="Force re-embedding even if files and model match.")
    parser.add_argument("--kb-dir", type=str, default=None, help="Override knowledge base directory.")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        result = sync_knowledge_base(db=db, kb_dir=args.kb_dir, force=args.force)
        print(result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
