from typing import Any, Optional, Union

from app.models.enums import AutoDecision, RequestType
from app.models.request import Request
from app.models.validation_result import ValidationResult
from app.services.request_types import get_handler


def compute_auto_decision(
    validations: list[ValidationResult],
    request_type: Optional[Union[RequestType, str]] = None,
    document_verifications: Optional[list[Any]] = None,
    sub_type: Optional[str] = None,
) -> Optional[AutoDecision]:
    """Compute automated decision based on validation results and AI document verifications."""
    handler = get_handler(request_type or RequestType.ACCOUNT_OPENING)
    return handler.compute_auto_decision(
        validations,
        document_verifications=document_verifications,
        sub_type=sub_type,
    )


def compute_customer_visible_auto_decision(request: Request) -> Optional[AutoDecision]:
    """Compute customer-safe auto_decision without exposing employee-only AI rejections."""
    handler = get_handler(request.request_type or RequestType.ACCOUNT_OPENING)
    if handler.has_agent_verified_documents(request.sub_type):
        for validation in request.validation_results or []:
            if validation.rule_name in handler.auto_reject_rules and not validation.passed:
                return AutoDecision.AUTO_REJECTED
        return None
    return request.auto_decision
