import logging
from typing import Any
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_ollama import ChatOllama, OllamaEmbeddings

from app.config import settings

logger = logging.getLogger(__name__)


def create_chat_model(provider: str, model_name: str, **kwargs: Any) -> BaseChatModel:
    """
    Factory function to instantiate a LangChain BaseChatModel based on provider and model_name.

    Supported providers:
      - 'ollama': Uses ChatOllama with configured base_url.
      - 'openai': Dynamically loads ChatOpenAI from langchain_openai.
    """
    provider_clean = (provider or "").strip().lower()

    if provider_clean == "ollama":
        base_url = kwargs.pop("base_url", None) or settings.OLLAMA_BASE_URL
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
        api_key = kwargs.pop("api_key", None) or getattr(settings, "OPENAI_API_KEY", None) or None
        base_url = kwargs.pop("base_url", None) or getattr(settings, "OPENAI_BASE_URL", None) or None

        init_kwargs = dict(kwargs)
        if api_key and isinstance(api_key, str) and api_key.strip():
            init_kwargs["api_key"] = api_key
        if base_url and isinstance(base_url, str) and base_url.strip():
            init_kwargs["base_url"] = base_url

        return ChatOpenAI(model=model_name, **init_kwargs)
    else:
        raise ValueError(f"Unsupported LLM provider: {provider}")


get_llm = create_chat_model


def get_ocr_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for OCR processing."""
    base_url = kwargs.pop("base_url", None) or getattr(settings, "OCR_BASE_URL", None)
    if base_url and isinstance(base_url, str):
        kwargs["base_url"] = base_url
    return create_chat_model(settings.OCR_PROVIDER, settings.OCR_MODEL, **kwargs)


def get_parser_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for document parsing."""
    base_url = kwargs.pop("base_url", None) or getattr(settings, "PARSER_BASE_URL", None)
    if base_url and isinstance(base_url, str):
        kwargs["base_url"] = base_url
    return create_chat_model(settings.PARSER_PROVIDER, settings.PARSER_MODEL, **kwargs)


def get_chat_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the chat model configured for the customer Agentic RAG assistant."""
    base_url = kwargs.pop("base_url", None) or getattr(settings, "CHAT_BASE_URL", None)
    if base_url and isinstance(base_url, str) and base_url.strip():
        kwargs["base_url"] = base_url
    kwargs.setdefault("temperature", 0.2)
    return create_chat_model(settings.CHAT_PROVIDER, settings.CHAT_MODEL, **kwargs)


def _resolve_verifier_config() -> tuple[str, str, str]:
    provider = (getattr(settings, "VERIFIER_PROVIDER", "") or "").strip() or settings.OCR_PROVIDER
    model = (getattr(settings, "VERIFIER_MODEL", "") or "").strip() or settings.OCR_MODEL
    base_url = (
        (getattr(settings, "VERIFIER_BASE_URL", "") or "").strip()
        or (getattr(settings, "OCR_BASE_URL", "") or "").strip()
    )
    return provider, model, base_url


def get_verifier_model_name() -> str:
    """Return '<provider>:<model>' identifier for the active document verification VLM."""
    provider, model, _ = _resolve_verifier_config()
    return f"{provider}:{model}"


def get_verifier_llm(**kwargs: Any) -> BaseChatModel:
    """Instantiate the VLM configured for document verification (defaults to OCR VLM)."""
    provider, model, default_base_url = _resolve_verifier_config()
    base_url = kwargs.pop("base_url", None) or default_base_url or None
    if base_url and isinstance(base_url, str) and base_url.strip():
        kwargs["base_url"] = base_url.strip()
    kwargs.setdefault("temperature", 0.0)
    return create_chat_model(provider, model, **kwargs)


def get_embeddings(**kwargs: Any) -> OllamaEmbeddings:
    """Instantiate the local Ollama embeddings model configured for RAG."""
    model = kwargs.pop("model", None) or settings.EMBEDDING_MODEL
    base_url = (
        kwargs.pop("base_url", None)
        or getattr(settings, "EMBEDDING_BASE_URL", None)
        or settings.OLLAMA_BASE_URL
    )
    kwargs.setdefault("num_ctx", 2048)
    return OllamaEmbeddings(model=model, base_url=base_url, **kwargs)
