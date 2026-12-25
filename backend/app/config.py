from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql://postgres:postgres@localhost:5432/nileops"
    REDIS_URL: str = "redis://localhost:6379/0"
    REVIEW_LOCK_TTL_SECONDS: int = 300
    VERIFY_LOCK_TTL_SECONDS: int = 15
    SECRET_KEY: str = "dev-secret-key-change-in-prod"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen3.5:4b"
    OCR_PROVIDER: str = "ollama"
    OCR_MODEL: str = "qwen3.5:4b"
    OCR_BASE_URL: str = ""
    OCR_API_KEY: str = ""
    PARSER_PROVIDER: str = "ollama"
    PARSER_MODEL: str = "qwen3.5:4b"
    PARSER_BASE_URL: str = ""
    PARSER_API_KEY: str = ""
    CHAT_PROVIDER: str = "ollama"
    CHAT_MODEL: str = "qwen3.5:4b"
    CHAT_BASE_URL: str = ""
    CHAT_API_KEY: str = ""
    VERIFIER_PROVIDER: str = ""
    VERIFIER_MODEL: str = ""
    VERIFIER_BASE_URL: str = ""
    VERIFIER_API_KEY: str = ""
    VERIFIER_MAX_ITERATIONS: int = 8
    VERIFICATION_TIMEOUT_SECONDS: int = 300
    EMBEDDING_PROVIDER: str = "ollama"
    EMBEDDING_MODEL: str = "qwen3-embedding:0.6b"
    EMBEDDING_BASE_URL: str = ""
    EMBEDDING_API_KEY: str = ""
    KNOWLEDGE_BASE_DIR: str = "knowledge_base"
    RAG_TOP_K: int = 5
    RAG_AUTO_INDEX_ON_STARTUP: bool = True
    AGENT_MAX_ITERATIONS: int = 6
    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = ""
    LLM_TIMEOUT_SECONDS: int = 120
    S3_ENDPOINT_URL: str = ""
    S3_REGION: str = "us-east-1"
    S3_BUCKET_NAME: str = "nileops-documents"
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    S3_USE_PATH_STYLE: bool = True
    S3_AUTO_CREATE_BUCKET: bool = True
    TEMPORAL_ADDRESS: str = "localhost:7233"
    TEMPORAL_NAMESPACE: str = "default"
    TEMPORAL_TASK_QUEUE: str = "nileops-ocr"
    TEMPORAL_MAX_CONCURRENT_ACTIVITIES: int = 4
    TEMPORAL_VERIFICATION_TASK_QUEUE: str = "nileops-verification"
    TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES: int = 4
    TEMPORAL_API_KEY: str = ""
    TEMPORAL_TLS: bool = False
    WORKER_HEALTH_PORT: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
