import uuid
from datetime import datetime
from typing import Any, List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.models.enums import DocumentType, RequestStatus


class DocumentResponse(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    document_type: DocumentType
    file_path: str
    image_url: Optional[str] = None
    ocr_required: bool
    extracted_data: Optional[Any] = None
    corrected_data: Optional[Any] = None
    ocr_completed: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def populate_image_url(self) -> "DocumentResponse":
        if not self.image_url and self.file_path:
            norm_path = self.file_path.replace("\\", "/")
            self.image_url = f"/{norm_path}" if not norm_path.startswith("/") else norm_path
        return self


class DocumentOcrStatusItem(BaseModel):
    document_id: uuid.UUID
    document_type: DocumentType
    ocr_required: bool
    ocr_completed: bool
    ocr_status: str
    error: Optional[str] = None


class OcrStatusResponse(BaseModel):
    request_id: uuid.UUID
    request_status: RequestStatus
    workflow_id: str
    run_id: Optional[str] = None
    workflow_status: str
    current_stage: Optional[str] = None
    current_document_id: Optional[uuid.UUID] = None
    current_document_type: Optional[DocumentType] = None
    current_step: Optional[str] = None
    total_ocr_documents: int
    completed_ocr_documents: int
    pending_ocr_documents: int
    started_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    documents: List[DocumentOcrStatusItem] = Field(default_factory=list)
