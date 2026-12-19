from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from langchain_ollama import ChatOllama

from app.models.enums import AutoDecision, DocumentType, RequestType
from app.models.validation_result import ValidationResult
from app.services.llm.factory import get_verifier_llm, get_verifier_model_name
from app.services.request_types import get_handler
from app.services.validation.business_rules import (
    compute_auto_decision,
    compute_customer_visible_auto_decision,
)
from app.services.validation.helpers import normalize_arabic


def test_get_verifier_llm_defaults_to_ocr_settings():
    with patch("app.services.llm.factory.settings") as mock_settings:
        mock_settings.VERIFIER_PROVIDER = ""
        mock_settings.VERIFIER_MODEL = ""
        mock_settings.VERIFIER_BASE_URL = ""
        mock_settings.OCR_PROVIDER = "ollama"
        mock_settings.OCR_MODEL = "qwen4-vlm:latest"
        mock_settings.OCR_BASE_URL = ""
        mock_settings.OLLAMA_BASE_URL = "http://localhost:11434"
        mock_settings.LLM_TIMEOUT_SECONDS = 120

        assert get_verifier_model_name() == "ollama:qwen4-vlm:latest"
        llm = get_verifier_llm()
        assert isinstance(llm, ChatOllama)
        assert llm.model == "qwen4-vlm:latest"
        assert llm.temperature == 0.0


def test_get_verifier_llm_explicit_override():
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.VERIFIER_PROVIDER = "openai"
            mock_settings.VERIFIER_MODEL = "qwen4-vl-max"
            mock_settings.VERIFIER_BASE_URL = "https://vlm.example.com/v1"
            mock_settings.OCR_PROVIDER = "ollama"
            mock_settings.OCR_MODEL = "qwen3.5:4b"
            mock_settings.OCR_BASE_URL = ""
            mock_settings.OPENAI_API_KEY = "sk-vlm"
            mock_settings.OPENAI_BASE_URL = ""

            assert get_verifier_model_name() == "openai:qwen4-vl-max"
            llm = get_verifier_llm()
            mock_chat_openai_cls.assert_called_once_with(
                model="qwen4-vl-max",
                api_key="sk-vlm",
                base_url="https://vlm.example.com/v1",
                temperature=0.0,
            )
            assert llm == mock_chat_openai_cls.return_value


def test_get_verifier_llm_uses_verifier_api_key_over_ocr_and_openai_keys():
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.VERIFIER_PROVIDER = "openai"
            mock_settings.VERIFIER_MODEL = "qwen4-vl-max"
            mock_settings.VERIFIER_BASE_URL = "https://vlm.example.com/v1"
            mock_settings.VERIFIER_API_KEY = "sk-verifier-only"
            mock_settings.OCR_PROVIDER = "openai"
            mock_settings.OCR_MODEL = "ocr-model"
            mock_settings.OCR_BASE_URL = "https://ocr.example.com/v1"
            mock_settings.OCR_API_KEY = "sk-ocr"
            mock_settings.OPENAI_API_KEY = "sk-shared"
            mock_settings.OPENAI_BASE_URL = ""

            get_verifier_llm()
            mock_chat_openai_cls.assert_called_once_with(
                model="qwen4-vl-max",
                api_key="sk-verifier-only",
                base_url="https://vlm.example.com/v1",
                temperature=0.0,
            )


def test_get_verifier_llm_inherits_ocr_api_key_when_verifier_settings_empty():
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.VERIFIER_PROVIDER = ""
            mock_settings.VERIFIER_MODEL = ""
            mock_settings.VERIFIER_BASE_URL = ""
            mock_settings.VERIFIER_API_KEY = ""
            mock_settings.OCR_PROVIDER = "openai"
            mock_settings.OCR_MODEL = "ocr-vlm"
            mock_settings.OCR_BASE_URL = "https://ocr.example.com/v1"
            mock_settings.OCR_API_KEY = "sk-ocr"
            mock_settings.OPENAI_API_KEY = "sk-shared"
            mock_settings.OPENAI_BASE_URL = ""

            get_verifier_llm()
            mock_chat_openai_cls.assert_called_once_with(
                model="ocr-vlm",
                api_key="sk-ocr",
                base_url="https://ocr.example.com/v1",
                temperature=0.0,
            )


def test_get_verifier_llm_does_not_leak_ocr_api_key_when_base_url_overridden():
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.VERIFIER_PROVIDER = ""
            mock_settings.VERIFIER_MODEL = "vlm-other"
            mock_settings.VERIFIER_BASE_URL = "https://other-provider.example.com/v1"
            mock_settings.VERIFIER_API_KEY = ""
            mock_settings.OCR_PROVIDER = "openai"
            mock_settings.OCR_MODEL = "ocr-vlm"
            mock_settings.OCR_BASE_URL = "https://ocr.example.com/v1"
            mock_settings.OCR_API_KEY = "sk-ocr"
            mock_settings.OPENAI_API_KEY = "sk-shared"
            mock_settings.OPENAI_BASE_URL = ""

            get_verifier_llm()
            mock_chat_openai_cls.assert_called_once_with(
                model="vlm-other",
                api_key="sk-shared",
                base_url="https://other-provider.example.com/v1",
                temperature=0.0,
            )


def test_normalize_arabic_handles_diacritics_alef_teh_alef_maqsura_and_digits():
    raw = "  أَحْمَدُ   إِبْرَاهِيم  مُصْطَفَى  ١٢٣  "
    assert normalize_arabic(raw) == "احمد ابراهيم مصطفي 123"
    assert normalize_arabic("شركة النيل ش.م.م.") == "شركه النيل ش.م.م."


def test_handlers_expose_agent_verified_documents():
    acc_handler = get_handler(RequestType.ACCOUNT_OPENING)
    assert acc_handler.requires_agent_verification(DocumentType.PROOF_OF_INCOME) is True
    assert acc_handler.requires_agent_verification(DocumentType.NATIONAL_ID_FRONT) is False
    assert acc_handler.has_agent_verified_documents("individual") is True
    assert acc_handler.has_agent_verified_documents("youth") is False
    assert acc_handler.has_agent_verified_documents("minor") is False

    card_handler = get_handler(RequestType.CARD_ISSUANCE)
    assert card_handler.requires_agent_verification(DocumentType.PROOF_OF_INCOME) is True
    assert card_handler.requires_agent_verification(DocumentType.GUARANTEE_PROOF) is True
    assert card_handler.has_agent_verified_documents("credit") is True
    assert card_handler.has_agent_verified_documents("debit") is False
    assert card_handler.has_agent_verified_documents("prepaid") is False

    kyc_handler = get_handler(RequestType.KYC_UPDATE)
    assert kyc_handler.requires_agent_verification(DocumentType.PROOF_OF_INCOME) is True
    assert kyc_handler.has_agent_verified_documents("full_kyc") is True
    assert kyc_handler.has_agent_verified_documents("id_renewal") is False
    assert kyc_handler.has_agent_verified_documents("address_update") is False


def test_compute_auto_decision_respects_agent_verifications():
    pass_validations = [
        ValidationResult(rule_name="id_expiry", passed=True),
        ValidationResult(rule_name="age_check", passed=True),
    ]

    # Individual account with no verifications yet -> NEVER auto_approved
    assert (
        compute_auto_decision(
            pass_validations,
            request_type=RequestType.ACCOUNT_OPENING,
            document_verifications=[],
            sub_type="individual",
        )
        is None
    )

    # Youth account (no agent-verified docs) -> auto_approved
    assert (
        compute_auto_decision(
            pass_validations,
            request_type=RequestType.ACCOUNT_OPENING,
            document_verifications=[],
            sub_type="youth",
        )
        == AutoDecision.AUTO_APPROVED
    )

    # Pending verification -> None
    pending_dv = SimpleNamespace(
        status="pending",
        verdict=None,
        document=SimpleNamespace(document_type=DocumentType.PROOF_OF_INCOME),
    )
    assert (
        compute_auto_decision(
            pass_validations,
            request_type=RequestType.ACCOUNT_OPENING,
            document_verifications=[pending_dv],
            sub_type="individual",
        )
        is None
    )

    # Completed & accepted -> auto_approved
    accepted_dv = SimpleNamespace(
        status="completed",
        verdict="accepted",
        document=SimpleNamespace(document_type=DocumentType.PROOF_OF_INCOME),
    )
    assert (
        compute_auto_decision(
            pass_validations,
            request_type=RequestType.ACCOUNT_OPENING,
            document_verifications=[accepted_dv],
            sub_type="individual",
        )
        == AutoDecision.AUTO_APPROVED
    )

    # Rejected verification -> auto_rejected
    rejected_dv = SimpleNamespace(
        status="completed",
        verdict="rejected",
        document=SimpleNamespace(document_type=DocumentType.GUARANTEE_PROOF),
    )
    assert (
        compute_auto_decision(
            [ValidationResult(rule_name="id_expiry", passed=True)],
            request_type=RequestType.CARD_ISSUANCE,
            document_verifications=[accepted_dv, rejected_dv],
            sub_type="credit",
        )
        == AutoDecision.AUTO_REJECTED
    )

    # Failed verification -> None (manual review)
    failed_dv = SimpleNamespace(
        status="failed",
        verdict=None,
        document=SimpleNamespace(document_type=DocumentType.PROOF_OF_INCOME),
    )
    assert (
        compute_auto_decision(
            pass_validations,
            request_type=RequestType.ACCOUNT_OPENING,
            document_verifications=[failed_dv],
            sub_type="individual",
        )
        is None
    )


def test_compute_customer_visible_auto_decision_isolation():
    # Individual request rejected by AI agent only -> customer sees None
    req_ai_rejected = SimpleNamespace(
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        auto_decision=AutoDecision.AUTO_REJECTED,
        validation_results=[
            ValidationResult(rule_name="id_expiry", passed=True),
            ValidationResult(rule_name="age_check", passed=True),
        ],
    )
    assert compute_customer_visible_auto_decision(req_ai_rejected) is None

    # Individual request approved by AI agent -> customer still sees None (never auto_approved banner)
    req_ai_approved = SimpleNamespace(
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        auto_decision=AutoDecision.AUTO_APPROVED,
        validation_results=[
            ValidationResult(rule_name="id_expiry", passed=True),
            ValidationResult(rule_name="age_check", passed=True),
        ],
    )
    assert compute_customer_visible_auto_decision(req_ai_approved) is None

    # Individual request with standard auto_reject failure (expired ID) -> customer sees AUTO_REJECTED
    req_std_rejected = SimpleNamespace(
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        auto_decision=AutoDecision.AUTO_REJECTED,
        validation_results=[
            ValidationResult(rule_name="id_expiry", passed=False),
            ValidationResult(rule_name="age_check", passed=True),
        ],
    )
    assert compute_customer_visible_auto_decision(req_std_rejected) == AutoDecision.AUTO_REJECTED

    # Youth account without agent_verified_documents -> unchanged
    req_youth = SimpleNamespace(
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="youth",
        auto_decision=AutoDecision.AUTO_APPROVED,
        validation_results=[ValidationResult(rule_name="id_expiry", passed=True)],
    )
    assert compute_customer_visible_auto_decision(req_youth) == AutoDecision.AUTO_APPROVED
