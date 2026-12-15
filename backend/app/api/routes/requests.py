import shutil
import uuid
from pathlib import Path
from typing import List
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_role
from app.config import settings
from app.models.document import Document
from app.models.enums import RequestStatus, UserRole
from app.models.request import Request
from app.models.user import User
from app.schemas.document import DocumentResponse
from app.schemas.request import (
    CorrectionRequest,
    DocumentExtractedData,
    ExtractedDataResponse,
    ExtractedFieldInfo,
    RequestCreate,
    RequestResponse,
)
from app.schemas.validation_result import ValidationResultResponse
from app.services.ocr.extractor import is_processing_stale, recover_if_processing_stale
from app.services.request_types import get_handler
from app.services.validation.business_rules import (
    compute_auto_decision,
    compute_customer_visible_auto_decision,
)
from app.services.validation.cross_validator import validate_request
from app.services.verification.service import (
    enqueue_request_verifications,
    verify_request_documents,
)

router = APIRouter()


@router.post(
    "",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create account opening request",
    include_in_schema=False,
)
@router.post(
    "/",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create account opening request",
)
def create_request(
    request_in: RequestCreate,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> Request:
    handler = get_handler(request_in.request_type)
    prereq_error = handler.check_prerequisites(current_user, request_in.sub_type, db)
    if prereq_error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=prereq_error,
        )

    new_request = Request(
        customer_id=current_user.id,
        request_type=request_in.request_type,
        sub_type=request_in.sub_type,
        status=RequestStatus.PENDING_UPLOAD,
    )
    db.add(new_request)
    db.commit()
    db.refresh(new_request)
    return new_request


def _to_customer_request_response(req: Request) -> RequestResponse:
    return RequestResponse.model_validate(req).model_copy(
        update={"auto_decision": compute_customer_visible_auto_decision(req)}
    )


@router.get(
    "",
    response_model=List[RequestResponse],
    summary="List customer requests",
    include_in_schema=False,
)
@router.get(
    "/",
    response_model=List[RequestResponse],
    summary="List customer requests",
)
def list_my_requests(
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> List[RequestResponse]:
    rows = (
        db.query(Request)
        .filter(Request.customer_id == current_user.id)
        .order_by(Request.created_at.desc())
        .all()
    )
    recover_if_processing_stale(rows, db)
    return [_to_customer_request_response(r) for r in rows]


@router.get(
    "/{id}",
    response_model=RequestResponse,
    summary="Get request detail",
)
@router.get(
    "/{id}/",
    response_model=RequestResponse,
    summary="Get request detail",
    include_in_schema=False,
)
def get_request_detail(
    id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RequestResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    # Customers can only see their own requests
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
    return _to_customer_request_response(req)


@router.get(
    "/{id}/extracted-data",
    response_model=ExtractedDataResponse,
    summary="Get extracted and corrected data for customer review",
)
@router.get(
    "/{id}/extracted-data/",
    response_model=ExtractedDataResponse,
    summary="Get extracted and corrected data for customer review",
    include_in_schema=False,
)
def get_extracted_data(
    id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExtractedDataResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    # Customers can only see their own requests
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
    handler = get_handler(req.request_type)
    non_editable = {f.lower() for f in handler.non_editable_fields}

    doc_responses = []
    for doc in req.documents:
        extracted = doc.extracted_data or {}
        corrected = doc.corrected_data or {}

        all_keys = list(dict.fromkeys(list(extracted.keys()) + list(corrected.keys())))
        fields = []
        editable_flags = {}
        for key in all_keys:
            val = corrected.get(key, extracted.get(key))
            editable = key.lower() not in non_editable
            fields.append(ExtractedFieldInfo(name=key, value=val, editable=editable))
            editable_flags[key] = editable

        norm_path = doc.file_path.replace("\\", "/") if doc.file_path else ""
        img_url = f"/{norm_path}" if norm_path and not norm_path.startswith("/") else norm_path

        doc_responses.append(
            DocumentExtractedData(
                id=doc.id,
                document_id=doc.id,
                document_type=doc.document_type,
                file_path=doc.file_path,
                image_url=img_url,
                ocr_required=doc.ocr_required,
                ocr_completed=doc.ocr_completed,
                extracted_data=doc.extracted_data,
                corrected_data=doc.corrected_data,
                fields=fields,
                editable_flags=editable_flags,
            )
        )

    val_responses = [
        ValidationResultResponse.model_validate(vr)
        for vr in req.validation_results
    ]

    return ExtractedDataResponse(
        request_id=req.id,
        status=req.status,
        auto_decision=compute_customer_visible_auto_decision(req),
        documents=doc_responses,
        validation_results=val_responses,
    )


@router.patch(
    "/{id}/corrections",
    response_model=DocumentResponse,
    summary="Submit field corrections for a document",
)
@router.patch(
    "/{id}/corrections/",
    response_model=DocumentResponse,
    summary="Submit field corrections for a document",
    include_in_schema=False,
)
def submit_corrections(
    id: uuid.UUID,
    correction_in: CorrectionRequest,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> Document:
    req = db.query(Request).filter(Request.id == id).first()
    if not req or req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    # Non-editable fields defined by the request type handler cannot be edited by user
    handler = get_handler(req.request_type)
    non_editable = {f.lower() for f in handler.non_editable_fields}
    for key in correction_in.corrected_fields.keys():
        if key.lower() in non_editable:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{key} cannot be edited",
            )

    doc = (
        db.query(Document)
        .filter(Document.id == correction_in.document_id, Document.request_id == req.id)
        .first()
    )
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    existing_corrected = dict(doc.corrected_data or {})
    existing_corrected.update(correction_in.corrected_fields)
    doc.corrected_data = existing_corrected

    db.commit()
    db.refresh(doc)
    return doc


@router.post(
    "/{id}/submit",
    response_model=RequestResponse,
    summary="Submit request for employee review",
)
@router.post(
    "/{id}/submit/",
    response_model=RequestResponse,
    summary="Submit request for employee review",
    include_in_schema=False,
)
def submit_request_for_review(
    id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> RequestResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req or req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    if req.status == RequestStatus.PROCESSING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot submit request while it is processing",
        )

    req.status = RequestStatus.PENDING_REVIEW
    if req.documents:
        validate_request(req.id, db)

    pending_verifications = enqueue_request_verifications(req, db)
    if req.validation_results or pending_verifications:
        req.auto_decision = compute_auto_decision(
            list(req.validation_results or []),
            request_type=req.request_type,
            document_verifications=pending_verifications,
            sub_type=req.sub_type,
        )

    db.commit()
    db.refresh(req)

    if pending_verifications:
        background_tasks.add_task(verify_request_documents, req.id)

    return _to_customer_request_response(req)


@router.delete(
    "/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a customer request",
)
@router.delete(
    "/{id}/",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a customer request",
    include_in_schema=False,
)
def delete_request(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> None:
    req = db.query(Request).filter(Request.id == id).first()
    if not req or req.customer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    if req.status == RequestStatus.PROCESSING and not is_processing_stale(req):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete request while it is processing",
        )

    # Clean up uploaded physical files for this request
    upload_dir = Path(settings.UPLOAD_DIR) / str(req.id)
    if upload_dir.exists() and upload_dir.is_dir():
        shutil.rmtree(upload_dir, ignore_errors=True)

    db.delete(req)
    db.commit()
    return None

