from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql://postgres:postgres@localhost:5432/nileops"
    SECRET_KEY: str = "dev-secret-key-change-in-prod"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen3.5:4b"
    OCR_PROVIDER: str = "ollama"
    OCR_MODEL: str = "qwen3.5:4b"
    OCR_BASE_URL: str = ""
    PARSER_PROVIDER: str = "ollama"
    PARSER_MODEL: str = "qwen3.5:4b"
    PARSER_BASE_URL: str = ""
    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = ""
    LLM_TIMEOUT_SECONDS: int = 120
    PROCESSING_TIMEOUT_SECONDS: int = 300
    UPLOAD_DIR: str = "uploads"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
