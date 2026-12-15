import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import DocumentType


class VerificationCheckItem(BaseModel):
    layer: str
    name: str
    status: str
    reason: str
    evidence: Optional[Dict[str, Any]] = None


class DocumentVerificationResponse(BaseModel):
    id: uuid.UUID
    document_id: uuid.UUID
    request_id: uuid.UUID
    document_type: DocumentType
    status: str
    verdict: Optional[str] = None
    detected_subtype: Optional[str] = None
    summary_ar: Optional[str] = None
    extracted_fields: Optional[Dict[str, Any]] = None
    checks: List[Dict[str, Any]] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    out_of_band_checklist: List[str] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    model_name: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
