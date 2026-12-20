from abc import ABC, abstractmethod
import io
import logging
import mimetypes
import shutil
import uuid
from pathlib import Path
from typing import Any, Optional, Tuple, Union

from fastapi import HTTPException, UploadFile, status
from PIL import Image

from app.config import settings
from app.models.enums import DocumentType

logger = logging.getLogger(__name__)

ALLOWED_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/bmp",
    "image/gif",
}

ALLOWED_EXTENSIONS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "BMP": ".bmp",
    "GIF": ".gif",
}

EXTENSION_TO_CONTENT_TYPE = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
}

_NOT_FOUND_ERROR_CODES = {"NoSuchKey", "404", "NotFound"}
_BUCKET_NOT_FOUND_ERROR_CODES = {"404", "NoSuchBucket", "NotFound"}
_BUCKET_ALREADY_EXISTS_ERROR_CODES = {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}

_CACHED_BACKEND_KEY: Optional[Tuple[Any, ...]] = None
_CACHED_BACKEND: Optional["StorageBackend"] = None


def _check_image_magic_bytes(header: bytes) -> bool:
    if header.startswith(b"\xff\xd8\xff"):
        return True
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
        return True
    if header[:4] == b"RIFF" and len(header) >= 12 and header[8:12] == b"WEBP":
        return True
    if header.startswith(b"BM"):
        return True
    return False


def guess_document_content_type(file_path: str) -> str:
    """Return a normalized MIME type for a stored document path or object key."""
    ext = Path(file_path).suffix.lower()
    if ext in EXTENSION_TO_CONTENT_TYPE:
        return EXTENSION_TO_CONTENT_TYPE[ext]
    guessed, _ = mimetypes.guess_type(file_path)
    return guessed or "application/octet-stream"


def validate_image_file(file: UploadFile, content: bytes) -> str:
    """
    Validates that the uploaded file is a real image.
    Checks MIME type, header magic bytes, and PIL image verification.
    Returns normalized file extension (e.g. '.jpg', '.png').
    Raises HTTPException(400) if invalid or corrupt.
    """
    content_type = (file.content_type or "").lower().strip()
    if not (content_type.startswith("image/") or content_type in ALLOWED_MIME_TYPES):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file type. Only image files are allowed.",
        )

    if not content or len(content) < 12:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or empty image file.",
        )

    if not _check_image_magic_bytes(content[:32]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or invalid image header.",
        )

    try:
        img = Image.open(io.BytesIO(content))
        img.verify()
        format_name = (img.format or "").upper()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or invalid image file.",
        )

    ext = ALLOWED_EXTENSIONS.get(format_name)
    if not ext:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image format: {format_name}",
        )

    return ext


class StorageBackend(ABC):
    """Abstract interface for document object storage backends."""

    @abstractmethod
    def save_bytes(
        self,
        request_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> str:
        """Persist document bytes and return the stored relative path or object key."""

    @abstractmethod
    def read_bytes(self, file_path: str) -> bytes:
        """Read and return document bytes; raise FileNotFoundError if missing."""

    @abstractmethod
    def delete_request_documents(self, request_id: str) -> None:
        """Delete all stored documents belonging to the given request."""

    @abstractmethod
    def ensure_ready(self) -> None:
        """Ensure the underlying storage location or bucket is ready for use."""


class LocalStorage(StorageBackend):
    """Local filesystem storage backend (used for fast offline unit tests)."""

    def __init__(self, upload_dir: str) -> None:
        self.upload_dir = upload_dir

    def save_bytes(
        self,
        request_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> str:
        req_str = str(request_id)
        upload_dir = Path(self.upload_dir) / req_str
        upload_dir.mkdir(parents=True, exist_ok=True)
        dest_file = upload_dir / filename
        dest_file.write_bytes(content)
        return f"{self.upload_dir}/{req_str}/{filename}"

    def read_bytes(self, file_path: str) -> bytes:
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Image file does not exist: {file_path}")
        return path.read_bytes()

    def delete_request_documents(self, request_id: str) -> None:
        upload_dir = Path(self.upload_dir) / str(request_id)
        if upload_dir.exists() and upload_dir.is_dir():
            shutil.rmtree(upload_dir, ignore_errors=True)

    def ensure_ready(self) -> None:
        Path(self.upload_dir).mkdir(parents=True, exist_ok=True)


def _extract_s3_error_code(exc: Exception) -> Tuple[str, str]:
    response = getattr(exc, "response", None) or {}
    code = str(response.get("Error", {}).get("Code", "") or "")
    http_status = str(response.get("ResponseMetadata", {}).get("HTTPStatusCode", "") or "")
    return code, http_status


class S3Storage(StorageBackend):
    """S3-compatible object storage backend (RustFS in dev, IDrive e2 in prod)."""

    def __init__(
        self,
        endpoint_url: str,
        region_name: str,
        bucket_name: str,
        access_key_id: str,
        secret_access_key: str,
        use_path_style: bool = True,
        auto_create_bucket: bool = True,
        client: Any = None,
    ) -> None:
        self.bucket_name = bucket_name
        self.auto_create_bucket = auto_create_bucket
        if client is not None:
            self.client = client
        else:
            import boto3
            from botocore.config import Config

            self.client = boto3.client(
                "s3",
                endpoint_url=endpoint_url or None,
                region_name=region_name or "us-east-1",
                aws_access_key_id=access_key_id or None,
                aws_secret_access_key=secret_access_key or None,
                config=Config(
                    s3={"addressing_style": "path" if use_path_style else "auto"}
                ),
            )

    @staticmethod
    def _normalize_key(file_path: str) -> str:
        return file_path.replace("\\", "/").lstrip("/")

    def save_bytes(
        self,
        request_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> str:
        key = f"{str(request_id).strip('/')}/{filename.lstrip('/')}"
        self.client.put_object(
            Bucket=self.bucket_name,
            Key=key,
            Body=content,
            ContentType=content_type,
        )
        return key

    def read_bytes(self, file_path: str) -> bytes:
        from botocore.exceptions import ClientError

        key = self._normalize_key(file_path)
        try:
            response = self.client.get_object(Bucket=self.bucket_name, Key=key)
            body = response["Body"]
            return body.read()
        except ClientError as exc:
            code, http_status = _extract_s3_error_code(exc)
            if code in _NOT_FOUND_ERROR_CODES or http_status == "404":
                raise FileNotFoundError(f"Document object not found in S3: {key}") from exc
            raise

    def delete_request_documents(self, request_id: str) -> None:
        prefix = f"{str(request_id).strip('/')}/"
        keys: list[str] = []
        continuation_token: Optional[str] = None
        while True:
            params: dict[str, Any] = {
                "Bucket": self.bucket_name,
                "Prefix": prefix,
            }
            if continuation_token:
                params["ContinuationToken"] = continuation_token

            response = self.client.list_objects_v2(**params)
            contents = response.get("Contents") or []
            keys.extend(obj["Key"] for obj in contents if "Key" in obj)

            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not continuation_token:
                break

        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            self.client.delete_objects(
                Bucket=self.bucket_name,
                Delete={
                    "Objects": [{"Key": key} for key in batch],
                    "Quiet": True,
                },
            )

    def ensure_ready(self) -> None:
        if not self.auto_create_bucket:
            return
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket_name)
        except ClientError as exc:
            code, http_status = _extract_s3_error_code(exc)
            if code not in _BUCKET_NOT_FOUND_ERROR_CODES and http_status != "404":
                raise
            try:
                self.client.create_bucket(Bucket=self.bucket_name)
                logger.info("Created S3 bucket '%s'", self.bucket_name)
            except ClientError as create_exc:
                create_code, _ = _extract_s3_error_code(create_exc)
                if create_code not in _BUCKET_ALREADY_EXISTS_ERROR_CODES:
                    raise


def _current_storage_settings_key() -> Tuple[Any, ...]:
    return (
        (settings.STORAGE_BACKEND or "local").strip().lower(),
        settings.UPLOAD_DIR,
        settings.S3_ENDPOINT_URL,
        settings.S3_REGION,
        settings.S3_BUCKET_NAME,
        settings.S3_ACCESS_KEY_ID,
        settings.S3_SECRET_ACCESS_KEY,
        settings.S3_USE_PATH_STYLE,
        settings.S3_AUTO_CREATE_BUCKET,
    )


def get_storage_backend() -> StorageBackend:
    """Return the active StorageBackend instance based on current settings."""
    global _CACHED_BACKEND_KEY, _CACHED_BACKEND
    key = _current_storage_settings_key()
    if _CACHED_BACKEND is not None and _CACHED_BACKEND_KEY == key:
        return _CACHED_BACKEND

    backend_name = key[0]
    if backend_name == "local":
        backend: StorageBackend = LocalStorage(upload_dir=settings.UPLOAD_DIR)
    elif backend_name == "s3":
        backend = S3Storage(
            endpoint_url=settings.S3_ENDPOINT_URL,
            region_name=settings.S3_REGION,
            bucket_name=settings.S3_BUCKET_NAME,
            access_key_id=settings.S3_ACCESS_KEY_ID,
            secret_access_key=settings.S3_SECRET_ACCESS_KEY,
            use_path_style=settings.S3_USE_PATH_STYLE,
            auto_create_bucket=settings.S3_AUTO_CREATE_BUCKET,
        )
    else:
        raise ValueError(
            f"Unsupported STORAGE_BACKEND '{settings.STORAGE_BACKEND}'. Expected 'local' or 's3'."
        )

    _CACHED_BACKEND_KEY = key
    _CACHED_BACKEND = backend
    return backend


def save_upload(
    file: UploadFile,
    request_id: Union[uuid.UUID, str],
    document_type: Optional[Union[DocumentType, str]] = None,
) -> str:
    """
    Validates an uploaded image file and persists it via the configured storage backend.
    Returns the stored relative path (local) or object key (S3) formatted with forward slashes.
    """
    try:
        file.file.seek(0)
    except Exception:
        pass
    content = file.file.read()

    ext = validate_image_file(file, content)

    if document_type is not None:
        doc_prefix = document_type.value if hasattr(document_type, "value") else str(document_type)
    else:
        doc_prefix = "document"

    file_uuid = uuid.uuid4()
    filename = f"{doc_prefix}_{file_uuid}{ext}"
    content_type = guess_document_content_type(filename)

    stored_path = get_storage_backend().save_bytes(
        request_id=str(request_id),
        filename=filename,
        content=content,
        content_type=content_type,
    )

    try:
        file.file.seek(0)
    except Exception:
        pass

    return stored_path


def read_document_bytes(file_path: str) -> bytes:
    """Read document bytes from the configured storage backend."""
    return get_storage_backend().read_bytes(file_path)


def delete_request_documents(request_id: Union[uuid.UUID, str]) -> None:
    """Delete all stored documents associated with a request."""
    get_storage_backend().delete_request_documents(str(request_id))


def ensure_storage_ready() -> None:
    """Initialize the configured storage backend (create upload dir or S3 bucket)."""
    get_storage_backend().ensure_ready()
