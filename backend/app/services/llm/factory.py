import logging
from typing import Any
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_ollama import ChatOllama, OllamaEmbeddings

from app.config import settings

logger = logging.getLogger(__name__)


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def create_chat_model(provider: str, model_name: str, **kwargs: Any) -> BaseChatModel:
    """
    Factory function to instantiate a LangChain BaseChatModel based on provider and model_name.

    Supported providers:
      - 'ollama': Uses ChatOllama with configured base_url.
      - 'openai': Dynamically loads ChatOpenAI from langchain_openai.
    """
    provider_clean = (provider or "").strip().lower()

    if provider_clean == "ollama":
        kwargs.pop("api_key", None)
        base_url = _clean_str(kwargs.pop("base_url", None)) or settings.OLLAMA_BASE_URL
        client_kwargs = dict(kwargs.pop("client_kwargs", None) or {})
        default_timeout = getattr(settings, "LLM_TIMEOUT_SECONDS", None)
        if "timeout" not in client_kwargs and isinstance(default_timeout, (int, float)) and default_timeout > 0:
            client_kwargs["timeout"] = default_timeout
        return ChatOllama(
            base_url=base_url,
            model=model_name,
            reasoning=False,
            client_kwargs=client_kwargs,
            **kwargs,
        )
    elif provider_clean == "openai":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as exc:
            raise ImportError(
                "OpenAI provider requested but `langchain-openai` is not installed. "
                "Install it using `pip install langchain-openai`."
            ) from exc
        api_key = _clean_str(kwargs.pop("api_key", None)) or _clean_str(getattr(settings, "OPENAI_API_KEY", None)) or None
        base_url = _clean_str(kwargs.pop("base_url", None)) or _clean_str(getattr(settings, "OPENAI_BASE_URL", None)) or None

        init_kwargs = dict(kwargs)
        if api_key:
            init_kwargs["api_key"] = api_key
        if base_url:
            init_kwargs["base_url"] = base_url

        return ChatOpenAI(model=model_name, **init_kwargs)
    else:
        raise ValueError(f"Unsupported LLM provider: {provider}")


get_llm = create_chat_model


def _apply_role_overrides(role_prefix: str, kwargs: dict[str, Any]) -> None:
    base_url = _clean_str(kwargs.pop("base_url", None)) or _clean_str(
        getattr(settings, f"{role_prefix}_BASE_URL", None)
    )
    if base_url:
        kwargs["base_url"] = base_url

    api_key = _clean_str(kwargs.pop("api_key", None)) or _clean_str(
        getattr(settings, f"{role_prefix}_API_KEY", None)
    )
    if api_key:
        kwargs["api_key"] = api_key


def get_ocr_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for OCR processing."""
    _apply_role_overrides("OCR", kwargs)
    return create_chat_model(settings.OCR_PROVIDER, settings.OCR_MODEL, **kwargs)


def get_parser_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for document parsing."""
    _apply_role_overrides("PARSER", kwargs)
    return create_chat_model(settings.PARSER_PROVIDER, settings.PARSER_MODEL, **kwargs)


def get_chat_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for the customer Agentic RAG assistant."""
    _apply_role_overrides("CHAT", kwargs)
    kwargs.setdefault("temperature", 0.2)
    return create_chat_model(settings.CHAT_PROVIDER, settings.CHAT_MODEL, **kwargs)


def _resolve_verifier_config() -> tuple[str, str, str, str]:
    explicit_provider = _clean_str(getattr(settings, "VERIFIER_PROVIDER", ""))
    explicit_base_url = _clean_str(getattr(settings, "VERIFIER_BASE_URL", ""))
    explicit_api_key = _clean_str(getattr(settings, "VERIFIER_API_KEY", ""))

    provider = explicit_provider or settings.OCR_PROVIDER
    model = _clean_str(getattr(settings, "VERIFIER_MODEL", "")) or settings.OCR_MODEL
    base_url = explicit_base_url or _clean_str(getattr(settings, "OCR_BASE_URL", ""))

    inherits_ocr_endpoint = (
        not explicit_base_url
        and (
            not explicit_provider
            or explicit_provider.lower() == (settings.OCR_PROVIDER or "").strip().lower()
        )
    )
    api_key = explicit_api_key or (_clean_str(getattr(settings, "OCR_API_KEY", "")) if inherits_ocr_endpoint else "")
    return provider, model, base_url, api_key


def get_verifier_model_name() -> str:
    """Return '<provider>:<model>' identifier for the active document verification VLM."""
    provider, model, _, _ = _resolve_verifier_config()
    return f"{provider}:{model}"


def get_verifier_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the VLM configured for document verification (defaults to OCR VLM)."""
    provider, model, default_base_url, default_api_key = _resolve_verifier_config()
    base_url = _clean_str(kwargs.pop("base_url", None)) or default_base_url
    if base_url:
        kwargs["base_url"] = base_url
    api_key = _clean_str(kwargs.pop("api_key", None)) or default_api_key
    if api_key:
        kwargs["api_key"] = api_key
    kwargs.setdefault("temperature", 0.0)
    return create_chat_model(provider, model, **kwargs)


def create_embeddings(provider: str, model_name: str, **kwargs: Any) -> Embeddings:
    """
    Factory function to instantiate a LangChain Embeddings client based on provider and model_name.

    Supported providers:
      - 'ollama': Uses OllamaEmbeddings with configured base_url.
      - 'openai': Dynamically loads OpenAIEmbeddings from langchain_openai for OpenAI-compatible APIs.
    """
    provider_clean = (provider or "").strip().lower()

    if provider_clean == "ollama":
        kwargs.pop("api_key", None)
        base_url = _clean_str(kwargs.pop("base_url", None)) or settings.OLLAMA_BASE_URL
        kwargs.setdefault("num_ctx", 2048)
        return OllamaEmbeddings(model=model_name, base_url=base_url, **kwargs)
    elif provider_clean == "openai":
        try:
            from langchain_openai import OpenAIEmbeddings
        except ImportError as exc:
            raise ImportError(
                "OpenAI provider requested but `langchain-openai` is not installed. "
                "Install it using `pip install langchain-openai`."
            ) from exc
        api_key = _clean_str(kwargs.pop("api_key", None)) or _clean_str(getattr(settings, "OPENAI_API_KEY", None)) or None
        base_url = _clean_str(kwargs.pop("base_url", None)) or _clean_str(getattr(settings, "OPENAI_BASE_URL", None)) or None

        init_kwargs = dict(kwargs)
        if api_key:
            init_kwargs["api_key"] = api_key
        if base_url:
            init_kwargs["base_url"] = base_url
        # Send raw strings so non-OpenAI compatible providers (Cloudflare, Gemini, OpenRouter, vLLM)
        # do not reject tiktoken integer token ID arrays.
        init_kwargs.setdefault("check_embedding_ctx_length", False)

        return OpenAIEmbeddings(model=model_name, **init_kwargs)
    else:
        raise ValueError(f"Unsupported embedding provider: {provider}")


def get_embeddings(**kwargs: Any) -> Embeddings:
    """Instantiate the embeddings model configured for RAG."""
    provider = _clean_str(kwargs.pop("provider", None)) or settings.EMBEDDING_PROVIDER
    model = _clean_str(kwargs.pop("model", None)) or settings.EMBEDDING_MODEL
    _apply_role_overrides("EMBEDDING", kwargs)
    return create_embeddings(provider, model, **kwargs)
