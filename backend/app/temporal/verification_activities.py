from datetime import datetime, timezone
import logging
from typing import Any, Optional
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.database import SessionLocal
from app.models.document import Document
from app.models.document_verification import DocumentVerification
from app.models.enums import DocumentType, RequestStatus
from app.models.request import Request
from app.services.validation.business_rules import compute_auto_decision
from app.services.verification.agent import (
    build_verification_context,
    finalize_document_verification,
    run_verifier_llm_turn,
)
from app.services.verification.service import _doc_type_val, _select_verifiable_documents
from app.services.verification.tools import (
    execute_dates_tool,
    execute_forensics_tool,
    execute_identity_tool,
    execute_kb_search_tool,
    execute_math_tool,
)

logger = logging.getLogger(__name__)


@activity.defn
def fetch_pending_verifications(request_id: str) -> dict[str, Any]:
    """Return ordered verifiable documents not yet completed plus any saved income fields."""
    req_uuid = UUID(request_id)
    db = SessionLocal()
    try:
        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is None:
            logger.warning("Request %s not found when fetching pending verifications", request_id)
            return {"documents": [], "existing_income_extracted_fields": None}

        ordered_docs = _select_verifiable_documents(req)
        if not ordered_docs:
            return {"documents": [], "existing_income_extracted_fields": None}

        doc_ids = [doc.id for doc in ordered_docs]
        existing_rows = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.document_id.in_(doc_ids))
            .all()
        )
        dv_by_doc_id = {row.document_id: row for row in existing_rows}

        pending_documents: list[dict[str, str]] = []
        existing_income_extracted_fields: Optional[dict[str, Any]] = None

        for doc in ordered_docs:
            doc_type_val = _doc_type_val(doc.document_type)
            dv = dv_by_doc_id.get(doc.id)
            if dv is not None and dv.status == "completed":
                if (
                    doc_type_val == DocumentType.PROOF_OF_INCOME.value
                    and isinstance(dv.extracted_fields, dict)
                ):
                    existing_income_extracted_fields = dict(dv.extracted_fields)
                continue

            pending_documents.append(
                {
                    "document_id": str(doc.id),
                    "document_type": doc_type_val,
                }
            )

        return {
            "documents": pending_documents,
            "existing_income_extracted_fields": existing_income_extracted_fields,
        }
    finally:
        db.close()


@activity.defn
def prepare_verification_document(
    request_id: str,
    document_id: str,
    income_extracted_fields: Optional[dict[str, Any]],
    today_iso: str,
) -> dict[str, Any]:
    """Mark a document verification as running and return its serializable agent context."""
    req_uuid = UUID(request_id)
    doc_uuid = UUID(document_id)
    db = SessionLocal()
    try:
        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is None:
            raise ApplicationError(
                f"Request {request_id} not found for document verification",
                non_retryable=True,
            )

        doc = (
            db.query(Document)
            .filter(Document.id == doc_uuid, Document.request_id == req_uuid)
            .first()
        )
        if doc is None:
            raise ApplicationError(
                f"Document {document_id} not found on request {request_id}",
                non_retryable=True,
            )

        now = datetime.now(timezone.utc)
        dv = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.document_id == doc.id)
            .first()
        )
        if dv is None:
            dv = DocumentVerification(
                document_id=doc.id,
                request_id=req.id,
                status="running",
                error_message=None,
                created_at=now,
                updated_at=now,
            )
            db.add(dv)
        else:
            dv.status = "running"
            dv.error_message = None
            dv.updated_at = now

        ctx = build_verification_context(
            db=db,
            request=req,
            document=doc,
            income_extracted_fields=income_extracted_fields,
            today_iso=today_iso,
        )
        db.commit()
        return ctx
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def run_verifier_llm_turn_activity(
    file_path: str,
    mime_type: str,
    messages: list[dict[str, Any]],
    bind_tools: bool = True,
) -> dict[str, Any]:
    """Execute one VLM turn, reading image bytes from storage outside workflow state."""
    try:
        return run_verifier_llm_turn(
            file_path=file_path,
            mime_type=mime_type,
            messages=messages,
            bind_tools=bind_tools,
        )
    except ValueError as exc:
        raise ApplicationError(str(exc), non_retryable=True) from exc


@activity.defn
def verify_tool_image_forensics(file_path: str) -> dict[str, Any]:
    """Run deterministic image forensics check on the stored document."""
    return execute_forensics_tool(file_path)


@activity.defn
def verify_tool_dates_and_freshness(
    document_type: str,
    request_type: str,
    sub_type: Optional[str],
    today_iso: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Run deterministic date/freshness verification using only allowed VLM arguments."""
    safe_args = args if isinstance(args, dict) else {}
    return execute_dates_tool(
        document_type=document_type,
        request_type=request_type,
        sub_type=sub_type,
        today_iso=today_iso,
        document_subtype=safe_args.get("document_subtype") or "unknown",
        issue_date=safe_args.get("issue_date"),
        expiry_date=safe_args.get("expiry_date"),
        maturity_date=safe_args.get("maturity_date"),
        hire_date=safe_args.get("hire_date"),
    )


@activity.defn
def verify_tool_math_and_policy(
    document_type: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Run deterministic math and policy verification using only allowed VLM arguments."""
    safe_args = args if isinstance(args, dict) else {}
    return execute_math_tool(
        document_type=document_type,
        document_subtype=safe_args.get("document_subtype") or "unknown",
        basic_salary=safe_args.get("basic_salary"),
        allowances=safe_args.get("allowances"),
        gross_salary=safe_args.get("gross_salary"),
        deductions=safe_args.get("deductions"),
        net_salary=safe_args.get("net_salary"),
        written_net_amount_numeric=safe_args.get("written_net_amount_numeric"),
        average_monthly_salary_deposit=safe_args.get("average_monthly_salary_deposit"),
        guarantee_amount=safe_args.get("guarantee_amount"),
    )


@activity.defn
def verify_tool_customer_identity(
    reference_identity: dict[str, Optional[str]],
    income_employer_name: Optional[str],
    fallback_subtype: Optional[str],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Run deterministic identity cross-check using only allowed VLM arguments."""
    safe_args = args if isinstance(args, dict) else {}
    return execute_identity_tool(
        reference_identity=reference_identity,
        income_employer_name=income_employer_name,
        fallback_subtype=fallback_subtype,
        holder_name=safe_args.get("holder_name"),
        national_id=safe_args.get("national_id"),
        job_title=safe_args.get("job_title"),
        employer_name=safe_args.get("employer_name"),
        document_subtype=safe_args.get("document_subtype"),
    )


@activity.defn
def verify_tool_search_policy_kb(query: str) -> dict[str, Any]:
    """Query the bank policy knowledge base inside a short-lived DB session."""
    db = SessionLocal()
    try:
        return execute_kb_search_tool(db, query)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def save_document_verification_result(
    request_id: str,
    document_id: str,
    document_type: str,
    model_name: str,
    state_dict: dict[str, Any],
    parsed_final: dict[str, Any],
) -> dict[str, Any]:
    """Finalize and persist a completed DocumentVerification record."""
    res = finalize_document_verification(
        document_type=document_type,
        state_dict=state_dict,
        parsed_final=parsed_final,
        model_name=model_name,
    )
    req_uuid = UUID(request_id)
    doc_uuid = UUID(document_id)
    now = datetime.now(timezone.utc)

    db = SessionLocal()
    try:
        dv = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.document_id == doc_uuid)
            .first()
        )
        if dv is None:
            dv = DocumentVerification(
                document_id=doc_uuid,
                request_id=req_uuid,
                created_at=now,
                updated_at=now,
            )
            db.add(dv)

        dv.status = "completed"
        dv.verdict = res.verdict
        dv.detected_subtype = res.detected_subtype
        dv.summary_ar = res.summary_ar
        dv.extracted_fields = res.extracted_fields
        dv.checks = res.checks
        dv.warnings = res.warnings
        dv.out_of_band_checklist = res.out_of_band_checklist
        dv.tools_used = res.tools_used
        dv.model_name = res.model_name
        dv.error_message = None
        dv.updated_at = now

        db.commit()
        return {
            "status": "completed",
            "verdict": res.verdict,
            "detected_subtype": res.detected_subtype,
            "extracted_fields": res.extracted_fields,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def mark_single_document_verification_failed(
    request_id: str,
    document_id: str,
    error_message: str,
) -> None:
    """Persist a single document verification failure without blocking sibling documents."""
    req_uuid = UUID(request_id)
    doc_uuid = UUID(document_id)
    now = datetime.now(timezone.utc)

    db = SessionLocal()
    try:
        dv = (
            db.query(DocumentVerification)
            .filter(DocumentVerification.document_id == doc_uuid)
            .first()
        )
        if dv is None:
            dv = DocumentVerification(
                document_id=doc_uuid,
                request_id=req_uuid,
                created_at=now,
                updated_at=now,
            )
            db.add(dv)

        dv.status = "failed"
        dv.verdict = None
        dv.error_message = f"تعذر إكمال الفحص الذكي للمستند: {error_message}"
        dv.updated_at = now
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def finalize_verification_request(request_id: str) -> Optional[str]:
    """Recompute request auto_decision once document verifications finish."""
    req_uuid = UUID(request_id)
    db = SessionLocal()
    try:
        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is None:
            logger.warning("Request %s not found during verification finalization", request_id)
            return None

        if req.status == RequestStatus.PENDING_REVIEW:
            all_verifications = (
                db.query(DocumentVerification)
                .filter(DocumentVerification.request_id == req.id)
                .all()
            )
            req.auto_decision = compute_auto_decision(
                list(req.validation_results or []),
                request_type=req.request_type,
                document_verifications=all_verifications,
                sub_type=req.sub_type,
            )
            req.updated_at = datetime.now(timezone.utc)
            db.commit()

        return (
            req.auto_decision.value
            if hasattr(req.auto_decision, "value")
            else req.auto_decision
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@activity.defn
def fail_pending_verifications(request_id: str, error_message: str) -> int:
    """Fail only pending/running verifications after workflow failure and refresh auto_decision."""
    req_uuid = UUID(request_id)
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        pending_rows = (
            db.query(DocumentVerification)
            .filter(
                DocumentVerification.request_id == req_uuid,
                DocumentVerification.status.in_(("pending", "running")),
            )
            .all()
        )
        for dv in pending_rows:
            dv.status = "failed"
            dv.verdict = None
            dv.error_message = error_message
            dv.updated_at = now
        if pending_rows:
            db.flush()

        req = db.query(Request).filter(Request.id == req_uuid).first()
        if req is not None and req.status == RequestStatus.PENDING_REVIEW:
            all_verifications = (
                db.query(DocumentVerification)
                .filter(DocumentVerification.request_id == req.id)
                .all()
            )
            req.auto_decision = compute_auto_decision(
                list(req.validation_results or []),
                request_type=req.request_type,
                document_verifications=all_verifications,
                sub_type=req.sub_type,
            )
            req.updated_at = now

        db.commit()
        return len(pending_rows)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


ALL_VERIFICATION_ACTIVITIES: list = [
    fetch_pending_verifications,
    prepare_verification_document,
    run_verifier_llm_turn_activity,
    verify_tool_image_forensics,
    verify_tool_dates_and_freshness,
    verify_tool_math_and_policy,
    verify_tool_customer_identity,
    verify_tool_search_policy_kb,
    save_document_verification_result,
    mark_single_document_verification_failed,
    finalize_verification_request,
    fail_pending_verifications,
]
