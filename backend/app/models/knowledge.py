import uuid
from datetime import datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import Column, DateTime, Integer, JSON, String, Text, UUID, func
from sqlalchemy.dialects.postgresql import JSONB

from app.database import Base


class KnowledgeChunk(Base):
    """Embedded chunk from the NileOps banking knowledge base."""

    __tablename__ = "knowledge_chunks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_file = Column(String(255), nullable=False, index=True)
    chunk_index = Column(Integer, nullable=False)
    title = Column(String(255), nullable=False)
    section_heading = Column(String(255), nullable=True)
    category = Column(String(100), nullable=True, index=True)
    service_type = Column(String(100), nullable=True, index=True)
    content = Column(Text, nullable=False)
    metadata_json = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    embedding_model = Column(String(150), nullable=False, index=True)
    content_hash = Column(String(64), nullable=False)
    # Untyped Vector() lets us upgrade embedding models (e.g. 0.6b -> 4b -> 8b) without a migration.
    embedding = Column(Vector().with_variant(JSON, "sqlite"), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class KnowledgeIndexState(Base):
    """Singleton state tracking the currently indexed embedding model and KB hash."""

    __tablename__ = "knowledge_index_state"

    id = Column(Integer, primary_key=True, default=1)
    embedding_model = Column(String(150), nullable=False)
    kb_hash = Column(String(64), nullable=False)
    chunk_count = Column(Integer, nullable=False, default=0)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
