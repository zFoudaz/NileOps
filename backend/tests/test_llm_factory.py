import pytest
from unittest.mock import patch, MagicMock
from langchain_ollama import ChatOllama, OllamaEmbeddings

from app.config import settings
from app.services.llm.factory import (
    create_chat_model,
    create_embeddings,
    get_chat_llm,
    get_embeddings,
    get_llm,
    get_ocr_llm,
    get_parser_llm,
)


def test_create_chat_model_ollama_default():
    """Verify create_chat_model returns ChatOllama with default base_url, timeout, and specified model."""
    llm = create_chat_model("ollama", "qwen3.5:4b")
    assert isinstance(llm, ChatOllama)
    assert llm.model == "qwen3.5:4b"
    assert llm.base_url == settings.OLLAMA_BASE_URL
    assert llm.client_kwargs.get("timeout") == settings.LLM_TIMEOUT_SECONDS


def test_create_chat_model_ollama_custom_kwargs():
    """Verify kwargs like base_url and temperature are forwarded."""
    custom_url = "http://remote-ollama:11434"
    llm = create_chat_model("ollama", "custom-model", base_url=custom_url, temperature=0.2)
    assert isinstance(llm, ChatOllama)
    assert llm.model == "custom-model"
    assert llm.base_url == custom_url
    assert llm.temperature == 0.2


def test_get_llm_alias():
    """Verify get_llm acts as an alias to create_chat_model."""
    llm = get_llm("ollama", "qwen3.5:4b")
    assert isinstance(llm, ChatOllama)
    assert llm.model == "qwen3.5:4b"


def test_get_ocr_llm_uses_settings():
    """Verify get_ocr_llm uses OCR_PROVIDER and OCR_MODEL from settings."""
    with patch("app.services.llm.factory.settings") as mock_settings:
        mock_settings.OCR_PROVIDER = "ollama"
        mock_settings.OCR_MODEL = "ocr-vision-model"
        mock_settings.OLLAMA_BASE_URL = "http://localhost:11434"
        mock_settings.OCR_BASE_URL = ""

        llm = get_ocr_llm()
        assert isinstance(llm, ChatOllama)
        assert llm.model == "ocr-vision-model"


def test_get_parser_llm_uses_settings():
    """Verify get_parser_llm uses PARSER_PROVIDER and PARSER_MODEL from settings."""
    with patch("app.services.llm.factory.settings") as mock_settings:
        mock_settings.PARSER_PROVIDER = "ollama"
        mock_settings.PARSER_MODEL = "parser-text-model"
        mock_settings.OLLAMA_BASE_URL = "http://localhost:11434"
        mock_settings.PARSER_BASE_URL = ""

        llm = get_parser_llm()
        assert isinstance(llm, ChatOllama)
        assert llm.model == "parser-text-model"


def test_unsupported_provider_raises_value_error():
    """Verify passing an unsupported provider raises ValueError."""
    with pytest.raises(ValueError, match="Unsupported LLM provider: unknown"):
        create_chat_model("unknown", "some-model")


def test_openai_provider_mocked():
    """Verify openai provider instantiates ChatOpenAI dynamically."""
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings.OPENAI_BASE_URL", ""):
            llm = create_chat_model("openai", "gpt-4o", api_key="sk-test", temperature=0.1)
            mock_chat_openai_cls.assert_called_once_with(model="gpt-4o", api_key="sk-test", temperature=0.1)
            assert llm == mock_chat_openai_cls.return_value


def test_openai_provider_custom_base_url():
    """Verify openai provider forwards custom base_url."""
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        llm = create_chat_model(
            "openai",
            "custom-model",
            api_key="sk-custom",
            base_url="https://api.groq.com/openai/v1",
        )
        mock_chat_openai_cls.assert_called_once_with(
            model="custom-model",
            api_key="sk-custom",
            base_url="https://api.groq.com/openai/v1",
        )
        assert llm == mock_chat_openai_cls.return_value


def test_role_llms_use_dedicated_api_keys_independently():
    """Verify get_ocr_llm, get_parser_llm, and get_chat_llm each pass their own API key and base_url."""
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "sk-shared-fallback"
            mock_settings.OPENAI_BASE_URL = ""

            mock_settings.OCR_PROVIDER = "openai"
            mock_settings.OCR_MODEL = "ocr-vlm"
            mock_settings.OCR_BASE_URL = "https://ocr.example.com/v1"
            mock_settings.OCR_API_KEY = "sk-ocr"

            mock_settings.PARSER_PROVIDER = "openai"
            mock_settings.PARSER_MODEL = "parser-llm"
            mock_settings.PARSER_BASE_URL = "https://parser.example.com/v1"
            mock_settings.PARSER_API_KEY = "sk-parser"

            mock_settings.CHAT_PROVIDER = "openai"
            mock_settings.CHAT_MODEL = "chat-llm"
            mock_settings.CHAT_BASE_URL = "https://chat.example.com/v1"
            mock_settings.CHAT_API_KEY = "sk-chat"

            get_ocr_llm()
            get_parser_llm()
            get_chat_llm()

            assert mock_chat_openai_cls.call_count == 3
            mock_chat_openai_cls.assert_any_call(
                model="ocr-vlm",
                api_key="sk-ocr",
                base_url="https://ocr.example.com/v1",
            )
            mock_chat_openai_cls.assert_any_call(
                model="parser-llm",
                api_key="sk-parser",
                base_url="https://parser.example.com/v1",
            )
            mock_chat_openai_cls.assert_any_call(
                model="chat-llm",
                api_key="sk-chat",
                base_url="https://chat.example.com/v1",
                temperature=0.2,
            )


def test_role_llm_falls_back_to_openai_api_key_when_dedicated_key_empty():
    """Verify role helpers fall back to OPENAI_API_KEY when their dedicated *_API_KEY is empty."""
    mock_chat_openai_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(ChatOpenAI=mock_chat_openai_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.PARSER_PROVIDER = "openai"
            mock_settings.PARSER_MODEL = "parser-llm"
            mock_settings.PARSER_BASE_URL = "https://parser.example.com/v1"
            mock_settings.PARSER_API_KEY = ""
            mock_settings.OPENAI_API_KEY = "sk-shared-fallback"
            mock_settings.OPENAI_BASE_URL = ""

            get_parser_llm()
            mock_chat_openai_cls.assert_called_once_with(
                model="parser-llm",
                api_key="sk-shared-fallback",
                base_url="https://parser.example.com/v1",
            )


def test_ollama_provider_ignores_configured_api_key():
    """Verify setting OCR_API_KEY does not leak api_key into ChatOllama when provider is ollama."""
    with patch("app.services.llm.factory.settings") as mock_settings:
        mock_settings.OCR_PROVIDER = "ollama"
        mock_settings.OCR_MODEL = "qwen3.5:4b"
        mock_settings.OCR_BASE_URL = ""
        mock_settings.OCR_API_KEY = "sk-unused"
        mock_settings.OLLAMA_BASE_URL = "http://localhost:11434"
        mock_settings.LLM_TIMEOUT_SECONDS = 120

        llm = get_ocr_llm()
        assert isinstance(llm, ChatOllama)
        assert llm.model == "qwen3.5:4b"
        assert llm.base_url == "http://localhost:11434"


def test_get_embeddings_ollama_default_ignores_api_key():
    """Verify get_embeddings returns OllamaEmbeddings with num_ctx=2048 and ignores EMBEDDING_API_KEY."""
    with patch("app.services.llm.factory.settings") as mock_settings:
        mock_settings.EMBEDDING_PROVIDER = "ollama"
        mock_settings.EMBEDDING_MODEL = "qwen3-embedding:0.6b"
        mock_settings.EMBEDDING_BASE_URL = ""
        mock_settings.EMBEDDING_API_KEY = "sk-unused"
        mock_settings.OLLAMA_BASE_URL = "http://localhost:11434"

        embedder = get_embeddings()
        assert isinstance(embedder, OllamaEmbeddings)
        assert embedder.model == "qwen3-embedding:0.6b"
        assert embedder.base_url == "http://localhost:11434"
        assert embedder.num_ctx == 2048


def test_get_embeddings_openai_provider_dedicated_config():
    """Verify OpenAI-compatible embeddings pass dedicated key/base_url and disable ctx length tokenization."""
    mock_openai_emb_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(OpenAIEmbeddings=mock_openai_emb_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.EMBEDDING_PROVIDER = "openai"
            mock_settings.EMBEDDING_MODEL = "@cf/qwen/qwen3-embedding-0.6b"
            mock_settings.EMBEDDING_BASE_URL = "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1"
            mock_settings.EMBEDDING_API_KEY = "cf-token"
            mock_settings.OPENAI_API_KEY = "sk-fallback"
            mock_settings.OPENAI_BASE_URL = "https://fallback.example.com/v1"

            embedder = get_embeddings()
            mock_openai_emb_cls.assert_called_once_with(
                model="@cf/qwen/qwen3-embedding-0.6b",
                api_key="cf-token",
                base_url="https://api.cloudflare.com/client/v4/accounts/acct/ai/v1",
                check_embedding_ctx_length=False,
            )
            assert embedder == mock_openai_emb_cls.return_value


def test_get_embeddings_openai_falls_back_to_shared_openai_settings():
    """Verify empty EMBEDDING_API_KEY and EMBEDDING_BASE_URL fall back to OPENAI_* settings."""
    mock_openai_emb_cls = MagicMock()
    with patch.dict("sys.modules", {"langchain_openai": MagicMock(OpenAIEmbeddings=mock_openai_emb_cls)}):
        with patch("app.services.llm.factory.settings") as mock_settings:
            mock_settings.EMBEDDING_PROVIDER = "openai"
            mock_settings.EMBEDDING_MODEL = "qwen/qwen3-embedding-8b"
            mock_settings.EMBEDDING_BASE_URL = ""
            mock_settings.EMBEDDING_API_KEY = ""
            mock_settings.OPENAI_API_KEY = "sk-shared"
            mock_settings.OPENAI_BASE_URL = "https://openrouter.ai/api/v1"

            get_embeddings()
            mock_openai_emb_cls.assert_called_once_with(
                model="qwen/qwen3-embedding-8b",
                api_key="sk-shared",
                base_url="https://openrouter.ai/api/v1",
                check_embedding_ctx_length=False,
            )


def test_create_embeddings_unsupported_provider_raises():
    """Verify unsupported embedding provider raises ValueError."""
    with pytest.raises(ValueError, match="Unsupported embedding provider: unknown"):
        create_embeddings("unknown", "some-model")
