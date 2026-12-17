from datetime import datetime, timezone
import logging
from typing import Dict, List
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.database import SessionLocal
from app.models.document import Document
from app.models.enums import RequestStatus
from app.models.request import Request
from app.services.ocr.extractor import extract_raw_text, parse_document_text
from app.services.validation.business_rules import compute_auto_decision
from app.services.validation.cross_validator import validate_request

logger = logging.getLogger(__name__)


@activity.defn
def fetch_pending_ocr_documents(request_id: str) -> List[Dict[str, str]]:
    """Load OCR-required documents that have not yet completed OCR for a request."""
    req_uuid = UUID(request_id)
    db = SessionLocal()
    try:
        documents = (
            db.query(Document)
            .filter(
                Document.request_id == req_uuid,
                Document.ocr_required == True,
                Document.ocr_completed == False,
            )
            .order_by(Document.created_at.asc())
            .all()
        )
        return [
            {
                "document_id": str(doc.id),
                "file_path": doc.file_path,
                "document_type": (
                    doc.document_type.value
                    if hasattr(doc.document_type, "value")
                    else str(doc.document_type)
                ),
            }
            for doc in documents
        ]
    finally:
        db.close()


@activity.defn
def extract_document_raw_text(file_path: str, document_type: str) -> str:
    """Stage 1: Transcribe raw text from document image via existing Vision OCR service."""
    try:
        return extract_raw_text(file_path, document_type)
    except (FileNotFoundError, ValueError) as exc:
        raise ApplicationError(str(exc), non_retryable=True) from exc


@activity.defn
def parse_and_save_document(document_id: str, raw_text: str, document_type: str) -> bool:
    """Stage 2: Parse raw text into structured JSON and persist it on the Document record."""
    doc_uuid = UUID(document_id)
    extracted = parse_document_text(raw_text, document_type) if raw_text and raw_text.strip() else {}

    db = SessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_uuid).first()
        if doc is None:
            logger.warning("Document %s disappeared before OCR save", document_id)
            return False

        doc.extracted_data = extracted
        doc.ocr_completed = True

        req = db.query(Request).filter(Request.id == doc.request_id).first()
        if req is not None:
            req.updated_at = datetime.now(timezone.utc)

        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def finalize_ocr_request(request_id: str) -> str:
    """Run cross-validation + auto-decision once and move request to PENDING_CORRECTION."""
    req_uuid = UUID(request_id)
    db = SessionLocal()
    try:
        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is None:
            logger.warning("Request %s not found during OCR finalization", request_id)
            return "deleted"

        validations = validate_request(req_uuid, db)
        decision = compute_auto_decision(
            validations,
            request_type=req.request_type,
            sub_type=req.sub_type,
        )
        req.auto_decision = decision
        req.status = RequestStatus.PENDING_CORRECTION
        req.updated_at = datetime.now(timezone.utc)
        db.commit()
        return req.status.value if hasattr(req.status, "value") else str(req.status)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def reset_ocr_request_status(request_id: str) -> None:
    """Reset a stuck PROCESSING request back to PENDING_UPLOAD after unrecoverable workflow failure."""
    req_uuid = UUID(request_id)
    db = SessionLocal()
    try:
        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is not None and req.status == RequestStatus.PROCESSING:
            req.status = RequestStatus.PENDING_UPLOAD
            req.updated_at = datetime.now(timezone.utc)
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
