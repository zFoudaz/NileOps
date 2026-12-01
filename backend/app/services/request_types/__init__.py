from app.services.request_types.account_opening import (
    AccountOpeningHandler,
    OCR_DOCUMENTS,
    REQUIRED_DOCUMENTS,
    get_required_documents,
)
from app.services.request_types.base import RequestTypeHandler
from app.services.request_types.card_issuance import (
    CARD_OCR_DOCUMENTS,
    CARD_REQUIRED_DOCUMENTS,
    CardIssuanceHandler,
)
from app.services.request_types.kyc_update import (
    KYC_OCR_DOCUMENTS,
    KYC_REQUIRED_DOCUMENTS,
    KycUpdateHandler,
)
from app.services.request_types.registry import (
    get_handler,
    list_handlers,
    register_handler,
)

__all__ = [
    "AccountOpeningHandler",
    "CARD_OCR_DOCUMENTS",
    "CARD_REQUIRED_DOCUMENTS",
    "CardIssuanceHandler",
    "KYC_OCR_DOCUMENTS",
    "KYC_REQUIRED_DOCUMENTS",
    "KycUpdateHandler",
    "OCR_DOCUMENTS",
    "REQUIRED_DOCUMENTS",
    "RequestTypeHandler",
    "get_handler",
    "get_required_documents",
    "list_handlers",
    "register_handler",
]
