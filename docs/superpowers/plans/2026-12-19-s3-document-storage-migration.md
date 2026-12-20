# S3 Document Storage Migration Implementation Plan

> **For agentic workers:** Implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Migrate user-uploaded KYC documents from local backend disk (`backend/uploads/`) to S3-compatible object storage — using `rustfs/rustfs` in Docker Compose for local development and IDrive e2 in production — while serving images securely through an authenticated backend proxy endpoint (`GET /api/documents/{document_id}/content`) so the S3 bucket is never publicly exposed to browsers.

**Architecture:** Introduce a pluggable storage backend (`S3Storage` via `boto3` + `LocalStorage` for fast offline unit tests) in `backend/app/utils/file_storage.py`, store S3 object keys (`{request_id}/{document_type}_{uuid}.{ext}`) in the existing `documents.file_path` column (no database schema change), migrate OCR, verification agent, forensics, and request-deletion disk access to the storage helper, remove the public `/uploads` static mount, expose `GET /api/documents/{document_id}/content` with JWT + role/ownership authorization, and render images on the frontend through a reusable `AuthenticatedImage` component backed by Axios blob fetching.

**Tech Stack:** FastAPI, SQLAlchemy 2.0, `boto3`, RustFS (`rustfs/rustfs`), IDrive e2 (S3-compatible), Pillow, Temporal, React, TypeScript, Axios, Vite, Nginx, pytest.

**Database Schema Impact:** None. `documents.file_path` is already `VARCHAR(500) NOT NULL` in `backend/app/models/document.py`, which holds S3 object keys directly without any Alembic migration.

## Global Constraints

- **Shell:** Windows PowerShell 5.1 — use `;` (never `&&`) and check `$LASTEXITCODE`.
- **Backend pytest:** Run from `backend` using `.\.venv\Scripts\pytest.exe`.
- **Frontend build:** Run from `frontend` using `npm run build`.
- **No database migration:** Do NOT create an Alembic migration or modify the `documents` table schema.
- **No migration script in repo:** Do NOT commit any one-off local-to-S3 file-copy script into the repository; provide/run it separately outside the repo once S3 is up.

## Review Focus

1. **Zero public document exposure:** Remove `app.mount("/uploads", StaticFiles(...))` from `backend/app/main.py` and proxy blocks from `frontend/nginx.conf` and `frontend/vite.config.ts`. Every image fetch goes through `GET /api/documents/{document_id}/content` with strict JWT + ownership/employee authorization.
2. **Unmodified image bytes for forensics:** `backend/app/services/verification/forensics.py` must open original bytes via `Image.open(io.BytesIO(...))` so EXIF, PNG info, resolution, and sharpness checks remain identical.
3. **Temporal retry semantics:** `read_document_bytes()` must map S3 `NoSuchKey`/`404` to `FileNotFoundError` (so Temporal's `extract_document_raw_text` marks missing objects non-retryable) while letting transient S3/network/5xx errors propagate for automatic Temporal retries.
4. **Fast offline pytest suite:** Keep `STORAGE_BACKEND = "local"` as the default in `Settings` (overridden to `"s3"` in `docker-compose.yml` and production `.env`), and test `S3Storage` using a stubbed `boto3` client so `pytest` never requires Docker or network access.
5. **Authenticated frontend previews:** `AuthenticatedImage` must pass `blob:` and `data:` URLs directly (preserving instant local upload previews in `FileUpload.tsx`), fetch `/api/documents/{id}/content` via the shared Axios `api` client with `responseType: 'blob'`, and revoke object URLs cleanly on unmount.
6. **Production IDrive e2 switch:** Moving from dev RustFS to IDrive e2 requires changing only environment variables (`S3_ENDPOINT_URL`, `S3_REGION`, `S3_BUCKET_NAME`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_AUTO_CREATE_BUCKET=false`).

---

## Tasks

### Task 1: Dependencies, Storage Config & Docker Compose (`rustfs/rustfs`)
- **Files:** `backend/requirements.txt`, `backend/app/config.py`, `docker-compose.yml`, `.env.example`, `backend/.env.example`
- [x] Add `boto3>=1.35,<2.0` to `backend/requirements.txt` (and install in `backend/.venv` for local testing).
- [x] Add storage settings to `Settings` in `backend/app/config.py`:
  - `STORAGE_BACKEND: str = "local"` (`"local"` | `"s3"`)
  - `S3_ENDPOINT_URL: str = ""`
  - `S3_REGION: str = "us-east-1"`
  - `S3_BUCKET_NAME: str = "nileops-documents"`
  - `S3_ACCESS_KEY_ID: str = ""`
  - `S3_SECRET_ACCESS_KEY: str = ""`
  - `S3_USE_PATH_STYLE: bool = True`
  - `S3_AUTO_CREATE_BUCKET: bool = True`
- [x] Add `rustfs` service (`rustfs/rustfs:latest`) to `docker-compose.yml`:
  - Ports `9000:9000` (S3 API) and `9001:9001` (Web Admin Console)
  - Named volume `rustfs_data:/data`
  - Environment variables `RUSTFS_VOLUMES=/data`, `RUSTFS_ADDRESS=0.0.0.0:9000`, `RUSTFS_CONSOLE_ADDRESS=0.0.0.0:9001`, `RUSTFS_CONSOLE_ENABLE=true`, `RUSTFS_ACCESS_KEY`, `RUSTFS_SECRET_KEY`
  - Healthcheck targeting `http://localhost:9000/health`
- [x] Pass S3 env vars (`STORAGE_BACKEND=s3`, `S3_ENDPOINT_URL=http://rustfs:9000`, etc.) and `depends_on: rustfs (service_healthy)` to both `backend` and `temporal-worker` in `docker-compose.yml`.
- [x] Remove the shared `./backend/uploads:/app/uploads` volume bind mount from `backend` and `temporal-worker` in `docker-compose.yml`.
- [x] Document dev RustFS defaults and commented IDrive e2 production env vars in `.env.example` and `backend/.env.example`.

### Task 2: Pluggable Storage Backend (`LocalStorage` + `S3Storage`)
- **Files:** `backend/app/utils/file_storage.py`
- **Test:** `backend/tests/test_s3_storage.py`
- [x] Keep `validate_image_file()` unchanged so MIME, magic bytes, and PIL integrity are always verified before storage.
- [x] Implement a clean storage abstraction in `backend/app/utils/file_storage.py`:
  - `LocalStorage`: writes to `UPLOAD_DIR/{request_id}/{filename}`, reads from disk, deletes request directory.
  - `S3Storage`: wraps `boto3.client("s3", endpoint_url=..., region_name=..., aws_access_key_id=..., aws_secret_access_key=..., config=Config(s3={"addressing_style": "path" if use_path_style else "auto"}))`.
  - Key format for S3: `{request_id}/{document_type}_{uuid}.{ext}` (normalized with forward slashes; strips any leading `/` or `uploads/` if needed).
  - `save_bytes(key, content, content_type)` using `put_object` with `ContentType`.
  - `read_bytes(key) -> bytes` using `get_object`, converting `ClientError` (`NoSuchKey`, `404`) to `FileNotFoundError` while propagating transient errors.
  - `delete_prefix(prefix)` listing keys via paginator (`list_objects_v2`) and batch-deleting via `delete_objects`.
  - `ensure_ready()`: checks `head_bucket` and creates the bucket if missing when `S3_AUTO_CREATE_BUCKET=true` (handles `BucketAlreadyOwnedByYou` / `BucketAlreadyExists` gracefully).
- [x] Export module-level helpers: `get_storage_backend()`, `save_upload()`, `read_document_bytes()`, `delete_request_documents()`, `ensure_storage_ready()`, and `guess_document_content_type()`.
- [x] Write and run `backend/tests/test_s3_storage.py` covering upload, read, missing-object `FileNotFoundError`, transient error propagation, prefix deletion, and bucket auto-creation using a stubbed S3 client.

### Task 3: Migrate All Disk Readers & Deleters to the Storage Helper
- **Files:** `backend/app/services/ocr/extractor.py`, `backend/app/services/verification/agent.py`, `backend/app/services/verification/forensics.py`, `backend/app/api/routes/requests.py`
- [x] Update `extract_raw_text()` in `backend/app/services/ocr/extractor.py` to fetch image bytes via `read_document_bytes(image_path)` instead of `Path(image_path).read_bytes()`.
- [x] Update `run_document_verification_agent()` in `backend/app/services/verification/agent.py` to load bytes via `read_document_bytes(document.file_path)` and preserve the existing `FileNotFoundError` fallback path.
- [x] Update `run_image_forensics_check()` in `backend/app/services/verification/forensics.py` to load bytes via `read_document_bytes(file_path)` (preserving the missing-file fail check on `FileNotFoundError`) and pass `io.BytesIO(image_bytes)` to `Image.open(...)`.
- [x] Update `delete_request()` in `backend/app/api/routes/requests.py` to call `delete_request_documents(req.id)` instead of `shutil.rmtree(...)`.
- [x] Run existing OCR, Temporal, verification, and request tests to verify zero regressions.

### Task 4: Authenticated Document Content Endpoint & Remove Public `/uploads` Mount
- **Files:** `backend/app/api/routes/documents.py`, `backend/app/main.py`, `backend/app/schemas/document.py`, `backend/app/api/routes/requests.py`, `backend/app/api/routes/employee.py`
- **Tests:** `backend/tests/test_main.py`, `backend/tests/test_document_content.py`, `backend/tests/test_documents.py`
- [x] Add `content_router` in `backend/app/api/routes/documents.py` with `GET /{document_id}/content`:
  - Protected by `current_user: User = Depends(get_current_user)`.
  - Loads `Document` joined with `Request`; returns `404` if not found.
  - Authorization: allows `UserRole.EMPLOYEE` for any document; allows `UserRole.CUSTOMER` only if `req.customer_id == current_user.id` (`404` otherwise).
  - Reads bytes via `read_document_bytes(doc.file_path)` (`404` if missing in storage).
  - Returns `Response(content=data, media_type=content_type, headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})`.
- [x] Update `backend/app/main.py`:
  - Include `documents.content_router` at `prefix="/api/documents"`.
  - Call `ensure_storage_ready()` inside `lifespan` startup (logging a clear warning/error if S3 is unreachable).
  - Remove `app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")` and startup `Path(settings.UPLOAD_DIR).mkdir(...)` when using S3.
- [x] Update `image_url` generation in:
  - `backend/app/schemas/document.py` (`DocumentResponse.populate_image_url`) → `/api/documents/{self.id}/content`
  - `backend/app/api/routes/requests.py` (`get_extracted_data`) → `/api/documents/{doc.id}/content`
  - `backend/app/api/routes/employee.py` (`_to_employee_response`) → `/api/documents/{d.id}/content`
- [x] Update `backend/tests/test_main.py` to assert `/uploads/...` is no longer publicly served (`404`).
- [x] Write `backend/tests/test_document_content.py` testing:
  - Unauthenticated request → `401`
  - Document owner customer → `200` with exact image bytes & `Content-Type`
  - Different customer → `404`
  - Employee → `200`
  - Non-existent document ID or missing storage object → `404`

### Task 5: Frontend Authenticated Image Rendering & Proxy Cleanup
- **Files:** `frontend/src/components/documents/AuthenticatedImage.tsx`, `frontend/src/components/documents/DocumentViewer.tsx`, `frontend/src/components/documents/FileUpload.tsx`, `frontend/src/pages/customer/RequestStatusPage.tsx`, `frontend/src/pages/customer/ReviewDataPage.tsx`, `frontend/nginx.conf`, `frontend/vite.config.ts`
- [x] Create `frontend/src/components/documents/AuthenticatedImage.tsx` (with helper hook `useAuthenticatedImage`):
  - If `src` starts with `blob:` or `data:`, render immediately without network fetch.
  - Otherwise normalize API path (stripping leading `/api` if needed or passing relative URL to Axios `api.get(..., { responseType: 'blob' })`) so `Authorization: Bearer <token>` is sent automatically.
  - Maintain a clean object URL lifecycle (`URL.createObjectURL` + `URL.revokeObjectURL` on unmount/change) and forward standard `<img>` props (`alt`, `className`, `draggable`, `onError`, etc.).
- [x] Update the 4 image-rendering locations to use `AuthenticatedImage`:
  1. `frontend/src/components/documents/DocumentViewer.tsx` (main zoomable/rotatable viewer + thumbnail switcher)
  2. `frontend/src/components/documents/FileUpload.tsx` (uploaded thumbnail + modal preview)
  3. `frontend/src/pages/customer/RequestStatusPage.tsx` (document grid cards + preview modal)
  4. `frontend/src/pages/customer/ReviewDataPage.tsx` (side-by-side document preview)
- [x] Remove the unused `location ^~ /uploads/` block from `frontend/nginx.conf` and `'/uploads'` proxy entry from `frontend/vite.config.ts`.
- [x] Run `npm run build` in `frontend` to verify TypeScript compilation and Vite bundling succeed cleanly.

### Task 6: End-to-End Verification & One-Off Local Data Copy (Outside Repo)
- [x] Run full backend test suite from `backend`: `.\.venv\Scripts\pytest.exe`.
- [x] Run frontend production build from `frontend`: `npm run build`.
- [x] Verify Docker Compose end-to-end with RustFS:
  - `docker compose up -d --build`
  - Confirm `nileops-rustfs` is healthy and console is reachable at `http://localhost:9001`
  - Upload documents via UI, confirm objects appear in bucket `nileops-documents` under `{request_id}/...`
  - Trigger OCR via `temporal-worker` and confirm extraction + verification agent + forensics succeed from S3
  - Confirm customer and employee image previews load via `/api/documents/{id}/content` and direct unauthenticated `/uploads/...` returns `404`
  - Delete a draft request and confirm its objects are removed from the S3 bucket
- [ ] *(Outside repo, one-time only)* Provide/run a standalone script (not committed to git) to copy existing files from `backend/uploads/` into the S3 bucket and normalize existing `documents.file_path` rows in PostgreSQL.
