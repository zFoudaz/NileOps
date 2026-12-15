from datetime import datetime, timezone
import logging
from typing import Any, Optional, Set
from uuid import UUID

from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.document import Document
from app.models.document_verification import DocumentVerification
from app.models.enums import DocumentType, RequestStatus
from app.models.request import Request
from app.services.request_types import get_handler
from app.services.validation.business_rules import compute_auto_decision
from app.services.verification.agent import run_document_verification_agent

logger = logging.getLogger(__name__)
_ACTIVE_VERIFICATION_IDS: Set[UUID] = set()

STALE_VERIFICATION_MSG = "انتهت مهلة الفحص الذكي للمستند. يرجى مراجعة المستند يدوياً."
INTERRUPTED_VERIFICATION_MSG = "تعذر إكمال الفحص الذكي للمستند بسبب إعادة تشغيل الخادم. يرجى مراجعة المستند يدوياً."

_DOC_ORDER = {
    DocumentType.PROOF_OF_INCOME.value: 0,
    DocumentType.GUARANTEE_PROOF.value: 1,
}


def _doc_type_val(doc_type: Any) -> str:
    return doc_type.value.lower() if hasattr(doc_type, "value") else str(doc_type).strip().lower()


def _select_verifiable_documents(req: Request) -> list[Document]:
    """Return latest uploaded Document per agent-verified DocumentType, ordered income before guarantee."""
    handler = get_handler(req.request_type)
    required_agent_types = {
        dt.value.lower()
        for dt in handler.get_agent_verified_documents_for_sub_type(req.sub_type)
    }
    if not required_agent_types:
        return []

    latest_by_type: dict[str, Document] = {}
    sorted_docs = sorted(
        list(req.documents or []),
        key=lambda d: d.created_at or datetime.min.replace(tzinfo=timezone.utc),
    )
    for doc in sorted_docs:
        tval = _doc_type_val(doc.document_type)
        if tval in required_agent_types:
            latest_by_type[tval] = doc

    return sorted(
        latest_by_type.values(),
        key=lambda d: _DOC_ORDER.get(_doc_type_val(d.document_type), 99),
    )


def is_verification_stale(
    dv: DocumentVerification,
    timeout_seconds: Optional[int] = None,
) -> bool:
    """Return True when a pending/running verification has no active worker and exceeded its timeout."""
    if dv.status not in ("pending", "running"):
        return False
    if dv.request_id in _ACTIVE_VERIFICATION_IDS:
        return False
    updated_at = dv.updated_at or dv.created_at
    if updated_at is None:
        return True
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    threshold = timeout_seconds if timeout_seconds is not None else settings.VERIFICATION_TIMEOUT_SECONDS
    return (datetime.now(timezone.utc) - updated_at).total_seconds() >= threshold


def mark_stale_verifications_failed(
    verifications: list[DocumentVerification],
    db: Session,
) -> bool:
    """Transition any stale pending/running verifications to 'failed' so approvals never deadlock."""
    changed = False
    now = datetime.now(timezone.utc)
    for dv in verifications:
        if is_verification_stale(dv):
            dv.status = "failed"
            dv.error_message = STALE_VERIFICATION_MSG
            dv.updated_at = now
            changed = True
    if changed:
        db.commit()
    return changed


def recover_stuck_verifications(db: Optional[Session] = None) -> int:
    """Reset orphaned pending/running verifications to 'failed' on server startup."""
    should_close = False
    if db is None:
        db = SessionLocal()
        should_close = True

    try:
        stuck = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.status.in_(("pending", "running")))
            .all()
        )
        now = datetime.now(timezone.utc)
        for dv in stuck:
            dv.status = "failed"
            dv.error_message = INTERRUPTED_VERIFICATION_MSG
            dv.updated_at = now
        if stuck:
            db.commit()
            logger.warning("Recovered %d stuck document verification(s) to failed", len(stuck))
        return len(stuck)
    except Exception:
        db.rollback()
        raise
    finally:
        if should_close:
            db.close()


def enqueue_request_verifications(req: Request, db: Session) -> list[DocumentVerification]:
    """Create or reset pending DocumentVerification records for a request's verifiable documents."""
    docs = _select_verifiable_documents(req)
    if not docs:
        return []

    verifications: list[DocumentVerification] = []
    now = datetime.now(timezone.utc)
    for doc in docs:
        dv = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.document_id == doc.id)
            .first()
        )
        if dv is None:
            dv = DocumentVerification(
                document_id=doc.id,
                request_id=req.id,
                status="pending",
                verdict=None,
                error_message=None,
                created_at=now,
                updated_at=now,
            )
            db.add(dv)
        else:
            dv.status = "pending"
            dv.verdict = None
            dv.detected_subtype = None
            dv.summary_ar = None
            dv.extracted_fields = None
            dv.checks = None
            dv.warnings = None
            dv.out_of_band_checklist = None
            dv.tools_used = None
            dv.model_name = None
            dv.error_message = None
            dv.updated_at = now
        verifications.append(dv)

    db.flush()
    return verifications


def verify_request_documents(
    request_id: UUID,
    db: Optional[Session] = None,
    llm: Optional[Any] = None,
    embeddings: Optional[Any] = None,
) -> None:
    """Background worker running the VLM Verification Agent on a request's verifiable documents."""
    should_close = False
    if db is None:
        db = SessionLocal()
        should_close = True

    _ACTIVE_VERIFICATION_IDS.add(request_id)
    try:
        req = db.query(Request).filter(Request.id == request_id).first()
        if not req:
            return

        docs = _select_verifiable_documents(req)
        if not docs:
            return

        income_extracted_fields: Optional[dict[str, Any]] = None
        processed_verifications: list[DocumentVerification] = []

        for doc in docs:
            dv = (
                db.query(DocumentVerification)
                .filter(DocumentVerification.document_id == doc.id)
                .first()
            )
            if dv is None:
                dv = DocumentVerification(
                    document_id=doc.id,
                    request_id=req.id,
                    status="pending",
                )
                db.add(dv)
                db.flush()

            dv.status = "running"
            dv.error_message = None
            dv.updated_at = datetime.now(timezone.utc)
            db.commit()

            try:
                agent_res = run_document_verification_agent(
                    db=db,
                    request=req,
                    document=doc,
                    income_extracted_fields=income_extracted_fields,
                    llm=llm,
                    embeddings=embeddings,
                )
                dv.status = "completed"
                dv.verdict = agent_res.verdict
                dv.detected_subtype = agent_res.detected_subtype
                dv.summary_ar = agent_res.summary_ar
                dv.extracted_fields = agent_res.extracted_fields
                dv.checks = agent_res.checks
                dv.warnings = agent_res.warnings
                dv.out_of_band_checklist = agent_res.out_of_band_checklist
                dv.tools_used = agent_res.tools_used
                dv.model_name = agent_res.model_name
                dv.error_message = None
                dv.updated_at = datetime.now(timezone.utc)
                db.commit()

                if _doc_type_val(doc.document_type) == DocumentType.PROOF_OF_INCOME.value:
                    income_extracted_fields = agent_res.extracted_fields
            except Exception as exc:
                db.rollback()
                logger.exception(
                    "Document verification failed for doc %s on request %s: %s",
                    doc.id,
                    request_id,
                    exc,
                )
                dv_err = (
                    db.query(DocumentVerification)
                    .filter(DocumentVerification.document_id == doc.id)
                    .first()
                )
                if dv_err is not None:
                    dv_err.status = "failed"
                    dv_err.verdict = None
                    dv_err.error_message = f"تعذر إكمال الفحص الذكي للمستند: {exc}"
                    dv_err.updated_at = datetime.now(timezone.utc)
                    db.commit()
                    dv = dv_err

            processed_verifications.append(dv)

        db.refresh(req)
        if req.status == RequestStatus.PENDING_REVIEW:
            all_verifications = (
                db.query(DocumentVerification)
                .filter(DocumentVerification.request_id == req.id)
                .all()
            )
            req.auto_decision = compute_auto_decision(
                list(req.validation_results or []),
                request_type=req.request_type,
                document_verifications=all_verifications or processed_verifications,
                sub_type=req.sub_type,
            )
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Verification worker failed for request %s: %s", request_id, exc)
    finally:
        _ACTIVE_VERIFICATION_IDS.discard(request_id)
        if should_close:
            db.close()
