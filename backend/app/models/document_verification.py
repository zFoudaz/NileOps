import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, JSON, String, Text, UUID, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.database import Base


class DocumentVerification(Base):
    __tablename__ = "document_verifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    request_id = Column(
        UUID(as_uuid=True),
        ForeignKey("requests.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(String(30), nullable=False, default="pending")
    verdict = Column(String(20), nullable=True)
    detected_subtype = Column(String(80), nullable=True)
    summary_ar = Column(Text, nullable=True)
    extracted_fields = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    checks = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    warnings = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    out_of_band_checklist = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    tools_used = Column(JSONB().with_variant(JSON, "sqlite"), nullable=True)
    model_name = Column(String(150), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    document = relationship("Document", back_populates="verification")
    request = relationship("Request", back_populates="document_verifications")
