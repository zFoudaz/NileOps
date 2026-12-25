import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import DocumentType, RequestStatus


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


class DocumentVerificationStatusItem(BaseModel):
    document_id: uuid.UUID
    document_type: DocumentType
    status: str
    verdict: Optional[str] = None
    detected_subtype: Optional[str] = None
    error_message: Optional[str] = None


class VerificationStatusResponse(BaseModel):
    request_id: uuid.UUID
    request_status: RequestStatus
    workflow_id: str
    run_id: Optional[str] = None
    workflow_status: str
    current_stage: Optional[str] = None
    current_document_id: Optional[uuid.UUID] = None
    current_document_type: Optional[DocumentType] = None
    current_iteration: Optional[int] = None
    current_step: Optional[str] = None
    total_documents: int
    completed_documents: int
    pending_documents: int
    started_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    documents: List[DocumentVerificationStatusItem] = Field(default_factory=list)
