from typing import Dict, List, Optional, Set, Union

from sqlalchemy.orm import Session

from app.models.bank_account import BankAccount
from app.models.document import Document
from app.models.enums import CardType, DocumentType, RequestType
from app.models.request import Request
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.services.request_types.base import RequestTypeHandler
from app.services.validation.helpers import (
    index_documents_by_type,
    validate_bank_account_match,
    validate_id_expiry,
)

CARD_REQUIRED_DOCUMENTS: Dict[CardType, List[DocumentType]] = {
    CardType.PREPAID: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
    ],
    CardType.DEBIT: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
    ],
    CardType.CREDIT: [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
        DocumentType.PROOF_OF_INCOME,
        DocumentType.GUARANTEE_PROOF,
    ],
}

CARD_OCR_DOCUMENTS: Set[DocumentType] = {
    DocumentType.NATIONAL_ID_FRONT,
    DocumentType.NATIONAL_ID_BACK,
    DocumentType.PROOF_OF_RESIDENCE,
}

DEBIT_ACCOUNT_REQUIRED_MSG = (
    "يجب أن يكون لديك حساب بنكي مفعل أولاً للتقديم على بطاقة الخصم المباشر. "
    "يرجى تقديم طلب فتح حساب وانتظار موافقة البنك عليه."
)


class CardIssuanceHandler(RequestTypeHandler):
    """Request type handler for Bank Card Issuance (prepaid, debit, credit)."""

    request_type = RequestType.CARD_ISSUANCE
    sub_types = {CardType.PREPAID.value, CardType.DEBIT.value, CardType.CREDIT.value}
    ocr_documents = CARD_OCR_DOCUMENTS
    agent_verified_documents = {DocumentType.PROOF_OF_INCOME, DocumentType.GUARANTEE_PROOF}
    auto_reject_rules = {"id_expiry", "bank_account_check"}
    non_editable_fields = {"expiry_date"}

    def get_required_documents(self, sub_type: Union[CardType, str]) -> List[DocumentType]:
        if isinstance(sub_type, str):
            try:
                sub_type = CardType(sub_type.strip().lower())
            except ValueError:
                return []
        return CARD_REQUIRED_DOCUMENTS.get(sub_type, [])

    def check_prerequisites(
        self,
        user: User,
        sub_type: str,
        db: Session,
    ) -> Optional[str]:
        """Debit card requests require an active bank account for the customer."""
        if sub_type.strip().lower() == CardType.DEBIT.value:
            active_account = (
                db.query(BankAccount)
                .filter(
                    BankAccount.user_id == user.id,
                    BankAccount.status == "active",
                )
                .first()
            )
            if not active_account:
                return DEBIT_ACCOUNT_REQUIRED_MSG
        return None

    def validate(
        self,
        request: Request,
        documents: List[Document],
    ) -> List[ValidationResult]:
        docs_by_type = index_documents_by_type(documents)
        sub_type = (
            request.sub_type.value
            if hasattr(request.sub_type, "value")
            else str(request.sub_type)
        ).lower()
        results: List[ValidationResult] = []

        # 1. ID Expiry Check (applies to all card types)
        back_doc = docs_by_type.get(DocumentType.NATIONAL_ID_BACK.value.lower())
        results.append(validate_id_expiry(request.id, back_doc))

        # 2. Active Bank Account & National ID Match Check (debit cards only)
        if sub_type == CardType.DEBIT.value:
            results.append(validate_bank_account_match(request, docs_by_type))

        return results
