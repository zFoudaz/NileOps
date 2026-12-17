from contextlib import asynccontextmanager
import logging
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from app.api.deps import get_db
from app.api.routes import accounts, auth, chat, documents, employee, requests
from app.config import settings
from app.services.rag.indexer import sync_knowledge_base
from app.services.redis_client import close_redis_client, ping_redis
from app.services.verification.service import recover_stuck_verifications
from app.temporal.client import close_temporal_client, init_temporal_client

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure upload directory exists
    upload_path = Path(settings.UPLOAD_DIR)
    upload_path.mkdir(parents=True, exist_ok=True)

    # Recover any orphaned verifications left behind by a prior crash/restart
    # (OCR durability and recovery are managed by Temporal workflows)
    db_gen = app.dependency_overrides.get(get_db, get_db)()
    try:
        db = next(db_gen)
        recover_stuck_verifications(db=db)
        if settings.RAG_AUTO_INDEX_ON_STARTUP and db.bind is not None and db.bind.dialect.name != "sqlite":
            try:
                sync_knowledge_base(db=db)
            except Exception as exc:
                logger.warning("Skipped startup RAG knowledge base sync: %s", exc)
    except Exception as exc:
        logger.warning("Skipped startup stuck-request recovery: %s", exc)
    finally:
        db_gen.close()

    ping_redis()
    await init_temporal_client()

    yield

    await close_temporal_client()
    close_redis_client()


app = FastAPI(
    title="NileOps Banking API",
    description="Banking Request Processing System with OCR and Verification",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# API Routers
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(accounts.router, prefix="/api/accounts", tags=["accounts"])
app.include_router(requests.router, prefix="/api/requests", tags=["requests"])
app.include_router(documents.router, prefix="/api/requests", tags=["documents"])
app.include_router(employee.router, prefix="/api/employee", tags=["employee"])
app.include_router(chat.router, prefix="/api/chat", tags=["chat"])

# Ensure upload directory exists for static mounting
Path(settings.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")


@app.get("/health")
def health_check():
    return {"status": "ok"}

