import pytest
from pydantic import ValidationError

from app.models.enums import AutoDecision, DocumentType, RequestType
from app.models.validation_result import ValidationResult
from app.schemas.request import RequestCreate
from app.services.request_types import (
    AccountOpeningHandler,
    KycUpdateHandler,
    RequestTypeHandler,
    get_handler,
    list_handlers,
    register_handler,
)
from app.services.request_types.registry import _REGISTRY
from app.services.validation.business_rules import compute_auto_decision


def test_account_opening_handler_registered():
    handler = get_handler(RequestType.ACCOUNT_OPENING)
    assert isinstance(handler, AccountOpeningHandler)
    assert handler in list_handlers()
    assert handler.is_valid_sub_type("individual") is True
    assert handler.is_valid_sub_type("YOUTH") is True
    assert handler.is_valid_sub_type("minor") is True
    assert handler.is_valid_sub_type("credit_card") is False
    assert handler.requires_ocr(DocumentType.NATIONAL_ID_FRONT) is True
    assert handler.requires_ocr(DocumentType.PROOF_OF_INCOME) is False
    assert "expiry_date" in handler.non_editable_fields


def test_get_handler_unknown_raises():
    with pytest.raises(ValueError, match="Unsupported request type"):
        get_handler("non_existent_type")


def test_request_create_validates_sub_type_via_handler():
    req = RequestCreate(request_type=RequestType.ACCOUNT_OPENING, sub_type="  Individual ")
    assert req.sub_type == "individual"

    with pytest.raises(ValidationError):
        RequestCreate(request_type=RequestType.ACCOUNT_OPENING, sub_type="invalid_sub_type")


def test_kyc_update_handler_registered():
    handler = get_handler(RequestType.KYC_UPDATE)
    assert isinstance(handler, KycUpdateHandler)
    assert handler in list_handlers()
    assert handler.is_valid_sub_type("id_renewal") is True
    assert handler.is_valid_sub_type("address_update") is True
    assert handler.is_valid_sub_type("full_kyc") is True
    assert handler.is_valid_sub_type("unknown") is False
    assert handler.get_required_documents("id_renewal") == [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
    ]
    assert handler.get_required_documents("address_update") == [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
    ]
    assert handler.get_required_documents("full_kyc") == [
        DocumentType.NATIONAL_ID_FRONT,
        DocumentType.NATIONAL_ID_BACK,
        DocumentType.PROOF_OF_RESIDENCE,
        DocumentType.PROOF_OF_INCOME,
    ]
    assert handler.requires_ocr(DocumentType.NATIONAL_ID_FRONT) is True
    assert handler.requires_ocr(DocumentType.NATIONAL_ID_BACK) is True
    assert handler.requires_ocr(DocumentType.PROOF_OF_RESIDENCE) is True
    assert handler.requires_ocr(DocumentType.PROOF_OF_INCOME) is False
    assert "expiry_date" in handler.non_editable_fields


def test_custom_handler_registration_and_auto_decision():
    class DummyCustomHandler(RequestTypeHandler):
        request_type = "dummy_custom_type"  # type: ignore[assignment]
        sub_types = {"address", "employment"}
        ocr_documents = {DocumentType.NATIONAL_ID_FRONT}
        auto_reject_rules = {"kyc_expiry"}
        non_editable_fields = {"expiry_date", "salary"}

        def get_required_documents(self, sub_type: str):
            if sub_type.lower() == "employment":
                return [DocumentType.NATIONAL_ID_FRONT, DocumentType.PROOF_OF_INCOME]
            return [DocumentType.NATIONAL_ID_FRONT]

        def validate(self, request, documents):
            return [
                ValidationResult(
                    request_id=request.id,
                    rule_name="kyc_expiry",
                    passed=False,
                    details={"reason": "expired"},
                )
            ]

    register_handler(DummyCustomHandler())
    try:
        handler = get_handler("dummy_custom_type")
        assert handler.is_valid_sub_type("employment") is True
        assert handler.get_required_documents("employment") == [
            DocumentType.NATIONAL_ID_FRONT,
            DocumentType.PROOF_OF_INCOME,
        ]
        assert handler.requires_ocr(DocumentType.NATIONAL_ID_FRONT) is True
        assert handler.requires_ocr(DocumentType.PROOF_OF_INCOME) is False

        failed_kyc = [ValidationResult(rule_name="kyc_expiry", passed=False)]
        assert compute_auto_decision(failed_kyc, request_type="dummy_custom_type") == AutoDecision.AUTO_REJECTED

        # Non-auto-reject rule failure returns None
        failed_other = [ValidationResult(rule_name="address_check", passed=False)]
        assert compute_auto_decision(failed_other, request_type="dummy_custom_type") is None

        # All passed returns AUTO_APPROVED
        passed_all = [ValidationResult(rule_name="kyc_expiry", passed=True)]
        assert compute_auto_decision(passed_all, request_type="dummy_custom_type") == AutoDecision.AUTO_APPROVED
    finally:
        _REGISTRY.pop("dummy_custom_type", None)
