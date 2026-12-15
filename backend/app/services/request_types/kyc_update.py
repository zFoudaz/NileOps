from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Union

from sqlalchemy.orm import Session

from app.models.bank_account import BankAccount
from app.models.document import Document
from app.models.enums import DocumentType, KycUpdateType, RequestType
from app.models.request import Request
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.services.request_types.base import RequestTypeHandler
from app.services.validation.helpers import (
    format_expiry_date,
    get_doc_data,
    index_documents_by_type,
    normalize_digits,
    validate_bank_account_match,
    validate_id_expiry,
)

KYC_REQUIRED_DOCUMENTS: Dict[KycUpdateType, List[DocumentType]] = {
    KycUpdateType.ID_RENEWAL: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
    ],
    KycUpdateType.ADDRESS_UPDATE: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
    ],
    KycUpdateType.FULL_KYC: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
        DocumentType.PROOF_OF_INCOME,
    ],
}

KYC_OCR_DOCUMENTS: Set[DocumentType] = {
    DocumentType.NATIONAL_ID_FRONT,
    DocumentType.NATIONAL_ID_BACK,
    DocumentType.PROOF_OF_RESIDENCE,
}

KYC_ACCOUNT_REQUIRED_MSG = (
    "يجب أن يكون لديك حساب بنكي مفعل أولاً لتقديم طلب تحديث البيانات (KYC). "
    "يرجى تقديم طلب فتح حساب وانتظار موافقة البنك عليه."
)


def _clean_text(value: object) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


class KycUpdateHandler(RequestTypeHandler):
    """Request type handler for KYC customer information updates."""

    request_type = RequestType.KYC_UPDATE
    sub_types = {
        KycUpdateType.ID_RENEWAL.value,
        KycUpdateType.ADDRESS_UPDATE.value,
        KycUpdateType.FULL_KYC.value,
    }
    ocr_documents = KYC_OCR_DOCUMENTS
    agent_verified_documents = {DocumentType.PROOF_OF_INCOME}
    auto_reject_rules = {"id_expiry", "bank_account_check"}
    non_editable_fields = {"expiry_date"}

    def get_required_documents(self, sub_type: Union[KycUpdateType, str]) -> List[DocumentType]:
        if isinstance(sub_type, str):
            try:
                sub_type = KycUpdateType(sub_type.strip().lower())
            except ValueError:
                return []
        return KYC_REQUIRED_DOCUMENTS.get(sub_type, [])

    def check_prerequisites(
        self,
        user: User,
        sub_type: str,
        db: Session,
    ) -> Optional[str]:
        """KYC update requests require at least one active bank account."""
        active_account = (
            db.query(BankAccount)
            .filter(
                BankAccount.user_id == user.id,
                BankAccount.status == "active",
            )
            .first()
        )
        if not active_account:
            return KYC_ACCOUNT_REQUIRED_MSG
        return None

    def validate(
        self,
        request: Request,
        documents: List[Document],
    ) -> List[ValidationResult]:
        docs_by_type = index_documents_by_type(documents)
        back_doc = docs_by_type.get(DocumentType.NATIONAL_ID_BACK.value.lower())
        return [
            validate_id_expiry(request.id, back_doc),
            validate_bank_account_match(request, docs_by_type),
        ]

    def on_approved(self, request: Request, db: Session) -> None:
        """Apply approved KYC document data to matching active BankAccount rows."""
        active_accounts = (
            db.query(BankAccount)
            .filter(
                BankAccount.user_id == request.customer_id,
                BankAccount.status == "active",
            )
            .all()
        )
        if not active_accounts:
            return

        docs_by_type = index_documents_by_type(list(request.documents or []))
        front_data = get_doc_data(docs_by_type.get(DocumentType.NATIONAL_ID_FRONT.value.lower()))
        back_data = get_doc_data(docs_by_type.get(DocumentType.NATIONAL_ID_BACK.value.lower()))
        residence_data = get_doc_data(
            docs_by_type.get(DocumentType.PROOF_OF_RESIDENCE.value.lower())
        )

        raw_nid = front_data.get("national_id")
        req_nid = normalize_digits(str(raw_nid)) if raw_nid else ""

        target_accounts = active_accounts
        if req_nid:
            matched = [
                acc
                for acc in active_accounts
                if not acc.national_id or normalize_digits(str(acc.national_id)) == req_nid
            ]
            if matched:
                target_accounts = matched

        sub_type = (
            request.sub_type.value
            if hasattr(request.sub_type, "value")
            else str(request.sub_type)
        ).lower()

        new_name = _clean_text(front_data.get("name"))
        if sub_type in (KycUpdateType.ADDRESS_UPDATE.value, KycUpdateType.FULL_KYC.value):
            new_address = _clean_text(residence_data.get("address")) or _clean_text(
                front_data.get("address")
            )
        else:
            new_address = _clean_text(front_data.get("address"))

        new_expiry = format_expiry_date(back_data.get("expiry_date"))
        new_job = _clean_text(back_data.get("job"))
        new_marital = _clean_text(back_data.get("marital_status"))
        now = datetime.now(timezone.utc)

        for account in target_accounts:
            if new_name:
                account.holder_name = new_name
            if new_address:
                account.address = new_address
            if new_expiry:
                account.id_expiry_date = new_expiry
            if new_job:
                account.job = new_job
            if new_marital:
                account.marital_status = new_marital
            if not account.national_id and req_nid:
                account.national_id = req_nid
            account.updated_at = now
