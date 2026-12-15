# AI Document Verification Agent (`proof_of_income` & `guarantee_proof`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a VLM-native AI Document Verification Agent for `proof_of_income` and `guarantee_proof` that validates visual authenticity, image forensics, date freshness, arithmetic/policy thresholds, and cross-document identity, outputting an Arabic explanation paragraph and verdict strictly to bank employees while blocking approval/rejection until verification completes.

**Architecture:** Extend `RequestTypeHandler` with `agent_verified_documents`, store verification outputs in a new `document_verifications` table, run a LangChain VLM tool-calling agent (`backend/app/services/verification/`) triggered in the background on `POST /api/requests/{id}/submit`, enforce mandatory tool coverage and deterministic fail-safe verdicts, suppress `auto_approved` and AI flags on customer endpoints/chatbot, block `/verify` while verification is in flight, and render an employee-only `DocumentVerificationCard` with polling on `EmployeeRequestDetailPage`.

**Tech Stack:** FastAPI, SQLAlchemy 2.0, Alembic, PostgreSQL/SQLite, LangChain (`ChatOllama`/`ChatOpenAI`), Pillow, React, TypeScript, Tailwind CSS, pytest.

**Spec:** [docs/superpowers/specs/2026-12-15-document-verification-agent-design.md](../specs/2026-12-15-document-verification-agent-design.md)

## Global Constraints

- **Shell:** Windows PowerShell 5.1 — use `;` (never `&&`) and check `$LASTEXITCODE`.
- **Backend pytest:** Run from `backend` using `.\.venv\Scripts\pytest.exe`.
- **Frontend build:** Run from `frontend` using `npm run build` (`tsc -b && vite build`).
- **Database compatibility:** Use `JSONB().with_variant(JSON, "sqlite")` for JSON columns and normalize naive SQLite `datetime` values to `timezone.utc` before arithmetic.
- **No employee rerun option:** Do NOT add `/reverify` endpoint, rerun hook, or rerun UI button.
- **Branch isolation:** Implement on `feat/document-verification-agent` without modifying `master` or committing `docs/NileOps-Weekly-Report-2026-12-04.pdf`.

## Review Focus

1. **Pre-submit `auto_decision` suppression:** Sub-types with `agent_verified_documents` (`individual`, `credit`, `full_kyc`) must never get `auto_approved` during `pending_correction` or on customer endpoints/chat tools.
2. **Stale-verification deadlock safety:** If a background verification task crashes or exceeds `VERIFICATION_TIMEOUT_SECONDS`, `get_request_detail` and `verify_request` mark stale rows `failed` so employees are never permanently blocked.
3. **Mandatory tool guardrail & fail-safe override:** Even if the VLM skips deterministic tools or outputs `"accepted"` on bad math/dates/NID/EXIF, the runner executes missing tools and forces `verdict = "rejected"` with a coherent Arabic `summary_ar`.
4. **Omitted National ID flexible fallback:** Missing NID on `proof_of_income` or `guarantee_proof` falls back to strict normalized Arabic full-name matching with a soft warning, whereas a mismatched printed NID is a hard failure.
5. **Strict customer isolation:** `RequestResponse`, `ExtractedDataResponse`, `DocumentResponse`, and customer chat tools never expose `document_verifications` or AI fraud reasons.

---

## Tasks

### Task 1: Config, VLM Factory, Arabic Normalization & `RequestTypeHandler` Metadata
- **Files:** `backend/app/config.py`, `backend/app/services/llm/factory.py`, `backend/app/services/validation/helpers.py`, `backend/app/services/rag/retriever.py`, `backend/app/services/request_types/base.py`, `backend/app/services/request_types/account_opening.py`, `backend/app/services/request_types/card_issuance.py`, `backend/app/services/request_types/kyc_update.py`, `backend/app/services/validation/business_rules.py`
- **Test:** `backend/tests/test_verification_config_and_handlers.py`
- [ ] Add `VERIFIER_PROVIDER`, `VERIFIER_MODEL`, `VERIFIER_BASE_URL`, `VERIFIER_MAX_ITERATIONS`, `VERIFICATION_TIMEOUT_SECONDS` to `Settings`.
- [ ] Add `get_verifier_model_name()` and `get_verifier_llm()` (defaulting to `OCR_*`).
- [ ] Add `normalize_arabic()` in `validation/helpers.py` and reuse in `rag/retriever.py`.
- [ ] Add `agent_verified_documents`, `requires_agent_verification()`, `get_agent_verified_documents_for_sub_type()`, `has_agent_verified_documents()`, and updated `compute_auto_decision()` on `RequestTypeHandler` + handlers.
- [ ] Add `compute_customer_visible_auto_decision()` in `business_rules.py`.
- [ ] Write and run `backend/tests/test_verification_config_and_handlers.py`, then commit.

### Task 2: `DocumentVerification` ORM Model, Alembic Migration & Employee-Only Schema
- **Files:** `backend/app/models/document_verification.py`, `backend/app/models/document.py`, `backend/app/models/request.py`, `backend/app/models/__init__.py`, `backend/alembic/versions/d4e5f6a7b8c9_add_document_verifications.py`, `backend/app/schemas/document_verification.py`, `backend/app/schemas/request.py`, `backend/app/schemas/__init__.py`
- **Test:** `backend/tests/test_document_verification_model.py`
- [ ] Create `DocumentVerification` model and relationships on `Document` and `Request`.
- [ ] Create Alembic migration `d4e5f6a7b8c9` (`down_revision = "c3d4e5f6a7b8"`).
- [ ] Create `DocumentVerificationResponse` and add `document_verifications` only to `EmployeeRequestResponse`.
- [ ] Write and run `backend/tests/test_document_verification_model.py`, then commit.

### Task 3: Deterministic Image Forensics & Verification Rules
- **Files:** `backend/app/services/verification/__init__.py`, `backend/app/services/verification/forensics.py`, `backend/app/services/verification/rules.py`
- **Test:** `backend/tests/test_verification_rules.py`
- [ ] Implement `run_image_forensics_check()` (integrity, >=300x300 dimensions, EXIF/PNG editor detection, edge-variance sharpness).
- [ ] Implement `parse_numeric()`, `evaluate_dates_and_freshness()`, `evaluate_math_and_policy()`, `evaluate_customer_identity()`, and `evaluate_visual_assessment()`.
- [ ] Write and run `backend/tests/test_verification_rules.py` covering `sample_documents/` and all subtype edge cases, then commit.

### Task 4: VLM-Native Verification Agent (`prompts.py`, `tools.py`, `agent.py`)
- **Files:** `backend/app/services/verification/prompts.py`, `backend/app/services/verification/tools.py`, `backend/app/services/verification/agent.py`
- **Test:** `backend/tests/test_verification_agent.py`
- [ ] Write VLM system/user prompts and `DEFAULT_OUT_OF_BAND_CHECKLIST`.
- [ ] Build 5 tools (`run_image_forensics`, `verify_dates_and_freshness`, `verify_math_and_policy`, `cross_check_customer_identity`, `search_bank_policy_kb`) with shared `VerificationState`.
- [ ] Implement `run_document_verification_agent()` with direct base64 image input, tool-calling loop, mandatory 4-tool guardrail, fail-safe verdict enforcement, and deterministic Arabic summary fallback.
- [ ] Write and run `backend/tests/test_verification_agent.py` using fake VLM models, then commit.

### Task 5: Background Service, Lifecycle Integration, Privacy Isolation & Blocking `/verify`
- **Files:** `backend/app/services/verification/service.py`, `backend/app/main.py`, `backend/app/services/ocr/extractor.py`, `backend/app/api/routes/requests.py`, `backend/app/services/agent/tools.py`, `backend/app/api/routes/employee.py`
- **Test:** `backend/tests/test_document_verification_flow.py`
- [ ] Implement `verify_request_documents`, `enqueue_request_verifications`, `is_verification_stale`, `mark_stale_verifications_failed`, and `recover_stuck_verifications`.
- [ ] Wire startup recovery in `main.py`, `sub_type` in `extractor.py`, submit background task + customer `auto_decision` isolation in `requests.py` and `agent/tools.py`, and blocking `409 Conflict` + serialization in `employee.py` (without `/reverify`).
- [ ] Write and run `backend/tests/test_document_verification_flow.py` and full `pytest`, then commit.

### Task 6: Frontend Employee Verification UI & Customer Copy
- **Files:** `frontend/src/types/index.ts`, `frontend/src/lib/constants.ts`, `frontend/src/components/requests/DocumentVerificationCard.tsx`, `frontend/src/pages/employee/RequestDetailPage.tsx`, `frontend/src/components/requests/ExtractedDataForm.tsx`
- [ ] Add TypeScript types and Arabic labels.
- [ ] Create `DocumentVerificationCard.tsx` (without any rerun button).
- [ ] Add 3-second polling and disabled Approve/Reject guard in `RequestDetailPage.tsx` while verification is `pending`/`running`.
- [ ] Update `ExtractedDataForm.tsx` copy for verifiable non-OCR documents.
- [ ] Run `npm run build` in `frontend/` and commit.

### Task 7: Final Full-Suite Verification
- [ ] Run `cd backend; .\.venv\Scripts\pytest.exe -v` (all tests pass).
- [ ] Run `cd frontend; npm run build` (0 errors).
- [ ] Check `git status` and `git log --oneline -n 10`.
