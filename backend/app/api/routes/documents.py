from datetime import datetime, timezone
import logging
from typing import List, Optional
import uuid
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from sqlalchemy.orm import Session
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.api.deps import get_current_user, get_db, require_role
from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, UserRole
from app.models.request import Request
from app.models.user import User
from app.schemas.document import DocumentOcrStatusItem, DocumentResponse, OcrStatusResponse
from app.schemas.request import ProcessResponse
from app.services.ocr.extractor import is_processing_stale, recover_if_processing_stale
from app.services.request_types import get_handler
from app.temporal.client import (
    get_ocr_workflow_status,
    ocr_workflow_id,
    start_ocr_workflow,
)
from app.utils.file_storage import (
    guess_document_content_type,
    read_document_bytes,
    save_upload,
)

router = APIRouter()
content_router = APIRouter()
logger = logging.getLogger(__name__)


def _doc_created_sort_key(doc: Document) -> datetime:
    ts = doc.created_at
    if ts is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


@router.post(
    "/{id}/documents",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload document for request",
)
@router.post(
    "/{id}/documents/",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload document for request",
    include_in_schema=False,
)
def upload_document(
    id: uuid.UUID,
    document_type: str = Form(..., description="Document type to upload"),
    file: UploadFile = File(..., description="Image file to upload"),
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> Document:
    # 1. Fetch request and check customer ownership
    req = db.query(Request).filter(Request.id == id).first()
    if not req or req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    # 2. Parse and validate document type
    try:
        doc_type_enum = DocumentType(document_type.strip().lower())
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid document type: '{document_type}'",
        )

    # 3. Validate document type is in required list for this request type & sub_type
    handler = get_handler(req.request_type)
    required_docs = handler.get_required_documents(req.sub_type)
    if doc_type_enum not in required_docs:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Document type '{doc_type_enum.value}' is not required for request sub_type '{req.sub_type}'",
        )

    # 4. Save and validate image file
    file_path = save_upload(file=file, request_id=req.id, document_type=doc_type_enum)

    # 5. Check if OCR is required
    ocr_required = handler.requires_ocr(doc_type_enum)

    # 6. Create Document record
    doc = Document(
        request_id=req.id,
        document_type=doc_type_enum,
        file_path=file_path,
        ocr_required=ocr_required,
        ocr_completed=False,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


@router.post(
    "/{id}/process",
    response_model=ProcessResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Process request documents with OCR",
)
@router.post(
    "/{id}/process/",
    response_model=ProcessResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Process request documents with OCR",
    include_in_schema=False,
)
def process_request(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> ProcessResponse:
    # 1. Fetch request and check customer ownership
    req = db.query(Request).filter(Request.id == id).first()
    if not req or req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    # 2. Verify request status is pending_upload (or stale processing that timed out)
    if req.status != RequestStatus.PENDING_UPLOAD and not is_processing_stale(req):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Request cannot be processed in '{req.status}' status",
        )

    stale_retry = req.status != RequestStatus.PENDING_UPLOAD and is_processing_stale(req)

    # 3. Verify all required documents for req.sub_type are uploaded
    handler = get_handler(req.request_type)
    required_docs = handler.get_required_documents(req.sub_type)
    uploaded_doc_types = {doc.document_type for doc in req.documents}
    missing_docs = [doc_type for doc_type in required_docs if doc_type not in uploaded_doc_types]
    if missing_docs:
        missing_names = [d.value if hasattr(d, "value") else str(d) for d in missing_docs]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required documents: {missing_names}",
        )

    # 4. Update request status to processing and refresh timestamp
    req.status = RequestStatus.PROCESSING
    req.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(req)

    # 5. Start Temporal OCR workflow (replaces FastAPI BackgroundTasks so OCR never runs twice)
    try:
        start_ocr_workflow(req.id, terminate_existing=stale_retry)
    except WorkflowAlreadyStartedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OCR processing workflow is already running for this request",
        ) from exc
    except Exception as exc:
        logger.exception("Failed to start Temporal OCR workflow for request %s: %s", req.id, exc)
        req.status = RequestStatus.PENDING_UPLOAD
        req.updated_at = datetime.now(timezone.utc)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OCR workflow service is temporarily unavailable. Please try again.",
        ) from exc

    # 6. Return 202 Accepted
    return ProcessResponse(
        message="Processing started",
        request_id=req.id,
        status=req.status,
    )


@router.get(
    "/{id}/ocr-status",
    response_model=OcrStatusResponse,
    summary="Get OCR processing status for a request and its documents",
)
@router.get(
    "/{id}/ocr-status/",
    response_model=OcrStatusResponse,
    summary="Get OCR processing status for a request and its documents",
    include_in_schema=False,
)
def get_request_ocr_status(
    id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OcrStatusResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    user_role = (
        current_user.role.value.lower()
        if hasattr(current_user.role, "value")
        else str(current_user.role).lower()
    )
    if user_role == UserRole.CUSTOMER.value and req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    recover_if_processing_stale(req, db)
    temporal_info = get_ocr_workflow_status(req.id)

    workflow_id = (temporal_info or {}).get("workflow_id") or ocr_workflow_id(req.id)
    workflow_status = (temporal_info or {}).get("workflow_status") or "not_started"
    current_stage = (temporal_info or {}).get("stage")
    current_doc_id_raw = (temporal_info or {}).get("current_document_id")
    current_step = (temporal_info or {}).get("current_step")
    failed_docs = (temporal_info or {}).get("failed_documents") or {}

    current_document_id: Optional[uuid.UUID] = None
    if current_doc_id_raw:
        try:
            current_document_id = uuid.UUID(str(current_doc_id_raw))
        except (ValueError, TypeError):
            current_document_id = None

    current_doc_type_raw = (temporal_info or {}).get("current_document_type")
    current_document_type: Optional[DocumentType] = None
    if current_doc_type_raw:
        try:
            current_document_type = DocumentType(str(current_doc_type_raw).strip().lower())
        except ValueError:
            current_document_type = None

    doc_items: List[DocumentOcrStatusItem] = []
    ocr_docs = [d for d in req.documents if d.ocr_required]
    completed_count = sum(1 for d in ocr_docs if d.ocr_completed)

    for doc in sorted(req.documents, key=_doc_created_sort_key):
        doc_id_str = str(doc.id)
        doc_error = failed_docs.get(doc_id_str)
        if not doc.ocr_required:
            doc_ocr_status = "not_required"
        elif doc.ocr_completed:
            doc_ocr_status = "completed"
        elif doc_error:
            doc_ocr_status = "failed"
        elif workflow_status == "running" and current_doc_id_raw == doc_id_str:
            doc_ocr_status = current_step or "processing"
        elif req.status == RequestStatus.PROCESSING or workflow_status == "running":
            doc_ocr_status = "queued"
        elif workflow_status in ("failed", "timed_out", "terminated", "canceled"):
            doc_ocr_status = "failed"
        else:
            doc_ocr_status = "pending"

        doc_items.append(
            DocumentOcrStatusItem(
                document_id=doc.id,
                document_type=doc.document_type,
                ocr_required=doc.ocr_required,
                ocr_completed=doc.ocr_completed,
                ocr_status=doc_ocr_status,
                error=doc_error,
            )
        )

    return OcrStatusResponse(
        request_id=req.id,
        request_status=req.status,
        workflow_id=workflow_id,
        run_id=(temporal_info or {}).get("run_id"),
        workflow_status=workflow_status,
        current_stage=current_stage,
        current_document_id=current_document_id,
        current_document_type=current_document_type,
        current_step=current_step,
        total_ocr_documents=len(ocr_docs),
        completed_ocr_documents=completed_count,
        pending_ocr_documents=len(ocr_docs) - completed_count,
        started_at=(temporal_info or {}).get("started_at"),
        closed_at=(temporal_info or {}).get("closed_at"),
        documents=doc_items,
    )


@content_router.get(
    "/{document_id}/content",
    summary="Fetch document image content",
)
@content_router.get(
    "/{document_id}/content/",
    include_in_schema=False,
)
def get_document_content(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    user_role = (
        current_user.role.value.lower()
        if hasattr(current_user.role, "value")
        else str(current_user.role).lower()
    )
    if user_role == UserRole.CUSTOMER.value:
        req = doc.request
        if not req or req.customer_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document not found",
            )
    elif user_role != UserRole.EMPLOYEE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied",
        )

    try:
        content = read_document_bytes(doc.file_path)
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document file not found",
        )

    media_type = guess_document_content_type(doc.file_path)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )

