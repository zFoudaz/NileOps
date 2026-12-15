from datetime import date, datetime
import re
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID

from app.models.document import Document
from app.models.enums import DocumentType
from app.models.validation_result import ValidationResult

if TYPE_CHECKING:
    from app.models.request import Request

ARABIC_INDIC_TO_ASCII = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_digits(value: str) -> str:
    """Convert Arabic-Indic digits to standard ASCII digits and strip whitespace."""
    return value.strip().translate(ARABIC_INDIC_TO_ASCII)


def normalize_arabic(text: str) -> str:
    """Normalize Arabic letters, diacritics, digits, casing, and whitespace for matching."""
    if not text:
        return ""
    cleaned = _ARABIC_DIACRITICS_RE.sub("", str(text)).translate(ARABIC_INDIC_TO_ASCII).lower()
    cleaned = re.sub(r"[أإآ]", "ا", cleaned)
    cleaned = cleaned.replace("ى", "ي").replace("ة", "ه")
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def parse_date(date_val: Any) -> Optional[date]:
    """Parse date from date, datetime, or various common date string formats."""
    if not date_val:
        return None
    if isinstance(date_val, datetime):
        return date_val.date()
    if isinstance(date_val, date):
        return date_val
    if isinstance(date_val, str):
        date_str = normalize_digits(date_val)
        formats = [
            "%Y-%m-%d",
            "%d/%m/%Y",
            "%Y/%m/%d",
            "%d-%m-%Y",
            "%m/%d/%Y",
            "%d.%m.%Y",
            "%Y.%m.%d",
        ]
        for fmt in formats:
            try:
                return datetime.strptime(date_str, fmt).date()
            except ValueError:
                continue
        try:
            return date.fromisoformat(date_str)
        except ValueError:
            pass
    return None


def compute_age(birth_date: date, as_of: Optional[date] = None) -> int:
    """Compute age in full years between birth_date and as_of date."""
    if as_of is None:
        as_of = date.today()
    return as_of.year - birth_date.year - ((as_of.month, as_of.day) < (birth_date.month, birth_date.day))


def get_doc_data(doc: Optional[Document]) -> dict[str, Any]:
    """Return merged extracted_data with corrected_data overrides."""
    if not doc:
        return {}
    merged: dict[str, Any] = {}
    if isinstance(doc.extracted_data, dict):
        merged.update(doc.extracted_data)
    if isinstance(doc.corrected_data, dict):
        merged.update(doc.corrected_data)
    return merged


def format_expiry_date(raw_expiry: Any) -> Optional[str]:
    """Normalize an extracted ID expiry date into ISO format when parseable."""
    if not raw_expiry:
        return None
    parsed = parse_date(raw_expiry)
    if parsed:
        return parsed.isoformat()
    cleaned = str(raw_expiry).strip()
    return cleaned or None


def index_documents_by_type(documents: list[Document]) -> dict[str, Document]:
    """Index a list of documents by their normalized lowercase document_type."""
    docs_by_type: dict[str, Document] = {}
    for d in documents:
        dtype = d.document_type.value if hasattr(d.document_type, "value") else str(d.document_type)
        docs_by_type[dtype.lower()] = d
    return docs_by_type


def validate_id_expiry(request_id: UUID, back_doc: Optional[Document]) -> ValidationResult:
    """Shared validation rule checking that a National ID back document is not expired."""
    if not back_doc:
        passed = False
        details: dict[str, Any] = {"error": "National ID back document not found"}
    else:
        back_data = get_doc_data(back_doc)
        raw_expiry = back_data.get("expiry_date")
        if not raw_expiry:
            passed = False
            details = {"error": "Missing expiry date in national ID back"}
        else:
            parsed_expiry = parse_date(raw_expiry)
            if not parsed_expiry:
                passed = False
                details = {
                    "error": f"Invalid date format for expiry_date: {raw_expiry}",
                    "expiry_date": str(raw_expiry),
                }
            else:
                today = date.today()
                if parsed_expiry < today:
                    passed = False
                    details = {
                        "expiry_date": parsed_expiry.isoformat(),
                        "reason": "ID is expired",
                        "today": today.isoformat(),
                    }
                else:
                    passed = True
                    details = {
                        "expiry_date": parsed_expiry.isoformat(),
                        "today": today.isoformat(),
                    }

    return ValidationResult(
        request_id=request_id,
        rule_name="id_expiry",
        passed=passed,
        details=details,
    )


def validate_bank_account_match(
    request: "Request",
    docs_by_type: dict[str, Document],
) -> ValidationResult:
    """Shared validation rule checking customer has an active account matching uploaded National ID."""
    active_accounts = [
        acc
        for acc in (request.customer.bank_accounts if request.customer else [])
        if acc.status == "active"
    ]
    if not active_accounts:
        return ValidationResult(
            request_id=request.id,
            rule_name="bank_account_check",
            passed=False,
            details={
                "reason": "No active bank account found for customer",
            },
        )

    front_doc = docs_by_type.get(DocumentType.NATIONAL_ID_FRONT.value.lower())
    front_data = get_doc_data(front_doc)
    raw_req_nid = front_data.get("national_id")
    req_nid = normalize_digits(str(raw_req_nid)) if raw_req_nid else ""

    accounts_with_nid = [a for a in active_accounts if a.national_id]
    if not accounts_with_nid:
        acc = active_accounts[0]
        return ValidationResult(
            request_id=request.id,
            rule_name="bank_account_check",
            passed=True,
            details={
                "account_number": acc.account_number,
                "account_type": acc.account_type,
            },
        )

    if not req_nid:
        return ValidationResult(
            request_id=request.id,
            rule_name="bank_account_check",
            passed=False,
            details={
                "reason": "National ID missing from front document to match bank account",
            },
        )

    matching_acc = next(
        (
            a
            for a in accounts_with_nid
            if normalize_digits(str(a.national_id)) == req_nid
        ),
        None,
    )
    if matching_acc:
        return ValidationResult(
            request_id=request.id,
            rule_name="bank_account_check",
            passed=True,
            details={
                "account_number": matching_acc.account_number,
                "account_type": matching_acc.account_type,
                "national_id": req_nid,
            },
        )

    return ValidationResult(
        request_id=request.id,
        rule_name="bank_account_check",
        passed=False,
        details={
            "request_national_id": req_nid,
            "account_national_ids": [
                normalize_digits(str(a.national_id))
                for a in accounts_with_nid
            ],
            "reason": "National ID does not match customer's active bank account",
        },
    )
