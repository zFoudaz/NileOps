# NileOps — Temporal Document Verification Workflow Design

**Date:** 2026-12-25  
**Branch:** `feat/temporal-verification` (branched from `master`)  
**Status:** Ready for Approval

---

## Intent & Why

NileOps's 2-stage OCR pipeline (`POST /api/requests/{id}/process`) already runs durably on Temporal via `OcrProcessingWorkflow`, whereas the AI Document Verification Agent (`proof_of_income` and `guarantee_proof`, triggered by `POST /api/requests/{id}/submit`) still runs in-process inside FastAPI `BackgroundTasks`.

Moving the verification agent to Temporal addresses three needs:
1. **Step-level observability:** Inspect the exact JSON inputs and outputs of every VLM turn and every individual tool call (`run_image_forensics`, `verify_dates_and_freshness`, `verify_math_and_policy`, `cross_check_customer_identity`, `search_bank_policy_kb`) directly in the Temporal Web UI.
2. **Durability & granular retries:** Survive FastAPI or worker restarts without losing verification progress, and retry a single failed VLM turn or tool call without re-executing earlier turns or already-verified documents.
3. **Zero Temporal lock-in:** Keep `backend/app/services/verification/` completely free of `temporalio` imports so the agent remains runnable directly in-process and can switch back off Temporal at any time via a single config flag.

---

## Goals

- Orchestrate document verification via a fine-grained `DocumentVerificationWorkflow` with dedicated Temporal activities for each VLM turn and each named verification tool (including mandatory guardrail tool executions).
- Refactor `backend/app/services/verification/` into pure, JSON-serializable, Temporal-free step functions shared by both the existing in-process driver (`run_document_verification_agent`) and the new Temporal workflow.
- Support instant rollback to non-Temporal execution via `VERIFICATION_USE_TEMPORAL` (default `True`) in `backend/app/config.py`.
- Run OCR (`TEMPORAL_TASK_QUEUE=nileops-ocr`) and Verification (`TEMPORAL_VERIFICATION_TASK_QUEUE=nileops-verification`) as two separate task queues inside the same `backend/app/temporal/worker.py` process.
- On `POST /api/requests/{id}/submit`, if Temporal is unreachable when starting the verification workflow, roll back request status, `auto_decision`, and pending verification rows and return `503 Service Unavailable`.
- Remove API-startup `recover_stuck_verifications()` from `backend/app/main.py` and replace the in-process `_ACTIVE_VERIFICATION_IDS` timeout check on employee endpoints with Temporal-aware reconciliation (`reconcile_stalled_verifications`) so active workflows are never killed prematurely and terminated/failed workflows never deadlock employee approval.
- Add an employee-only read-only endpoint `GET /api/employee/requests/{id}/verification-status` backed by `@workflow.query` (`get_progress`), preserving strict customer isolation and existing `GET /api/employee/requests/{id}` polling.
- Update `docker-compose.yml`, `.env.example`, `backend/.env.example`, and `TEMPORAL_README.md` so the Temporal worker receives all verifier VLM, embedding/RAG, and verification-queue environment variables.

## Non-Goals

- Changing verification business rules, prompts, forensics checks, or `compute_auto_decision` logic (`rules.py`, `forensics.py`, `prompts.py`, `business_rules.py` remain functionally identical).
- Changing customer-facing APIs/UI or exposing any verification status/results to customers.
- Changing frontend polling (`frontend/src/pages/employee/RequestDetailPage.tsx` continues polling `GET /api/employee/requests/{id}` every 3 seconds).
- Deploying two separate worker containers/dynos (single worker process hosting two queues is chosen; separate deployments remain a trivial future split).

## Anti-Goals

- Importing `temporalio` anywhere inside `backend/app/services/verification/`.
- Passing base64-encoded document images through Temporal workflow state, activity inputs, or event history (would risk exceeding Temporal's 2 MB payload limit).
- Calling non-deterministic APIs (`date.today()`, `datetime.now()`, random/UUID) inside `@workflow.run`.
- Allowing duplicate `POST /submit` calls on `PENDING_REVIEW`, `APPROVED`, or `REJECTED` requests to wipe active or completed `DocumentVerification` rows.
- Failing freshly-enqueued verifications during the brief window between DB commit and Temporal workflow registration, or killing live Temporal workflows on FastAPI restarts.
- Breaking request types without agent-verified documents (`youth`, `minor`, `prepaid`, `debit`, `id_renewal`, `address_update`).

## Constraints

- **Stack:** Python + FastAPI, SQLAlchemy 2.0 (PostgreSQL in production, SQLite in pytest), `temporalio==1.9.*`, LangChain (`langchain-ollama` / `langchain-openai`), S3 document storage (`app/utils/file_storage.py`).
- **Temporal Cloud & Local parity:** Must work with both local `temporalio/temporal:latest` (`docker-compose.yml`) and Temporal Cloud (API key + TLS + `temporal-namespace` metadata already handled by `connect_temporal_client()`).
- **Single-dyno compatibility:** `backend/Procfile` (`web: python -m app.temporal.worker`) and `backend/Dockerfile.worker` continue running one process with `/health` HTTP readiness probe.
- **Backward compatibility:** Existing OCR queue (`TEMPORAL_TASK_QUEUE=nileops-ocr`), existing `test_verification_agent.py` tests, and non-verifiable request flows remain intact.

---

## Approaches Considered

### 1. Activity Granularity

| Approach | Summary | Trade-offs | Verdict |
|---|---|---|---|
| **Option A — Per-Document Coarse-Grained Activity** | Wrap `run_document_verification_agent()` inside one `verify_single_document` activity per document. | Keeps `services/verification/` untouched and uses fewer Temporal actions (~6–10/request), but hides individual VLM turns and tool inputs/outputs inside one opaque activity and retries the whole document loop on a late-turn error. | Not chosen |
| **Option B — Fine-Grained Per-Turn / Per-Tool Activities over Temporal-Free Step Functions** | Refactor `agent.py`/`tools.py` into pure, JSON-serializable step functions shared by both the in-process loop and `DocumentVerificationWorkflow`. Register one activity for VLM turns and one named activity per verification tool. | Full Temporal UI visibility into every VLM turn and every tool's exact JSON input/output, granular per-step retries, and zero Temporal lock-in (instant rollback via config flag). Uses more Temporal actions (~20–40/request) and re-reads the image from S3 on each VLM turn. | **Selected** |

### 2. Worker & Task Queue Topology

| Approach | Summary | Trade-offs | Verdict |
|---|---|---|---|
| **Same worker process, two task queues** | Run both `OcrProcessingWorkflow` (`TEMPORAL_TASK_QUEUE=nileops-ocr`) and `DocumentVerificationWorkflow` (`TEMPORAL_VERIFICATION_TASK_QUEUE=nileops-verification`) concurrently inside `backend/app/temporal/worker.py`. | Zero breaking `.env` changes, clean queue separation & independent concurrency limits in Temporal UI, single container/dyno deployment, easy to split later. | **Selected** |
| **Same worker process, single shared queue** | Register both workflows on `nileops-ocr`. | Simplest wiring, but mixes OCR and verification into one queue name and concurrency pool. | Not chosen |
| **Two separate worker deployments** | Separate `temporal-verification-worker` container/dyno. | Full process isolation, but doubles worker deployment/dyno overhead right now. | Not chosen |

### 3. `/submit` Failure Behavior When Temporal Is Unavailable

| Approach | Summary | Trade-offs | Verdict |
|---|---|---|---|
| **Choice A — Roll back & return `503 Service Unavailable`** | Mirror `/process`: restore previous status & `auto_decision`, delete newly-enqueued pending verification rows, and return `503`. | Guarantees AI verification is never silently skipped; customer retries once Temporal is back. | **Selected** |
| **Choice B — Graceful fallback to manual review** | Keep request in `pending_review`, mark verifications `failed`, return `200`. | Doesn't block submission during outages, but skips AI verification silently. | Not chosen |

---

## Detailed Design

### 1. Temporal-Free Step Architecture (`backend/app/services/verification/`)

Zero `temporalio` imports exist in `backend/app/services/verification/`.

#### 1.1 Serializable State & Message Helpers
- **`tools.py` (`VerificationState`):** Add `to_dict() -> dict[str, Any]` and `@classmethod from_dict(cls, data: dict[str, Any]) -> VerificationState` covering all existing fields (`tools_used`, `forensics_checks`, `dates_checks`, `math_checks`, `identity_checks`, `dates_warnings`, `math_warnings`, `identity_warnings`, `tool_extracted_fields`, `detected_subtype`, `forensics_ran`, `dates_ran`, `math_ran`, `identity_ran`, `kb_sources`).
- **`agent.py` (Plain JSON message format):**
  - `{"role": "system", "content": str}`
  - `{"role": "user", "content": str}` *(text only — never embeds base64 image bytes)*
  - `{"role": "assistant", "content": str, "tool_calls": [{"id": str, "name": str, "args": dict}]}`
  - `{"role": "tool", "tool_call_id": str, "name": str, "content": str}`
  - `deserialize_messages(raw_messages: list[dict[str, Any]], image_data_url: str) -> list[BaseMessage]`: converts JSON messages into LangChain `SystemMessage`, `HumanMessage`, `AIMessage`, `ToolMessage`, attaching `{"type": "image_url", "image_url": {"url": image_data_url}}` **only** to the first `role == "user"` message.
  - `serialize_ai_message(ai_msg: Any) -> dict[str, Any]`: extracts text content via `_raw_text` and normalizes `tool_calls` to `[{"id": str, "name": str, "args": dict}]`.

#### 1.2 Stateless Step Functions
- **`tools.py`:**
  - `get_verification_tool_definitions() -> list`: returns the 5 LangChain tool schema definitions (exact names, docstrings, and argument schemas matching current `build_verification_tools`) for `.bind_tools(...)` without closing over `db`/`state`.
  - Five stateless tool executors, each returning `{"output": dict[str, Any], "state_update": dict[str, Any]}`:
    1. `execute_forensics_tool(file_path: str)`
    2. `execute_dates_tool(document_type, request_type, sub_type, today_iso, document_subtype, issue_date=None, expiry_date=None, maturity_date=None, hire_date=None)`
    3. `execute_math_tool(document_type, document_subtype, basic_salary=None, allowances=None, gross_salary=None, deductions=None, net_salary=None, written_net_amount_numeric=None, average_monthly_salary_deposit=None, guarantee_amount=None)`
    4. `execute_identity_tool(reference_identity, income_employer_name, holder_name=None, national_id=None, job_title=None, employer_name=None, document_subtype=None, fallback_subtype=None)`
    5. `execute_kb_search_tool(db, query, embeddings=None)` *(retains offline/pgvector graceful fallback returning `{"results": []}`)*
  - `apply_tool_state_update(state_dict: dict[str, Any], tool_name: str, state_update: dict[str, Any]) -> dict[str, Any]`: pure deterministic helper that updates a JSON state dict identically in both direct and Temporal drivers.
  - Keep `build_verification_tools(...)` exported (backed by the stateless executors) for backward compatibility.
- **`agent.py`:**
  - `build_verification_context(db, request, document, income_extracted_fields=None, today_iso=None) -> dict[str, Any]`: loads `reference_identity` (`ref_name`, `ref_nid`, `ref_job`, `account_nid`), resolves `mime_type`, `model_name`, `today_iso`, and builds `initial_messages` (text-only `system` + `user`).
  - `run_verifier_llm_turn(file_path, mime_type, messages, bind_tools=True, llm=None) -> dict[str, Any]`: reads image bytes from S3 (`read_document_bytes`); if `FileNotFoundError`, returns `{"file_missing": True, "content": "", "tool_calls": []}`. Otherwise base64-encodes the image, calls `deserialize_messages`, invokes `active_llm` (with `bind_tools(get_verification_tool_definitions())` when `bind_tools=True`), and returns `{"file_missing": False, "content": ..., "tool_calls": [...]}`.
  - `finalize_document_verification(document_type, state_dict, parsed_final, model_name) -> VerificationAgentResult`: merges `extracted_fields`, computes `detected_subtype`, runs `evaluate_visual_assessment`, merges checks & deduplicated warnings, enforces fail-safe verdict override, builds fallback Arabic summary when needed, merges `out_of_band_checklist`, and returns `VerificationAgentResult` (with `.to_dict()`).
  - `run_document_verification_agent(...)` preserves its exact public signature and behavior, implemented as a thin in-process loop over the exact step functions above.

---

### 2. Temporal Package (`backend/app/temporal/`)

Existing OCR files (`activities.py`, `workflows.py`) remain focused on OCR so existing imports and tests are unaffected. Verification Temporal code lives in two new sibling modules:

#### 2.1 `backend/app/temporal/verification_activities.py`
All activities are synchronous (executed on `ThreadPoolExecutor`) and manage their own `SessionLocal()` session:
1. `fetch_pending_verifications(request_id: str) -> dict[str, Any]`:
   - Loads `Request`, selects ordered verifiable documents (`proof_of_income` before `guarantee_proof`), filters out already-`completed` documents for idempotency, and returns `{"documents": [{"document_id": str, "document_type": str}], "existing_income_extracted_fields": Optional[dict]}` (picking up `extracted_fields` from an already-completed `proof_of_income` if resuming).
2. `prepare_verification_document(request_id: str, document_id: str, income_extracted_fields: Optional[dict], today_iso: str) -> dict[str, Any]`:
   - Creates/updates `DocumentVerification` row to `status="running"`, `error_message=None`, updates `updated_at`, commits, and returns `build_verification_context(...)`.
3. `run_verifier_llm_turn_activity(file_path: str, mime_type: str, messages: list[dict], bind_tools: bool = True) -> dict[str, Any]`:
   - Calls `run_verifier_llm_turn(...)`. Wraps `ValueError` (invalid provider config) in non-retryable `ApplicationError`.
4. `verify_tool_image_forensics(file_path: str) -> dict[str, Any]`
5. `verify_tool_dates_and_freshness(document_type: str, request_type: str, sub_type: Optional[str], today_iso: str, args: dict[str, Any]) -> dict[str, Any]`
6. `verify_tool_math_and_policy(document_type: str, args: dict[str, Any]) -> dict[str, Any]`
7. `verify_tool_customer_identity(reference_identity: dict[str, Any], income_employer_name: Optional[str], fallback_subtype: Optional[str], args: dict[str, Any]) -> dict[str, Any]`
8. `verify_tool_search_policy_kb(query: str) -> dict[str, Any]` *(opens `SessionLocal()`, calls `execute_kb_search_tool(db, query)`)*
9. `save_document_verification_result(request_id: str, document_id: str, document_type: str, model_name: str, state_dict: dict[str, Any], parsed_final: dict[str, Any]) -> dict[str, Any]`:
   - Calls `finalize_document_verification(...)`, persists all fields + `status="completed"` on `DocumentVerification`, commits, returns `{"status": "completed", "verdict": str, "detected_subtype": str, "extracted_fields": dict}`.
10. `mark_single_document_verification_failed(request_id: str, document_id: str, error_message: str) -> None`:
    - Persists `status="failed"`, `verdict=None`, `error_message=f"تعذر إكمال الفحص الذكي للمستند: {error_message}"`, commits.
11. `finalize_verification_request(request_id: str) -> Optional[str]`:
    - If `req.status == RequestStatus.PENDING_REVIEW`, recomputes `req.auto_decision = compute_auto_decision(...)` using `req.validation_results` and all `DocumentVerification` rows, commits, and returns the resulting `auto_decision` string (or `None`).
12. `fail_pending_verifications(request_id: str, error_message: str) -> int`:
    - Compensation activity: marks any `DocumentVerification` rows for `request_id` still in `("pending", "running")` as `status="failed"`, `error_message=error_message`, recomputes `req.auto_decision` if `PENDING_REVIEW`, commits, and returns updated count.

#### 2.2 `backend/app/temporal/verification_workflows.py`
`@workflow.defn class DocumentVerificationWorkflow`:
- **Determinism:** Obtains `today_iso = workflow.now().date().isoformat()` once at workflow start; never calls `date.today()` or `datetime.now()`.
- **Retry policies & timeouts:**
  - `DB_RETRY_POLICY`: initial `1s`, backoff `2.0`, max `10s`, `max_attempts=3`, `start_to_close_timeout=30s`.
  - `LLM_RETRY_POLICY`: initial `2s`, backoff `2.0`, max `30s`, `max_attempts=3`, `start_to_close_timeout=max(LLM_TIMEOUT_SECONDS + 30, 150)s`.
  - `TOOL_RETRY_POLICY`: initial `1s`, backoff `2.0`, max `5s`, `max_attempts=2`, `start_to_close_timeout=30s` (`45s` for `verify_tool_search_policy_kb`).
- **Live query `@workflow.query def get_progress(self) -> dict[str, Any]`:**
  - Returns `stage`, `total_documents`, `completed_documents`, `current_document_id`, `current_document_type`, `current_iteration`, `current_step`, `failed_documents`.
- **Orchestration in `run(self, request_id: str)`:**
  1. Calls `fetch_pending_verifications(request_id)` and seeds `income_extracted_fields = fetched["existing_income_extracted_fields"]`.
  2. Iterates sequentially over `fetched["documents"]` (each document wrapped in `try ... except ActivityError` so a permanently failed document calls `mark_single_document_verification_failed` and allows remaining documents to proceed):
     - Calls `prepare_verification_document(...)`.
     - Runs the VLM loop up to `VERIFIER_MAX_ITERATIONS`:
       - Calls `run_verifier_llm_turn_activity(..., bind_tools=True)`.
       - If `turn["file_missing"]`: executes `verify_tool_image_forensics`, merges state, and jumps directly to `save_document_verification_result` (producing `verdict="rejected"`, matching existing `agent.py`).
       - If `not turn["tool_calls"]`: parses JSON via `_extract_json_dict(turn["content"])`, applies the existing one-time nudge rule if all 4 core tools are missing and no fields extracted, else breaks.
       - If `turn["tool_calls"]`: appends assistant message, executes each tool sequentially via its matching named `verify_tool_*` activity (unknown tool names produce `{"error": f"Unknown tool: {name}"}` locally), updates `state` via `apply_tool_state_update`, and appends the `tool` message.
     - If loop hits `max_iterations` while still issuing tool calls: calls `run_verifier_llm_turn_activity(..., bind_tools=False)` once and parses `parsed_final`.
     - **Mandatory Tool-Coverage Guardrail (as visible Temporal activities):** merges `extracted_fields` and computes `detected_subtype`, then runs any skipped core tool (`forensics_ran`, `dates_ran`, `math_ran`, `identity_ran`) via its named `verify_tool_*` activity and merges into `state`.
     - Calls `save_document_verification_result(...)`; if `document_type == "proof_of_income"`, saves `extracted_fields` to `income_extracted_fields`.
  3. Calls `finalize_verification_request(request_id)`.
  4. Outer `except Exception`: calls `fail_pending_verifications(request_id, ...)` and re-raises.

#### 2.3 Client (`backend/app/temporal/client.py`) & Worker (`backend/app/temporal/worker.py`)
- **`client.py`:**
  - `verification_workflow_id(request_id: UUID | str) -> str`: returns `f"verify-docs-{request_id}"`.
  - `start_verification_workflow(request_id: UUID) -> str`: starts `DocumentVerificationWorkflow.run` on `settings.TEMPORAL_VERIFICATION_TASK_QUEUE`, `id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE`, `id_conflict_policy=WorkflowIDConflictPolicy.FAIL`, `execution_timeout=timedelta(seconds=max(settings.VERIFICATION_TIMEOUT_SECONDS * 3, 900))`.
  - `get_verification_workflow_status(request_id: UUID) -> Optional[dict[str, Any]]`: mirrors `get_ocr_workflow_status` (`None` on `NOT_FOUND`, `{"workflow_id": ..., "workflow_status": "unknown"}` on connectivity error, else Temporal metadata merged with `DocumentVerificationWorkflow.get_progress` query).
- **`worker.py`:**
  - Shares one `Client` across two `Worker` instances:
    - `ocr_worker` on `settings.TEMPORAL_TASK_QUEUE` (`OcrProcessingWorkflow` + 5 OCR activities, `max_concurrent_activities=settings.TEMPORAL_MAX_CONCURRENT_ACTIVITIES`)
    - `verification_worker` on `settings.TEMPORAL_VERIFICATION_TASK_QUEUE` (`DocumentVerificationWorkflow` + 12 verification activities, `max_concurrent_activities=settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`)
  - Runs both concurrently via `asyncio.gather(ocr_worker.run(), verification_worker.run())` with properly sized `ThreadPoolExecutor`s and existing `/health` readiness server.

---

### 3. FastAPI Routes, Submission Guardrails & Reconciliation

#### 3.1 `POST /api/requests/{id}/submit` (`backend/app/api/routes/requests.py`)
- **Status guard *(architectural call)*:** Before mutating any DB rows:
  - Keep `RequestStatus.PROCESSING` -> `400 Bad Request` (`"Cannot submit request while it is processing"`, preserving existing tests).
  - Reject `RequestStatus.PENDING_REVIEW`, `RequestStatus.APPROVED`, `RequestStatus.REJECTED` -> `409 Conflict` (`"Request has already been submitted for review"` / `"Request has already been finalized"`).
  - Only `PENDING_UPLOAD` and `PENDING_CORRECTION` proceed (preserving `test_corrections.py` which submits from `PENDING_UPLOAD`). On PostgreSQL, lock the `Request` row with `with_for_update()` to prevent concurrent double-submit races.
- Capture `previous_status = req.status` and `previous_auto_decision = req.auto_decision`.
- Set `req.status = RequestStatus.PENDING_REVIEW`, run `validate_request(req.id, db)` if documents exist, call `enqueue_request_verifications(req, db)`, compute `req.auto_decision`, and `db.commit()`.
- If `pending_verifications`:
  - **When `settings.VERIFICATION_USE_TEMPORAL` is `True`:**
    - Call `start_verification_workflow(req.id)`.
    - On `WorkflowAlreadyStartedError`: return `409 Conflict`.
    - On any other `Exception` (Temporal unreachable): restore `req.status = previous_status`, `req.auto_decision = previous_auto_decision`, delete `DocumentVerification` rows for `req.id` with `status == "pending"`, `db.commit()`, and raise `503 Service Unavailable` (`"Document verification workflow service is temporarily unavailable. Please try again."`).
  - **When `settings.VERIFICATION_USE_TEMPORAL` is `False`:**
    - Fall back to `background_tasks.add_task(verify_request_documents, req.id)` (instant non-Temporal rollback).
- Requests with no `pending_verifications` never touch Temporal.

#### 3.2 Startup Cleanup & Employee Reconciliation
- **`backend/app/main.py`:** Remove `recover_stuck_verifications(db=db)` from `lifespan` so API restarts never interrupt live Temporal workflows.
- **`backend/app/services/verification/service.py`:**
  - Remove obsolete in-process `_ACTIVE_VERIFICATION_IDS`, `is_verification_stale`, `mark_stale_verifications_failed`, and `recover_stuck_verifications`.
  - Keep `_select_verifiable_documents`, `enqueue_request_verifications`, and `verify_request_documents` (the direct non-Temporal runner, used when `VERIFICATION_USE_TEMPORAL=False`).
  - Add `reconcile_stalled_verifications(req: Request, db: Session) -> bool` *(architectural call for race & outage safety)*:
    - No-op (`return False`) if no `DocumentVerification` on `req` has `status in ("pending", "running")`.
    - When `settings.VERIFICATION_USE_TEMPORAL` is `False`: use simple age-based timeout (`settings.VERIFICATION_TIMEOUT_SECONDS`) on `dv.updated_at` so non-Temporal fallback still never deadlocks.
    - When `settings.VERIFICATION_USE_TEMPORAL` is `True`: call `get_verification_workflow_status(req.id)`:
      - If `workflow_status in ("failed", "timed_out", "terminated", "canceled", "completed")`: immediately transition remaining `pending`/`running` rows to `status="failed"` with `STALE_VERIFICATION_MSG`, recompute `req.auto_decision` if `PENDING_REVIEW`, commit, return `True`.
      - If `status is None` (`NOT_FOUND` in Temporal): only mark rows `failed` if `(now - dv.updated_at) >= 30s` (a 30-second grace window eliminates the commit-before-start race on `POST /submit`).
      - If `workflow_status == "unknown"` (Temporal unreachable): only mark rows `failed` if `(now - dv.updated_at) >= max(settings.VERIFICATION_TIMEOUT_SECONDS * 3, 900)` seconds (matches workflow `execution_timeout` so brief outages never abort live runs, while multi-hour outages never permanently deadlock approval).
      - If `workflow_status == "running"`: do nothing (`return False`).
- **`backend/app/api/routes/employee.py`:**
  - Replace `mark_stale_verifications_failed(...)` calls in `get_request_detail` and `verify_request` with `reconcile_stalled_verifications(req, db)`.

#### 3.3 Live Employee Status Endpoint *(architectural call on exact schema & semantics)*
- **`backend/app/schemas/document_verification.py`** (and re-exported in `backend/app/schemas/__init__.py`):
  - `DocumentVerificationStatusItem`: `document_id: UUID`, `document_type: DocumentType`, `status: str`, `verdict: Optional[str] = None`, `detected_subtype: Optional[str] = None`, `error_message: Optional[str] = None`.
  - `VerificationStatusResponse` (mirroring `OcrStatusResponse`): `request_id: UUID`, `request_status: RequestStatus`, `workflow_id: str`, `run_id: Optional[str] = None`, `workflow_status: str`, `current_stage: Optional[str] = None`, `current_document_id: Optional[UUID] = None`, `current_document_type: Optional[DocumentType] = None`, `current_iteration: Optional[int] = None`, `current_step: Optional[str] = None`, `total_documents: int`, `completed_documents: int`, `pending_documents: int`, `started_at: Optional[datetime] = None`, `closed_at: Optional[datetime] = None`, `documents: List[DocumentVerificationStatusItem] = Field(default_factory=list)`.
- **`GET /api/employee/requests/{id}/verification-status`** (under `employee.router` -> employee-only; customers get `403`):
  - Strictly read-only (no DB writes, mirroring `GET /api/requests/{id}/ocr-status`).
  - For requests without agent-verified documents or not yet submitted, returns `200 OK` with `workflow_status="not_started"`, counts `0`, and `documents=[]`.

---

### 4. Configuration, Docker Compose & Documentation

- **`backend/app/config.py`:**
  - `VERIFICATION_USE_TEMPORAL: bool = True`
  - `TEMPORAL_VERIFICATION_TASK_QUEUE: str = "nileops-verification"`
  - `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES: int = 4`
- **`docker-compose.yml`:**
  - Add `VERIFICATION_USE_TEMPORAL` and `TEMPORAL_VERIFICATION_TASK_QUEUE` to `backend`.
  - Add `TEMPORAL_VERIFICATION_TASK_QUEUE`, `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`, `VERIFIER_PROVIDER`, `VERIFIER_MODEL`, `VERIFIER_BASE_URL`, `VERIFIER_API_KEY`, `VERIFIER_MAX_ITERATIONS`, `VERIFICATION_TIMEOUT_SECONDS`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, `KNOWLEDGE_BASE_DIR`, and `RAG_TOP_K` to `temporal-worker`.
- **`.env.example`, `backend/.env.example`, `TEMPORAL_README.md`:** Document the new verification workflow, queue, toggle, and employee status endpoint.

---

## Testing Strategy (Left to Implementation Plan)

- Unit tests verifying `VerificationState` / message JSON round-trips, stateless tool executors, and that `run_document_verification_agent()` continues passing all existing `test_verification_agent.py` cases unchanged.
- Temporal workflow tests (`backend/tests/test_temporal_verification.py`) using `WorkflowEnvironment.start_time_skipping()` covering:
  - Full dual-document (`proof_of_income` -> `guarantee_proof`) happy path with per-turn/per-tool activities and `income_extracted_fields` handoff.
  - Mid-loop transient retry (turn 2 fails once -> retries only turn 2 without re-running turn 1 or already-executed tools).
  - Mandatory tool-coverage guardrail running skipped core tools as visible Temporal activities.
  - Missing image file (`FileNotFoundError`) producing a clean `completed` + `verdict="rejected"` result via `verify_tool_image_forensics`.
  - Per-document failure isolation (doc 1 fails permanently -> doc 2 still verifies) and workflow-level fatal failure compensation (`fail_pending_verifications`).
  - Live `get_progress` query state transitions.
- Route & reconciliation tests updating `test_document_verification_flow.py`:
  - `POST /submit` rollback + `503` when Temporal fails; `409` on duplicate submit of `PENDING_REVIEW`/`APPROVED`/`REJECTED`.
  - `VERIFICATION_USE_TEMPORAL=False` fallback running in-process without Temporal.
  - `reconcile_stalled_verifications` handling `running`, `terminated`, `NOT_FOUND` (before and after 30s grace window), and `unknown` (before and after ceiling).
  - Employee-only `GET /api/employee/requests/{id}/verification-status` (`200` for employee, `403` for customer).
  - Worker dual-queue startup test in `test_temporal_ocr.py` / `test_temporal_verification.py`.
