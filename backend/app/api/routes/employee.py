import uuid
from datetime import datetime, timezone
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
import redis
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_role
from app.config import settings
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.schemas.bank_account import BankAccountResponse
from app.schemas.document import DocumentResponse
from app.schemas.document_verification import (
    DocumentVerificationResponse,
    DocumentVerificationStatusItem,
    VerificationStatusResponse,
)
from app.schemas.request import EmployeeRequestResponse, ReviewLockResponse, VerifyRequest
from app.schemas.user import UserResponse
from app.schemas.validation_result import ValidationResultResponse
from app.services.locks import (
    ReviewLockInfo,
    acquire_or_refresh_review_lock,
    acquire_verify_mutex,
    get_review_lock,
    get_review_locks_bulk,
    release_review_lock,
    release_verify_mutex,
)
from app.services.redis_client import get_redis_client
from app.services.request_types import get_handler
from app.services.validation.helpers import get_doc_data, normalize_digits
from app.temporal.client import (
    get_verification_workflow_status,
    verification_workflow_id,
)

router = APIRouter(dependencies=[Depends(require_role(UserRole.EMPLOYEE))])

_DOC_VERIFICATION_ORDER = {
    DocumentType.PROOF_OF_INCOME.value: 0,
    DocumentType.GUARANTEE_PROOF.value: 1,
}


def _sorted_document_verifications(req: Request):
    return sorted(
        list(req.document_verifications or []),
        key=lambda item: _DOC_VERIFICATION_ORDER.get(
            (
                item.document.document_type.value.lower()
                if item.document and hasattr(item.document.document_type, "value")
                else str(item.document.document_type).lower()
            )
            if item.document
            else "",
            99,
        ),
    )


def _format_already_verified_detail(req: Request) -> str:
    verifier_name = req.verifier.name if req.verifier and req.verifier.name else "another employee"
    if req.status == RequestStatus.APPROVED:
        return f"Request has already been approved by {verifier_name}"
    if req.status == RequestStatus.REJECTED:
        return f"Request has already been rejected by {verifier_name}"
    return "Request has already been verified"


def _to_lock_response(
    lock: Optional[ReviewLockInfo],
    current_user_id: Optional[uuid.UUID],
) -> Optional[ReviewLockResponse]:
    if lock is None:
        return None
    return ReviewLockResponse(
        employee_id=uuid.UUID(lock.employee_id),
        employee_name=lock.employee_name,
        locked_at=lock.locked_at,
        expires_in_seconds=lock.expires_in_seconds,
        is_mine=bool(current_user_id and str(current_user_id) == str(lock.employee_id)),
    )


def _to_employee_response(
    req: Request,
    review_lock: Optional[ReviewLockInfo] = None,
    current_user_id: Optional[uuid.UUID] = None,
) -> EmployeeRequestResponse:
    customer_dto = UserResponse.model_validate(req.customer) if req.customer else None
    verifier_dto = UserResponse.model_validate(req.verifier) if req.verifier else None

    docs = []
    for d in req.documents:
        img_url = f"/api/documents/{d.id}/content"
        docs.append(
            DocumentResponse(
                id=d.id,
                request_id=d.request_id,
                document_type=d.document_type,
                file_path=d.file_path,
                image_url=img_url,
                ocr_required=d.ocr_required,
                ocr_completed=d.ocr_completed,
                extracted_data=d.extracted_data,
                corrected_data=d.corrected_data,
                created_at=d.created_at,
            )
        )

    val_results = [
        ValidationResultResponse.model_validate(vr)
        for vr in req.validation_results
    ]

    doc_verifications = []
    for dv in _sorted_document_verifications(req):
        if dv.document is None:
            continue
        doc_verifications.append(
            DocumentVerificationResponse(
                id=dv.id,
                document_id=dv.document_id,
                request_id=dv.request_id,
                document_type=dv.document.document_type,
                status=dv.status,
                verdict=dv.verdict,
                detected_subtype=dv.detected_subtype,
                summary_ar=dv.summary_ar,
                extracted_fields=dv.extracted_fields,
                checks=list(dv.checks or []),
                warnings=list(dv.warnings or []),
                out_of_band_checklist=list(dv.out_of_band_checklist or []),
                tools_used=list(dv.tools_used or []),
                model_name=dv.model_name,
                error_message=dv.error_message,
                created_at=dv.created_at,
                updated_at=dv.updated_at,
            )
        )

    current_account_dto: Optional[BankAccountResponse] = None
    req_type_val = (
        req.request_type.value.lower()
        if hasattr(req.request_type, "value")
        else str(req.request_type).lower()
    )
    if req_type_val == RequestType.KYC_UPDATE.value and req.customer:
        active_accounts = sorted(
            [a for a in (req.customer.bank_accounts or []) if a.status == "active"],
            key=lambda a: a.created_at,
            reverse=True,
        )
        if active_accounts:
            front_doc = next(
                (
                    d
                    for d in (req.documents or [])
                    if (
                        d.document_type.value.lower()
                        if hasattr(d.document_type, "value")
                        else str(d.document_type).lower()
                    )
                    == DocumentType.NATIONAL_ID_FRONT.value
                ),
                None,
            )
            front_nid_raw = get_doc_data(front_doc).get("national_id")
            front_nid = normalize_digits(str(front_nid_raw)) if front_nid_raw else ""
            matched_acc = None
            if front_nid:
                matched_acc = next(
                    (
                        a
                        for a in active_accounts
                        if a.national_id and normalize_digits(str(a.national_id)) == front_nid
                    ),
                    None,
                )
            current_account_dto = BankAccountResponse.model_validate(matched_acc or active_accounts[0])

    return EmployeeRequestResponse(
        id=req.id,
        customer_id=req.customer_id,
        request_type=req.request_type,
        sub_type=req.sub_type,
        status=req.status,
        auto_decision=req.auto_decision,
        rejection_reason=req.rejection_reason,
        verified_by=req.verified_by,
        verified_at=req.verified_at,
        created_at=req.created_at,
        updated_at=req.updated_at,
        customer=customer_dto,
        verifier=verifier_dto,
        customer_name=req.customer.name if req.customer else None,
        customer_email=req.customer.email if req.customer else None,
        verifier_name=req.verifier.name if req.verifier else None,
        documents=docs,
        validation_results=val_results,
        document_verifications=doc_verifications,
        required_documents=req.required_documents,
        current_account=current_account_dto,
        review_lock=_to_lock_response(review_lock, current_user_id),
    )


@router.get(
    "/requests",
    response_model=List[EmployeeRequestResponse],
    summary="List requests for employee review",
)
@router.get(
    "/requests/",
    response_model=List[EmployeeRequestResponse],
    summary="List requests for employee review",
    include_in_schema=False,
)
def list_requests(
    status: Optional[str] = Query(default=None, description="Filter by status (default: pending_review)"),
    sub_type: Optional[str] = Query(default=None, description="Filter by account sub_type"),
    start_date: Optional[datetime] = Query(default=None, description="Filter by created_at >= start_date"),
    end_date: Optional[datetime] = Query(default=None, description="Filter by created_at <= end_date"),
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=20, ge=1, le=100, description="Page size limit"),
    skip: Optional[int] = Query(default=None, ge=0, description="Offset override"),
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    db: Session = Depends(get_db),
    redis_client: Optional[redis.Redis] = Depends(get_redis_client),
) -> List[EmployeeRequestResponse]:
    query = db.query(Request)

    # Status filter: defaults to pending_review if not provided
    if status is None:
        query = query.filter(Request.status == RequestStatus.PENDING_REVIEW)
    elif status.strip().lower() != "all":
        query = query.filter(Request.status == status.strip().lower())

    if sub_type:
        query = query.filter(Request.sub_type == sub_type.strip().lower())

    if start_date:
        query = query.filter(Request.created_at >= start_date)
    if end_date:
        query = query.filter(Request.created_at <= end_date)

    offset = skip if skip is not None else (page - 1) * limit
    requests = query.order_by(Request.created_at.desc()).offset(offset).limit(limit).all()

    locks_by_id = get_review_locks_bulk(redis_client, [r.id for r in requests])
    return [
        _to_employee_response(r, review_lock=locks_by_id.get(r.id), current_user_id=current_user.id)
        for r in requests
    ]


@router.get(
    "/requests/{id}",
    response_model=EmployeeRequestResponse,
    summary="Get full request details for employee review",
)
@router.get(
    "/requests/{id}/",
    response_model=EmployeeRequestResponse,
    summary="Get full request details for employee review",
    include_in_schema=False,
)
def get_request_detail(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    db: Session = Depends(get_db),
    redis_client: Optional[redis.Redis] = Depends(get_redis_client),
) -> EmployeeRequestResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    lock = get_review_lock(redis_client, req.id)
    return _to_employee_response(req, review_lock=lock, current_user_id=current_user.id)


@router.get(
    "/requests/{id}/verification-status",
    response_model=VerificationStatusResponse,
    summary="Get AI document verification workflow status for a request",
)
@router.get(
    "/requests/{id}/verification-status/",
    response_model=VerificationStatusResponse,
    summary="Get AI document verification workflow status for a request",
    include_in_schema=False,
)
def get_request_verification_status(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    db: Session = Depends(get_db),
) -> VerificationStatusResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    temporal_info = get_verification_workflow_status(req.id)

    workflow_id = (temporal_info or {}).get("workflow_id") or verification_workflow_id(req.id)
    workflow_status = (temporal_info or {}).get("workflow_status") or "not_started"
    current_stage = (temporal_info or {}).get("stage")
    current_doc_id_raw = (temporal_info or {}).get("current_document_id")
    current_doc_type_raw = (temporal_info or {}).get("current_document_type")
    current_iteration = (temporal_info or {}).get("current_iteration")
    current_step = (temporal_info or {}).get("current_step")

    current_document_id: Optional[uuid.UUID] = None
    if current_doc_id_raw:
        try:
            current_document_id = uuid.UUID(str(current_doc_id_raw))
        except (ValueError, TypeError):
            current_document_id = None

    current_document_type: Optional[DocumentType] = None
    if current_doc_type_raw:
        try:
            current_document_type = DocumentType(str(current_doc_type_raw).strip().lower())
        except ValueError:
            current_document_type = None

    doc_items: List[DocumentVerificationStatusItem] = []
    for dv in _sorted_document_verifications(req):
        if dv.document is None:
            continue
        doc_items.append(
            DocumentVerificationStatusItem(
                document_id=dv.document_id,
                document_type=dv.document.document_type,
                status=dv.status,
                verdict=dv.verdict,
                detected_subtype=dv.detected_subtype,
                error_message=dv.error_message,
            )
        )

    completed_count = sum(1 for item in doc_items if item.status == "completed")
    pending_count = sum(1 for item in doc_items if item.status in ("pending", "running"))

    return VerificationStatusResponse(
        request_id=req.id,
        request_status=req.status,
        workflow_id=workflow_id,
        run_id=(temporal_info or {}).get("run_id"),
        workflow_status=workflow_status,
        current_stage=current_stage,
        current_document_id=current_document_id,
        current_document_type=current_document_type,
        current_iteration=current_iteration,
        current_step=current_step,
        total_documents=len(doc_items),
        completed_documents=completed_count,
        pending_documents=pending_count,
        started_at=(temporal_info or {}).get("started_at"),
        closed_at=(temporal_info or {}).get("closed_at"),
        documents=doc_items,
    )


@router.post(
    "/requests/{id}/lock",
    response_model=ReviewLockResponse,
    summary="Acquire or refresh an employee review lock on a pending_review request",
)
@router.post(
    "/requests/{id}/lock/",
    response_model=ReviewLockResponse,
    summary="Acquire or refresh an employee review lock on a pending_review request",
    include_in_schema=False,
)
def lock_request_for_review(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    db: Session = Depends(get_db),
    redis_client: Optional[redis.Redis] = Depends(get_redis_client),
) -> ReviewLockResponse:
    req = db.query(Request).filter(Request.id == id).first()
    if not req:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )

    if (
        req.verified_by is not None
        or req.verified_at is not None
        or req.status in (RequestStatus.APPROVED, RequestStatus.REJECTED)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_format_already_verified_detail(req),
        )

    if req.status != RequestStatus.PENDING_REVIEW:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only pending_review requests can be locked",
        )

    acquired, lock_info = acquire_or_refresh_review_lock(
        redis_client=redis_client,
        request_id=req.id,
        employee_id=current_user.id,
        employee_name=current_user.name,
    )
    if not acquired and lock_info is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Request is currently being reviewed by {lock_info.employee_name}",
        )

    if lock_info is None:
        return ReviewLockResponse(
            employee_id=current_user.id,
            employee_name=current_user.name,
            locked_at=datetime.now(timezone.utc),
            expires_in_seconds=settings.REVIEW_LOCK_TTL_SECONDS,
            is_mine=True,
        )

    return _to_lock_response(lock_info, current_user.id)  # type: ignore[return-value]


@router.delete(
    "/requests/{id}/lock",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Release the current employee's review lock on a request",
)
@router.delete(
    "/requests/{id}/lock/",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Release the current employee's review lock on a request",
    include_in_schema=False,
)
def unlock_request_for_review(
    id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    redis_client: Optional[redis.Redis] = Depends(get_redis_client),
) -> Response:
    release_review_lock(
        redis_client=redis_client,
        request_id=id,
        employee_id=current_user.id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/requests/{id}/verify",
    response_model=EmployeeRequestResponse,
    summary="Approve or reject a request with verification notes",
)
@router.post(
    "/requests/{id}/verify/",
    response_model=EmployeeRequestResponse,
    summary="Approve or reject a request with verification notes",
    include_in_schema=False,
)
def verify_request(
    id: uuid.UUID,
    verify_in: VerifyRequest,
    current_user: User = Depends(require_role(UserRole.EMPLOYEE)),
    db: Session = Depends(get_db),
    redis_client: Optional[redis.Redis] = Depends(get_redis_client),
) -> EmployeeRequestResponse:
    review_lock = get_review_lock(redis_client, id)
    if review_lock is not None and str(review_lock.employee_id) != str(current_user.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Request is currently being reviewed by {review_lock.employee_name}",
        )

    mutex_token, holder = acquire_verify_mutex(
        redis_client=redis_client,
        request_id=id,
        employee_id=current_user.id,
        employee_name=current_user.name,
    )
    if mutex_token is None:
        holder_name = (holder or {}).get("employee_name") or "another employee"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Request is currently being processed by {holder_name}",
        )

    try:
        query = db.query(Request).filter(Request.id == id)
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            query = query.with_for_update()
        req = query.first()
        if not req:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Request not found",
            )

        # Review Focus #4: If already verified, return 409 Conflict
        if (
            req.verified_by is not None
            or req.verified_at is not None
            or req.status in (RequestStatus.APPROVED, RequestStatus.REJECTED)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=_format_already_verified_detail(req),
            )

        if any(dv.status in ("pending", "running") for dv in (req.document_verifications or [])):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="AI document verification is still in progress. Please wait until verification completes.",
            )

        clean_decision = verify_in.decision.strip().lower()
        if clean_decision not in ("approved", "rejected"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Decision must be 'approved' or 'rejected'",
            )

        if clean_decision == "rejected":
            if not verify_in.reason or not verify_in.reason.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Rejection reason is required when rejecting a request",
                )
            req.status = RequestStatus.REJECTED
            req.rejection_reason = verify_in.reason.strip()
        else:
            req.status = RequestStatus.APPROVED
            req.rejection_reason = None
            get_handler(req.request_type).on_approved(req, db)

        req.verified_by = current_user.id
        req.verified_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(req)
        release_review_lock(redis_client, id, current_user.id, force=True)
        return _to_employee_response(req, review_lock=None, current_user_id=current_user.id)
    finally:
        release_verify_mutex(redis_client, id, mutex_token)
