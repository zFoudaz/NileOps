import sys
from pathlib import Path
import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Ensure backend root is in sys.path
backend_root = Path(__file__).resolve().parent.parent
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))

from app.config import settings
from app.database import Base, get_db
import app.models  # Register all models on Base.metadata
from app.main import app as fastapi_app
from app.services.redis_client import get_redis_client
from app.utils import file_storage
from app.utils.file_storage import S3Storage
from tests.fake_s3 import FakeS3Client

test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def fake_s3_storage(monkeypatch) -> S3Storage:
    client = FakeS3Client(existing_buckets=[settings.S3_BUCKET_NAME])
    storage = S3Storage(
        endpoint_url="http://fake-s3:9000",
        region_name=settings.S3_REGION,
        bucket_name=settings.S3_BUCKET_NAME,
        access_key_id="test",
        secret_access_key="test",
        use_path_style=True,
        auto_create_bucket=True,
        client=client,
    )
    monkeypatch.setattr(file_storage, "_CACHED_STORAGE_KEY", None)
    monkeypatch.setattr(file_storage, "_CACHED_STORAGE", None)
    monkeypatch.setattr(file_storage, "get_storage", lambda: storage)
    return storage


@pytest.fixture
def db_session():
    Base.metadata.create_all(bind=test_engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def fake_redis():
    server = fakeredis.FakeRedis(decode_responses=True)
    yield server
    server.flushall()
    server.close()


@pytest.fixture
def client(db_session, fake_redis):
    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.dependency_overrides[get_redis_client] = lambda: fake_redis
    with TestClient(fastapi_app) as test_client:
        yield test_client
    fastapi_app.dependency_overrides.clear()
