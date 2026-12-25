# NileOps — Temporal Workflow Integration Guide

The document OCR pipeline (`POST /api/requests/{id}/process`) and the AI Document Verification Agent (`POST /api/requests/{id}/submit`) now run on **Temporal** instead of FastAPI `BackgroundTasks`. All Temporal code is isolated in `backend/app/temporal/` without introducing Temporal imports into `backend/app/services/`.

---

## Temporal Links & Endpoints

### Local URLs & API Endpoints
- **Temporal Web UI:** http://localhost:8233
- **Temporal gRPC Address:** `localhost:7233` (host) / `temporal:7233` (Docker network)
- **Live OCR Status Endpoint:** `GET /api/requests/{id}/ocr-status` (Swagger: http://localhost:8000/docs)
- **Live Verification Status Endpoint (employee-only, read-only):** `GET /api/employee/requests/{id}/verification-status`

### Official Temporal Documentation
- **Temporal Docs:** https://docs.temporal.io
- **Python SDK Guide:** https://docs.temporal.io/develop/python
- **Python Client Guide:** https://docs.temporal.io/develop/python/client
- **Python SDK API Reference:** https://python.temporal.io/
- **Python SDK GitHub:** https://github.com/temporalio/sdk-python
- **Temporal CLI Docs:** https://docs.temporal.io/cli
- **Temporal CLI Commands:** https://docs.temporal.io/cli/commands
- **Temporal Docker Image (`temporalio/temporal`):** https://hub.docker.com/r/temporalio/temporal

---

## What Needs to Be Done to Run the Update

### Option A: Docker Compose (Recommended)
1. **Add `TEMPORAL_*` env vars** to your existing `.env` (already documented in `.env.example`):
   ```env
   TEMPORAL_PORT=7233
   TEMPORAL_UI_PORT=8233
   TEMPORAL_ADDRESS=temporal:7233
   TEMPORAL_NAMESPACE=default
   TEMPORAL_TASK_QUEUE=nileops-ocr
   TEMPORAL_MAX_CONCURRENT_ACTIVITIES=4
   TEMPORAL_VERIFICATION_TASK_QUEUE=nileops-verification
   TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES=4
   ```
   *(These values also default in `docker-compose.yml` if omitted.)*

2. **Rebuild and start the stack** so `backend` installs `temporalio==1.9.*` and brings up `nileops-temporal` and `nileops-temporal-worker` (the worker starts automatically once `nileops-temporal` and `nileops-postgres` are healthy):
   ```bash
   docker compose up --build -d
   ```

3. **Verify the Temporal server and worker:**
   ```bash
   docker compose ps
   docker compose logs -f temporal-worker
   ```
   Open http://localhost:8233 to monitor workflows on task queues `nileops-ocr` and `nileops-verification`.

---

### Option B: Running Backend Locally Outside Docker
1. **Start Temporal + the worker container** (automatically brings up `temporal`, `postgres`, and `temporal-worker`):
   ```bash
   docker compose up -d --build temporal-worker
   ```
   *(Or start `temporal` only via `docker compose up -d temporal` and run the worker locally with `python -m app.temporal.worker`.)*

2. **Install the new Python dependency** in your `backend/` environment:
   ```bash
   pip install -r backend/requirements.txt
   ```
   *(Adds `temporalio==1.9.*`.)*

3. **Add `TEMPORAL_*` settings to `backend/.env`** (see `backend/.env.example`):
   ```env
   TEMPORAL_ADDRESS=localhost:7233
   TEMPORAL_NAMESPACE=default
   TEMPORAL_TASK_QUEUE=nileops-ocr
   TEMPORAL_MAX_CONCURRENT_ACTIVITIES=4
   TEMPORAL_VERIFICATION_TASK_QUEUE=nileops-verification
   TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES=4
   TEMPORAL_API_KEY=
   TEMPORAL_TLS=false
   ```

---

### Option C: Temporal Cloud (API Key)
Set these environment variables on both the backend and worker services (TLS and the `temporal-namespace` RPC metadata header are enabled automatically when `TEMPORAL_API_KEY` is non-empty):
```env
TEMPORAL_ADDRESS=<region>.<cloud>.api.temporal.io:7233
TEMPORAL_NAMESPACE=<namespace>.<account-id>
TEMPORAL_TASK_QUEUE=nileops-ocr
TEMPORAL_VERIFICATION_TASK_QUEUE=nileops-verification
TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES=4
TEMPORAL_API_KEY=<your-temporal-cloud-api-key>
TEMPORAL_TLS=true
```

To deploy the worker independently on container platforms that require an HTTP health check (such as Back4App Containers), build from `backend/Dockerfile.worker`. It starts `python -m app.temporal.worker` directly and exposes `GET /health` on `PORT` (defaults to `8080`, overridable via `WORKER_HEALTH_PORT`; set `WORKER_HEALTH_PORT=0` to disable).

---

## Summary of Changes

### 1. Isolated Temporal Package (`backend/app/temporal/`)
- `backend/app/temporal/activities.py`
  - `fetch_pending_ocr_documents` — queries only `ocr_required=True, ocr_completed=False` docs so completed documents are never re-processed.
  - `extract_document_raw_text` — Stage 1 Vision OCR calling `app.services.ocr.extractor.extract_raw_text` (raises non-retryable `ApplicationError` on missing files).
  - `parse_and_save_document` — Stage 2 Text LLM calling `app.services.ocr.extractor.parse_document_text`, commits `extracted_data` + `ocr_completed=True` per document, and refreshes `Request.updated_at`.
  - `finalize_ocr_request` — runs `validate_request` + `compute_auto_decision` once and transitions status to `pending_correction`.
  - `reset_ocr_request_status` — compensation activity resetting `processing` back to `pending_upload` on unrecoverable workflow failure.
- `backend/app/temporal/workflows.py`
  - `OcrProcessingWorkflow` — executes documents sequentially with separate Stage 1 and Stage 2 activities (Stage 2 retries do not re-run Stage 1) and exposes `@workflow.query` (`get_progress`).
- `backend/app/temporal/verification_activities.py`
  - Fine-grained activities for the AI Document Verification Agent: `fetch_pending_verifications`, `prepare_verification_document`, `run_verifier_llm_turn_activity`, the five tool activities (`verify_tool_image_forensics`, `verify_tool_dates_and_freshness`, `verify_tool_math_and_policy`, `verify_tool_customer_identity`, `verify_tool_search_policy_kb`), `save_document_verification_result`, `mark_single_document_verification_failed`, `finalize_verification_request`, and `fail_pending_verifications`.
- `backend/app/temporal/verification_workflows.py`
  - `DocumentVerificationWorkflow` — runs verifiable documents sequentially (`proof_of_income` before `guarantee_proof`) on task queue `nileops-verification` with per-turn VLM and per-tool activities (so mid-loop retries do not re-run earlier turns) and exposes `@workflow.query` (`get_progress`).
- `backend/app/temporal/client.py`
  - `init_temporal_client`, `close_temporal_client`, `start_ocr_workflow` (deterministic ID `ocr-process-{request_id}`), `get_ocr_workflow_status`, `start_verification_workflow` (deterministic ID `verify-docs-{request_id}`), and `get_verification_workflow_status`.
- `backend/app/temporal/worker.py`
  - Standalone dual-queue worker entrypoint (`python -m app.temporal.worker`) serving both `nileops-ocr` and `nileops-verification` with `ThreadPoolExecutor` pools sized by `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` and `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`.

### 2. Router, Lifespan, and Schemas
- `backend/app/api/routes/documents.py`:
  - `POST /api/requests/{id}/process` calls `start_ocr_workflow` instead of `BackgroundTasks` (rolls back to `pending_upload` and returns `503` if Temporal is unavailable).
  - Added `GET /api/requests/{id}/ocr-status` returning `OcrStatusResponse` (Temporal workflow status, live active step/document from `get_progress`, and per-document statuses: `not_required`, `pending`, `queued`, `extracting_raw_text`, `parsing_fields`, `completed`, `failed`).
- `backend/app/api/routes/requests.py`:
  - `POST /api/requests/{id}/submit` rejects duplicate submissions (`pending_review`, `approved`, `rejected`) with `409 Conflict` before mutating any rows, and starts `DocumentVerificationWorkflow` via `start_verification_workflow` (returns `409` on `WorkflowAlreadyStartedError`, rolls back status/`auto_decision`/pending rows and returns `503` on Temporal failure).
- `backend/app/api/routes/employee.py`:
  - Removed stale-verification mutation helpers from `GET /api/employee/requests/{id}` and `POST /api/employee/requests/{id}/verify`.
  - Added read-only, employee-only `GET /api/employee/requests/{id}/verification-status` returning `VerificationStatusResponse` (live Temporal progress + per-document verification statuses; customers receive `403`).
- `backend/app/schemas/document.py`, `backend/app/schemas/document_verification.py`, & `backend/app/schemas/__init__.py`: Added `DocumentOcrStatusItem`, `OcrStatusResponse`, `DocumentVerificationStatusItem`, and `VerificationStatusResponse`.
- `backend/app/main.py`: Initializes/closes Temporal client in `lifespan` and removes both `recover_stuck_processing_requests` and `recover_stuck_verifications` from API startup so API restarts do not disrupt workflows running in `temporal-worker`.
- `docker-compose.yml`: Added `temporal` (`temporalio/temporal:latest` with `server start-dev` and persistent `temporal_data` volume) and `temporal-worker` services (with verification LLM/embedding env vars and `TEMPORAL_VERIFICATION_*` configuration).

---

## Useful Temporal CLI / Debug Commands

```bash
# Tail worker logs
docker compose logs -f temporal-worker

# List workflows in Temporal (both OCR and verification)
docker compose exec temporal temporal workflow list --address localhost:7233

# Describe a specific OCR request workflow
docker compose exec temporal temporal workflow describe --workflow-id ocr-process-<REQUEST_UUID> --address localhost:7233

# Describe a specific document verification workflow
docker compose exec temporal temporal workflow describe --workflow-id verify-docs-<REQUEST_UUID> --address localhost:7233

# Query live document verification workflow progress
docker compose exec temporal temporal workflow query --workflow-id verify-docs-<REQUEST_UUID> --name get_progress --address localhost:7233
```
