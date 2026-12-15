import json
import uuid
from typing import Any, Optional

from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.models.bank_account import BankAccount
from app.models.request import Request
from app.models.user import User
from app.services.rag.retriever import retrieve_knowledge
from app.services.validation.business_rules import compute_customer_visible_auto_decision


def _enum_val(val: Any) -> Any:
    return val.value if hasattr(val, "value") else val


def _record_tracker(tracker: Optional[dict[str, list[str]]], tool_name: str, sources: list[str]) -> None:
    if tracker is None:
        return
    tools_used = tracker.setdefault("tools_used", [])
    if tool_name not in tools_used:
        tools_used.append(tool_name)
    tracked_sources = tracker.setdefault("sources", [])
    for src in sources:
        if src and src not in tracked_sources:
            tracked_sources.append(src)


def build_customer_tools(
    db: Session,
    current_user: User,
    embeddings: Optional[Any] = None,
    tracker: Optional[dict[str, list[str]]] = None,
) -> list:
    """Build LangChain tools strictly scoped to the authenticated customer."""
    customer_id = current_user.id

    @tool
    def search_knowledge_base(query: str, category: Optional[str] = None) -> str:
        """Search NileOps bank policies, products (accounts, cards, KYC), document rules, fees, SLAs, and FAQs.

        Args:
            query: Search query in Arabic or English describing the banking topic.
            category: Optional filter ('products', 'policies', 'procedures', 'tariffs', 'support', 'faq').
        """
        results = retrieve_knowledge(
            db=db,
            query=query,
            category=category,
            embeddings=embeddings,
        )
        source_files = [r["source_file"] for r in results]
        _record_tracker(tracker, "search_knowledge_base", source_files)
        if not results:
            return json.dumps({"results": [], "message": "لم يتم العثور على معلومات مطابقة في قاعدة المعرفة."}, ensure_ascii=False)
        return json.dumps({"results": results}, ensure_ascii=False)

    @tool
    def list_my_requests(
        request_type: Optional[str] = None,
        status: Optional[str] = None,
    ) -> str:
        """List all banking requests submitted by the authenticated customer.

        Args:
            request_type: Optional filter ('account_opening', 'card_issuance', 'kyc_update').
            status: Optional filter ('pending_upload', 'processing', 'pending_correction', 'pending_review', 'approved', 'rejected').
        """
        query = db.query(Request).filter(Request.customer_id == customer_id)
        if request_type and request_type.strip():
            query = query.filter(Request.request_type == request_type.strip().lower())
        if status and status.strip():
            query = query.filter(Request.status == status.strip().lower())

        rows = query.order_by(Request.created_at.desc()).all()
        _record_tracker(tracker, "list_my_requests", ["db:requests"])

        items = [
            {
                "id": str(req.id),
                "request_type": _enum_val(req.request_type),
                "sub_type": req.sub_type,
                "status": _enum_val(req.status),
                "auto_decision": _enum_val(vis_decision) if (vis_decision := compute_customer_visible_auto_decision(req)) else None,
                "rejection_reason": req.rejection_reason,
                "created_at": req.created_at.isoformat() if req.created_at else None,
                "updated_at": req.updated_at.isoformat() if req.updated_at else None,
            }
            for req in rows
        ]
        return json.dumps({"count": len(items), "requests": items}, ensure_ascii=False)

    @tool
    def get_request_details(request_id: str) -> str:
        """Get full details for one of the customer's own requests including validation results, rejection reason, and missing documents.

        Args:
            request_id: UUID of the customer's request.
        """
        try:
            req_uuid = uuid.UUID(str(request_id).strip())
        except (ValueError, TypeError):
            _record_tracker(tracker, "get_request_details", ["db:requests"])
            return json.dumps({"error": "معرّف الطلب غير صالح (Invalid request_id UUID)."}, ensure_ascii=False)

        req = (
            db.query(Request)
            .filter(Request.id == req_uuid, Request.customer_id == customer_id)
            .first()
        )
        _record_tracker(
            tracker,
            "get_request_details",
            ["db:requests", "db:validation_results", "db:documents"],
        )
        if not req:
            return json.dumps({"error": "الطلب غير موجود أو لا يخص حسابك."}, ensure_ascii=False)

        uploaded_docs = [
            {
                "document_type": _enum_val(doc.document_type),
                "ocr_completed": bool(doc.ocr_completed),
            }
            for doc in (req.documents or [])
        ]
        uploaded_types = {str(d["document_type"]).lower() for d in uploaded_docs}
        required_types = [str(_enum_val(dt)).lower() for dt in (req.required_documents or [])]
        missing_docs = [dt for dt in required_types if dt not in uploaded_types]

        validations = [
            {
                "rule_name": vr.rule_name,
                "passed": bool(vr.passed),
                "details": vr.details,
                "user_corrected": bool(vr.user_corrected),
            }
            for vr in (req.validation_results or [])
        ]

        vis_decision = compute_customer_visible_auto_decision(req)
        payload = {
            "id": str(req.id),
            "request_type": _enum_val(req.request_type),
            "sub_type": req.sub_type,
            "status": _enum_val(req.status),
            "auto_decision": _enum_val(vis_decision) if vis_decision else None,
            "rejection_reason": req.rejection_reason,
            "required_documents": required_types,
            "uploaded_documents": uploaded_docs,
            "missing_documents": missing_docs,
            "validation_results": validations,
            "created_at": req.created_at.isoformat() if req.created_at else None,
            "updated_at": req.updated_at.isoformat() if req.updated_at else None,
        }
        return json.dumps(payload, ensure_ascii=False)

    @tool
    def get_my_bank_accounts() -> str:
        """List all bank accounts belonging to the authenticated customer."""
        accounts = (
            db.query(BankAccount)
            .filter(BankAccount.user_id == customer_id)
            .order_by(BankAccount.created_at.desc())
            .all()
        )
        _record_tracker(tracker, "get_my_bank_accounts", ["db:bank_accounts"])
        items = [
            {
                "id": str(acc.id),
                "account_number": acc.account_number,
                "account_type": acc.account_type,
                "holder_name": acc.holder_name,
                "status": acc.status,
                "created_at": acc.created_at.isoformat() if acc.created_at else None,
            }
            for acc in accounts
        ]
        return json.dumps({"count": len(items), "accounts": items}, ensure_ascii=False)

    return [
        search_knowledge_base,
        list_my_requests,
        get_request_details,
        get_my_bank_accounts,
    ]
