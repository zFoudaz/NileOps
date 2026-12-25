import logging
import uuid
from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.api.deps import get_current_user, get_db, require_role
from app.models.document import Document
from app.models.document_verification import DocumentVerification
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
from app.services.request_types import get_handler
from app.services.validation.business_rules import (
    compute_auto_decision,
    compute_customer_visible_auto_decision,
)
from app.services.validation.cross_validator import validate_request
from app.services.verification.service import enqueue_request_verifications
from app.temporal.client import (
    get_verification_workflow_status,
    start_verification_workflow,
)
from app.utils.file_storage import delete_request_documents

router = APIRouter()
logger = logging.getLogger(__name__)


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

        img_url = f"/api/documents/{doc.id}/content"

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
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> RequestResponse:
    query = db.query(Request).filter(Request.id == id)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update()
    req = query.first()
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
    if req.status == RequestStatus.PENDING_REVIEW:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Request has already been submitted for review",
        )
    if req.status in (RequestStatus.APPROVED, RequestStatus.REJECTED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Request has already been finalized",
        )
    if req.status not in (RequestStatus.PENDING_UPLOAD, RequestStatus.PENDING_CORRECTION):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot submit request in '{req.status}' status",
        )

    has_active_or_done = (
        db.query(DocumentVerification.id)
        .filter(
            DocumentVerification.request_id == req.id,
            DocumentVerification.status.in_(("running", "completed")),
        )
        .first()
        is not None
    )
    if has_active_or_done:
        wf_status = get_verification_workflow_status(req.id)
        if wf_status and wf_status.get("workflow_status") == "running":
            req.status = RequestStatus.PENDING_REVIEW
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document verification workflow is already running for this request",
            )

    previous_status = req.status
    previous_auto_decision = req.auto_decision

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
        try:
            start_verification_workflow(req.id)
        except WorkflowAlreadyStartedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document verification workflow is already running for this request",
            ) from exc
        except Exception as exc:
            logger.exception(
                "Failed to start Temporal document verification workflow for request %s: %s",
                req.id,
                exc,
            )
            req.status = previous_status
            req.auto_decision = previous_auto_decision
            db.query(DocumentVerification).filter(
                DocumentVerification.request_id == req.id,
                DocumentVerification.status == "pending",
            ).delete(synchronize_session=False)
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Document verification workflow service is temporarily unavailable. Please try again.",
            ) from exc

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

    if req.status == RequestStatus.PROCESSING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete request while it is processing",
        )

    # Clean up stored document files for this request
    delete_request_documents(req.id)

    db.delete(req)
    db.commit()
    return None

