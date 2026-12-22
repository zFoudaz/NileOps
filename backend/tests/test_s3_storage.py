import io
import uuid

from botocore.exceptions import ClientError
from fastapi import UploadFile
from PIL import Image
import pytest

from app.models.enums import DocumentType
from app.utils import file_storage
from app.utils.file_storage import S3Storage, guess_document_content_type, save_upload
from tests.fake_s3 import FakeS3Client


def _make_storage(client: FakeS3Client, auto_create_bucket: bool = True) -> S3Storage:
    return S3Storage(
        endpoint_url="http://rustfs:9000",
        region_name="us-east-1",
        bucket_name="nileops-documents",
        access_key_id="rustfsadmin",
        secret_access_key="rustfsadmin",
        use_path_style=True,
        auto_create_bucket=auto_create_bucket,
        client=client,
    )


def _make_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (40, 40), color="blue")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_ensure_ready_creates_missing_bucket():
    client = FakeS3Client()
    storage = _make_storage(client, auto_create_bucket=True)
    storage.ensure_ready()
    assert "nileops-documents" in client.buckets
    assert client.create_bucket_calls == 1

    # Calling again should be a no-op
    storage.ensure_ready()
    assert client.create_bucket_calls == 1


def test_ensure_ready_skips_when_auto_create_disabled():
    client = FakeS3Client()
    storage = _make_storage(client, auto_create_bucket=False)
    storage.ensure_ready()
    assert "nileops-documents" not in client.buckets
    assert client.create_bucket_calls == 0


def test_save_and_read_bytes_preserves_content_and_type():
    client = FakeS3Client(existing_buckets=["nileops-documents"])
    storage = _make_storage(client)
    payload = _make_jpeg_bytes()

    key = storage.save_bytes("req-123", "national_id_front_abc.jpg", payload, "image/jpeg")
    assert key == "req-123/national_id_front_abc.jpg"
    assert client.buckets["nileops-documents"][key] == (payload, "image/jpeg")
    assert storage.read_bytes(key) == payload
    assert storage.read_bytes("/req-123\\national_id_front_abc.jpg") == payload


def test_read_bytes_maps_missing_key_to_file_not_found():
    client = FakeS3Client(existing_buckets=["nileops-documents"])
    storage = _make_storage(client)

    with pytest.raises(FileNotFoundError):
        storage.read_bytes("missing-req/doc.jpg")


def test_read_bytes_propagates_transient_s3_error():
    client = FakeS3Client(existing_buckets=["nileops-documents"])
    client.fail_get_with = ClientError(
        {"Error": {"Code": "InternalError", "Message": "Temporary outage"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "GetObject",
    )
    storage = _make_storage(client)

    with pytest.raises(ClientError) as exc_info:
        storage.read_bytes("req-1/doc.jpg")
    assert exc_info.value.response["Error"]["Code"] == "InternalError"


def test_delete_request_documents_paginates_and_scopes_prefix():
    client = FakeS3Client(existing_buckets=["nileops-documents"], page_size=2)
    storage = _make_storage(client)
    for idx in range(5):
        storage.save_bytes("req-target", f"doc_{idx}.jpg", b"x", "image/jpeg")
    storage.save_bytes("req-other", "keep.jpg", b"y", "image/jpeg")
    storage.save_bytes("req-target-2", "keep2.jpg", b"z", "image/jpeg")

    storage.delete_request_documents("req-target")

    remaining = sorted(client.buckets["nileops-documents"].keys())
    assert remaining == ["req-other/keep.jpg", "req-target-2/keep2.jpg"]


def test_save_upload_routes_to_s3_backend(monkeypatch):
    client = FakeS3Client(existing_buckets=["nileops-documents"])
    storage = _make_storage(client)
    monkeypatch.setattr(file_storage, "get_storage", lambda: storage)

    payload = _make_jpeg_bytes()
    upload = UploadFile(
        filename="front.jpg",
        file=io.BytesIO(payload),
        headers={"content-type": "image/jpeg"},
    )
    req_id = uuid.uuid4()
    key = save_upload(file=upload, request_id=req_id, document_type=DocumentType.NATIONAL_ID_FRONT)

    assert key.startswith(f"{req_id}/national_id_front_")
    assert key.endswith(".jpg")
    assert storage.read_bytes(key) == payload
    assert client.buckets["nileops-documents"][key][1] == "image/jpeg"
    assert guess_document_content_type(key) == "image/jpeg"
