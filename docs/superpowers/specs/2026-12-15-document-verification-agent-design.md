# NileOps — AI Document Verification Agent (`proof_of_income` & `guarantee_proof`)

**Date:** 2026-12-15  
**Branch:** `feat/document-verification-agent` (branched from `master`)  
**Status:** Draft awaiting approval

---

## Intent & Why

NileOps currently runs OCR and automated rules on identity and residence documents (`national_id_front`, `national_id_back`, `proof_of_residence`, `birth_certificate`, `guardian_national_id_*`), while `proof_of_income` and `guarantee_proof` are uploaded as static images with zero automated verification. As a result, bank employees must inspect every income and guarantee paper from scratch, and credit card requests (`card_issuance/credit`) can currently receive `auto_approved` based solely on `id_expiry` without checking income or collateral.

This feature adds a **VLM-native AI Document Verification Agent** that mimics how an Egyptian retail bank credit/KYC officer verifies `proof_of_income` and `guarantee_proof` across four on-document layers:

1. **Visual & Formal Authenticity:** Confirming the uploaded image is the expected document type, checking letterhead, official stamp, authorized signature, required undertaking/pledge wording, legibility, and visible tampering cues, paired with deterministic image metadata/quality forensics.
2. **Freshness & Validity:** Verifying issue date recency, non-future dates, employment tenure where applicable, and future maturity/expiry dates.
3. **Internal Math & Policy Consistency:** Verifying salary arithmetic (`basic + allowances ≈ gross`, `gross − deductions ≈ net`), matching written-out Arabic amounts (*التفقيط*) against numeric figures, and checking positive amounts and product thresholds.
4. **Cross-Document Consistency:** Matching 14-digit National ID (when present) and normalized Arabic full name against `national_id_front` (and active `BankAccount` when applicable), plus cross-checking job/employer details.

If anything fails across those four layers, the document is flagged as **AI-rejected** with exact failed reasons. Whether accepted or rejected, the agent produces a **short Arabic explanation paragraph** explaining *why* it accepted or rejected the paper so the bank employee can quickly read it, visually inspect the document, perform out-of-band bank checks (outbound HR phone verification, I-Score, NOSI social insurance, core-banking CD lien verification), and make the final approval or rejection decision.

---

## Goals

- Mimic a real Egyptian bank employee's on-document verification workflow for `proof_of_income` and `guarantee_proof` across all request flows that require them (`account_opening/individual`, `card_issuance/credit`, `kyc_update/full_kyc`).
- Use a **VLM-native tool-calling Verification Agent** (mirroring `backend/app/services/agent/runner.py`) where the Vision-Language Model inspects the document image directly and invokes deterministic Python tools and NileOps's RAG knowledge base — avoiding redundant OCR-wrapper LLM calls.
- Handle real-world Egyptian document variations gracefully (HR salary letters, payslips, bank statements, commercial registers, tax cards, pension statements; CD/TD pledge certificates, salary-transfer undertakings, bank guarantees).
- Guarantee audit-grade accuracy via deterministic tools, mandatory tool-coverage guardrails, and fail-safe verdict enforcement.
- Produce a clear **Accepted / Rejected** verdict, structured per-layer check results, soft warnings, an out-of-band manual check reminder list, and a **short Arabic explanation paragraph** per verified document.
- Keep all AI verification outputs **strictly employee-only** (never exposed via customer APIs, customer UI, or the customer RAG chatbot).
- Block employee Approve/Reject decisions while AI verification is still `pending` or `running` (with a stale-timeout safety valve so hung runs never permanently deadlock decisions).
- Allow employees to manually re-trigger AI verification on a `pending_review` request.

## Non-Goals

- Automating out-of-band external or core-banking checks (outbound HR landline verification, I-Score credit bureau queries, NOSI social insurance verification, core-banking CD encumbrance/lien checks). These remain the human employee's responsibility.
- Fully automated final approval or rejection without human employee review.
- Exposing extracted income or guarantee fields to customers for editing, or showing internal AI forensic/rejection details to customers.
- Multi-page PDF parsing (NileOps uploads validated images via `save_upload`; image uploads remain the contract).
- Extending automated verification to `proof_of_residence` in this phase (the modular `agent_verified_documents` contract makes future expansion straightforward).

## Anti-Goals

- Letting the customer view or edit extracted salary, dates, or guarantee values to bypass verification.
- Introducing a redundant OCR tool that calls the exact same VLM that already receives the document image.
- Letting an LLM perform salary arithmetic, 14-digit National ID comparisons, or date-window math "in its head" without deterministic tools.
- Allowing an LLM to silently skip mandatory verification tools or emit `"accepted"` when a hard deterministic check failed.
- Breaking existing request lifecycles or existing pytest suites (`account_opening`, `card_issuance`, `kyc_update`, customer chat, employee review locking).

## Constraints

- **Core Verification Model (VLM-native):** Uses the project's VLM via LangChain (`Qwen 4` VLM in real usage; `Qwen 3.5 4B` locally for testing). Configurable via optional `VERIFIER_PROVIDER`, `VERIFIER_MODEL`, `VERIFIER_BASE_URL` in `backend/app/config.py` and `get_verifier_llm()` in `backend/app/services/llm/factory.py`, **defaulting to `OCR_PROVIDER` / `OCR_MODEL` / `OCR_BASE_URL`** when unset, plus `VERIFIER_MAX_ITERATIONS` (default `8`) and `VERIFICATION_TIMEOUT_SECONDS` (default `300`).
- **Stack:** FastAPI + Python, SQLAlchemy 2.0 + Alembic (PostgreSQL in production, SQLite in pytest), LangChain (`langchain-ollama` / `langchain-openai`), Pillow (already installed in `backend/requirements.txt`), React + TypeScript + Tailwind + shadcn/ui.
- **Arabic-first:** Must handle Arabic documents (including Arabic-Indic digits `٠-٩`, mixed Arabic/English headers, and written-out Arabic amounts *التفقيط*) and output clear, natural Arabic paragraphs and UI labels.
- **Branch isolation:** All implementation happens on `feat/document-verification-agent` before merging to `master`.

---

## Approaches Considered

| Approach | Summary | Trade-offs | Verdict |
|---|---|---|---|
| **1. Hybrid Deterministic + Structured AI Pipeline** | Fixed sequence: Vision OCR → Vision audit → Python forensics → deterministic rules → LLM summary. | Predictable and low-variance, but rigid across varied real-world income/guarantee document layouts. | Not chosen |
| **2. VLM-Native Tool-Calling Verification Agent** | The VLM receives the uploaded image directly and drives a tool-calling loop over deterministic Python forensics, date, math/policy, cross-document identity, and RAG policy-KB tools, backed by mandatory coverage guardrails and fail-safe verdict enforcement. | Most flexible across varying document formats and closest to how a bank officer works; avoids redundant OCR calls by feeding the image directly to the VLM; guardrails eliminate skipped checks and LLM math hallucinations. | **Selected** |
| **3. Single-Pass Vision LLM Auditor** | Single VLM prompt directly outputting verdict + summary with no deterministic tools. | Minimal code and latency, but unreliable for banking math, exact 14-digit National ID checks, date windows, and image EXIF/metadata forensics. | Not chosen |

---

## Detailed Design

### 1. Request Lifecycle, Timing & Blocking Behavior

#### 1.1 Upload & Initial Processing (`POST /api/requests/{id}/process`)
- `proof_of_income` and `guarantee_proof` keep `ocr_required = False` so they never appear as editable forms on customer `ReviewDataPage`.
- Existing 2-stage OCR runs on identity/residence/birth certificate documents, followed by `validate_request()`.
- **Pre-submit `auto_decision` rule *(architectural call)*:** For requests whose `(request_type, sub_type)` includes any `agent_verified_documents` (`account_opening/individual`, `card_issuance/credit`, `kyc_update/full_kyc`), `process_request_documents()` sets `req.auto_decision = AutoDecision.AUTO_REJECTED` if a standard `auto_reject_rules` rule failed (`id_expiry`, `age_check`, `bank_account_check`), and **`None`** otherwise — never `AUTO_APPROVED` before AI document verification completes. Request sub-types without `agent_verified_documents` (`youth`, `minor`, `prepaid`, `debit`, `id_renewal`, `address_update`) retain existing behavior unchanged.

#### 1.2 Customer Review & Corrections (`PATCH /api/requests/{id}/corrections`)
- Customers continue reviewing/fixing OCR typos on identity and residence documents (`expiry_date` stays locked).
- On `ReviewDataPage`, `proof_of_income` and `guarantee_proof` have no editable fields; `ExtractedDataForm` displays: *"سيتم فحص هذا المستند آلياً بواسطة البنك عند إرسال الطلب للمراجعة."*

#### 1.3 Customer Submission Triggers Verification Agent (`POST /api/requests/{id}/submit`)
- Transitions `req.status = RequestStatus.PENDING_REVIEW`.
- Re-runs deterministic `validate_request(req.id, db)` using the customer's finalized corrected identity fields so any National ID or name typo correction is reflected before cross-checking.
- Checks the request's uploaded documents against `handler.agent_verified_documents`:
  - **If verifiable documents exist:**
    - Creates (or resets) a `DocumentVerification` row per verifiable document with `status = "pending"`, `verdict = None`, `error_message = None`.
    - Sets `req.auto_decision = AutoDecision.AUTO_REJECTED` if any standard `auto_reject_rules` rule failed, else `None`.
    - Enqueues FastAPI `BackgroundTasks` worker `verify_request_documents(req.id)` and returns `200 OK` immediately (customer is not blocked waiting for the VLM).
  - **If no verifiable documents exist:** preserves existing behavior unchanged.

#### 1.4 Background Verification Worker (`verify_request_documents`)
- Tracks in-flight request IDs in `_ACTIVE_VERIFICATION_IDS` (mirroring `_ACTIVE_PROCESSING_IDS` in `services/ocr/extractor.py`).
- Startup recovery hook `recover_stuck_verifications(db)` registered in `app/main.py` lifespan resets any orphaned `pending`/`running` rows to `status = "failed"` with an actionable Arabic retry message.
- Processes verifiable documents sequentially, running `proof_of_income` **before** `guarantee_proof` on `card_issuance/credit` so the guarantee agent can cross-check employer/holder info against extracted income details.
- Persists each `DocumentVerification` record (`status = "completed"`, `verdict`, `detected_subtype`, `summary_ar`, `extracted_fields`, `checks`, `warnings`, `out_of_band_checklist`, `tools_used`, `model_name`). On unhandled error/timeout, sets `status = "failed"` and records `error_message`.
- Recomputes `req.auto_decision` (only while `req.status == RequestStatus.PENDING_REVIEW`):
  - If any standard `auto_reject_rules` rule failed **OR** any `DocumentVerification.verdict == "rejected"` → `AutoDecision.AUTO_REJECTED`.
  - Else if any `DocumentVerification.status != "completed"` (pending, running, or failed) → `None`.
  - Else if all standard `validation_results` passed **AND** all required `DocumentVerification` rows are `completed` with `verdict == "accepted"` → `AutoDecision.AUTO_APPROVED`.
  - Else → `None`.

#### 1.5 Blocking Employee Approval/Rejection While Verification Runs *(User Decision)*
- `POST /api/employee/requests/{id}/verify` checks whether any `DocumentVerification` row on the request has `status in ("pending", "running")`:
  - First runs a stale check (`is_verification_stale(dv)`: not in `_ACTIVE_VERIFICATION_IDS` and `now - dv.updated_at >= settings.VERIFICATION_TIMEOUT_SECONDS`). Any stale rows are transitioned to `status = "failed"` with a timeout message so an orphaned background job never deadlocks employees permanently.
  - If any non-stale verification is still `pending` or `running`, `/verify` returns **`409 Conflict`** with detail `"AI document verification is still in progress. Please wait until verification completes."`.
- Once all rows are `completed` or `failed`, the employee can approve or reject normally (and can also click **Re-verify** if a run failed).

#### 1.6 Employee Manual Re-Verification (`POST /api/employee/requests/{id}/reverify`)
- Requires `UserRole.EMPLOYEE`.
- Enforces already-decided `409 Conflict` check, `PENDING_REVIEW` status check, and Redis review-lock ownership check (same guards as `/verify`).
- Returns `409 Conflict` if a non-stale verification is already actively running for that request.
- Resets verifiable documents' `DocumentVerification` rows to `pending`, refreshes `req.auto_decision` (`AUTO_REJECTED` if a standard auto-reject rule failed, else `None`), enqueues `verify_request_documents(req.id)`, and returns **`202 Accepted`** with the updated `EmployeeRequestResponse`.

---

### 2. Handler Modularity (`RequestTypeHandler`)

Extend `backend/app/services/request_types/base.py`:
- Add `agent_verified_documents: Set[DocumentType] = set()` and `requires_agent_verification(document_type) -> bool`.
- Configure on existing handlers:
  - `AccountOpeningHandler`: `{DocumentType.PROOF_OF_INCOME}` (triggered on `individual`).
  - `CardIssuanceHandler`: `{DocumentType.PROOF_OF_INCOME, DocumentType.GUARANTEE_PROOF}` (triggered on `credit`).
  - `KycUpdateHandler`: `{DocumentType.PROOF_OF_INCOME}` (triggered on `full_kyc`).

---

### 3. VLM-Native Verification Agent Architecture (`backend/app/services/verification/`)

```
                  Uploaded Document Image (proof_of_income / guarantee_proof)
                                           │
                                           ▼
                   ┌──────────────────────────────────────────────┐
                   │   VLM Verification Agent (Qwen 4 / Qwen 3.5) │
                   │   - Sees document image directly in Turn 1   │
                   │   - Reads Arabic/English text & visual cues  │
                   └───────────────────────┬──────────────────────┘
                                           │ tool_calls (LangChain bind_tools)
         ┌─────────────────┬───────────────┼───────────────┬──────────────────┐
         ▼                 ▼               ▼               ▼                  ▼
  run_image_       verify_dates_    verify_math_     cross_check_       search_bank_
  forensics()      and_freshness()  and_policy()     customer_identity() policy_kb()
  (Pillow EXIF,    (Arabic/ASCII    (Salary math,    (NID exact match,   (Existing
   dims, blur)      recency/expiry   التفقيط, LTV     Arabic name match   pgvector
                    /maturity/tenure  thresholds)     + soft job warn)    RAG KB)
         └─────────────────┴───────────────┴───────────────┴──────────────────┘
                                           │
                                           ▼
                   ┌──────────────────────────────────────────────┐
                   │   Deterministic Guardrails & Verdict Engine  │
                   │   - Ensures all 4 core tools executed        │
                   │   - Enforces hard-fail -> verdict="rejected" │
                   │   - Guarantees coherent Arabic summary_ar    │
                   └──────────────────────────────────────────────┘
```

#### 3.1 Agent Inputs & Tool Suite (`tools.py`)
The VLM receives the document image directly as a base64 `image_url` in its initial `HumanMessage` (no redundant OCR tool!), along with `document_type`, `request_type`, `sub_type`, and today's ISO date. It has **5 non-redundant tools** scoped to `(db, request, document, state)`:

1. **`run_image_forensics()`** *(pure Python / Pillow)*:
   - Verifies image readability and minimum dimensions (`>= 300x300` px).
   - Scans EXIF and PNG text metadata for editing software footprints (`Adobe Photoshop`, `GIMP`, `Canva`, `Illustrator`, `PicsArt`, `Snapseed`, `Photopea`, etc.) → flags tampering.
   - Computes edge-variance sharpness/blur heuristic (`PIL.ImageFilter.FIND_EDGES` + `ImageStat`) to flag severely blurry or blank uploads.
2. **`verify_dates_and_freshness(document_subtype, issue_date, expiry_date, maturity_date, hire_date)`** *(pure Python)*:
   - Parses Arabic-Indic & ASCII dates via shared `parse_date()`.
   - Enforces non-future `issue_date` (+1 day timezone tolerance) and subtype-specific freshness/validity rules (see Section 3.2).
3. **`verify_math_and_policy(document_subtype, basic_salary, allowances, gross_salary, deductions, net_salary, written_net_amount_numeric, average_monthly_salary_deposit, guarantee_amount)`** *(pure Python)*:
   - Runs subtype-specific arithmetic and policy threshold checks (see Section 3.2).
4. **`cross_check_customer_identity(holder_name, national_id, job_title, employer_name)`** *(pure Python)*:
   - Reads finalized `national_id_front`, `national_id_back`, active `BankAccount` (when present), and (for `guarantee_proof`) previously extracted `proof_of_income` fields.
   - **National ID (Flexible Fallback — User Decision):**
     - If `national_id` is printed on the document → exact 14-digit normalized match against `national_id_front` (and active `BankAccount.national_id` when present). Any mismatch = **hard `fail`**.
     - If `national_id` is omitted → falls back to strict normalized Arabic full-name match and records a **soft `warn`** noting that the National ID was not printed on the document so the employee should double-check identity.
   - **Arabic Full Name:** Uses shared `normalize_arabic()` (normalizing `أ/إ/آ→ا`, `ة→ه`, `ى→ي`, diacritics, whitespace) to verify full-name consistency against `national_id_front.name`. Clear mismatch = **hard `fail`**.
   - **Job Title / Employer vs. `national_id_back.job`:** Soft comparison → emits **`warn`** if clearly different (never hard `fail`, as Egyptian IDs commonly lag behind job changes).
   - **Guarantee vs. Income Employer Check:** For `salary_transfer_undertaking`, warns if employer differs from extracted `proof_of_income.employer_name`.
5. **`search_bank_policy_kb(query)`** *(existing RAG retriever)*:
   - Calls `retrieve_knowledge()` from `app/services/rag/retriever.py` (with graceful empty-list fallback when embeddings/pgvector are unavailable in offline tests) so the agent can consult `documents_requirements.md`, `cards_guide.md`, `fees_and_limits.md`, and `kyc_policy.md` for edge-case document formats.

#### 3.2 Per-Subtype Deterministic Rules Matrix *(Settled Calls)*

| Document Type | Detected Subtype | Required Formal / Visual Elements | Date / Freshness Rule | Math & Policy Rule |
|---|---|---|---|---|
| `proof_of_income` | `hr_salary_letter` | Letterhead, official stamp, signature | `issue_date` required, ≤ 60 days; `hire_date` not future / not after `issue_date`; warn if tenure < 6 months on `card_issuance/credit` | `net_salary > 0`; if breakdown present: `basic + allowances ≈ gross` and `gross − deductions ≈ net` (tolerance `max(1, 1%)`); if *التفقيط* parsed, matches `net_salary` ±1 EGP |
| `proof_of_income` | `payslip` | Company branding/header, official stamp & signature | `issue_date` required, ≤ 60 days | Same salary breakdown & `net_salary > 0` rules as HR letter |
| `proof_of_income` | `bank_statement` | Bank header/branding (stamp or official digital statement; handwritten signature optional) | Statement date / period end ≤ 90 days | `average_monthly_salary_deposit > 0` (skips basic/allowances/deductions table math) |
| `proof_of_income` | `commercial_register` | Official authority header & stamp | Extract `issue_date` ≤ 90 days (or `expiry_date > today` if present) | Salary math `skipped` |
| `proof_of_income` | `tax_card` | Official authority header & stamp | `expiry_date > today` (5-year validity; does NOT require `issue_date ≤ 90 days`) | Salary math `skipped` |
| `proof_of_income` | `pension_statement` | Authority header & stamp | `issue_date` ≤ 90 days | Positive monthly pension (`net_salary > 0`); breakdown math `skipped` |
| `guarantee_proof` | `cd_pledge` | Bank letterhead, stamp, signature, explicit pledge/freeze clause | `issue_date` ≤ 60 days; `maturity_date` required & strictly `> today` | `guarantee_amount > 0`; 90% LTV ≥ 5,000 EGP (`guarantee_amount >= 5556` EGP per `fees_and_limits.md`) |
| `guarantee_proof` | `salary_transfer_undertaking` | Employer letterhead, stamp, signature, salary-transfer commitment clause | `issue_date` ≤ 60 days (`maturity_date` `skipped`) | Positive monthly salary (`> 0`); CD 5,556 EGP floor `skipped` |
| `guarantee_proof` | `bank_guarantee` | Bank letterhead, stamp, signature, guarantee clause | `issue_date` ≤ 60 days; `maturity_date`/`expiry_date` required & strictly `> today` | `guarantee_amount > 0`; ≥ 5,556 EGP floor (90% ≥ 5,000 EGP) |
| Either | `unknown` / wrong type | `is_expected_document_type == False` | Immediate hard `fail` | Immediate hard `fail` |

All non-applicable checks for a given subtype are recorded as `status: "skipped"` (never false failures).

#### 3.3 Mandatory Guardrails, Verdict Enforcement & Arabic Explanation (`agent.py`)
1. **Final JSON Contract:** On its final turn (no more tool calls), the VLM outputs structured JSON containing:
   - `visual_assessment`: `{ is_expected_document_type, detected_subtype, has_letterhead, has_official_stamp, has_signature, has_required_undertaking_clause, is_legible, is_complete_frame, tampering_suspected, tampering_cues, visual_notes }`
   - `extracted_fields`: normalized key-value dictionary of fields read from the image
   - `verdict`: `"accepted"` | `"rejected"`
   - `summary_ar`: concise 2–5 sentence Arabic explanation paragraph for the employee
   - `out_of_band_checklist`: list of short Arabic reminders for manual employee checks
2. **Mandatory Tool-Coverage Guardrail:** Before finalizing, the runner verifies all 4 deterministic tools (`run_image_forensics`, `verify_dates_and_freshness`, `verify_math_and_policy`, `cross_check_customer_identity`) executed.
   - If the VLM skipped any tool, the runner automatically executes the missing deterministic tool(s) using `doc.file_path` and `extracted_fields` (or nudges the VLM once if `extracted_fields` were empty).
3. **Fail-Safe Verdict Enforcement:**
   - Visual hard fails (`is_expected_document_type == False`, `is_legible == False`, `tampering_suspected == True`, missing required formal elements for the detected subtype), Forensics hard fails (corrupt/tiny/blurry image, editing-software metadata), Date hard fails, Math/Policy hard fails, or Cross-Doc hard fails **force `verdict = "rejected"`** regardless of what the VLM returned.
   - If all deterministic checks pass and the VLM returns `"rejected"` with a grounded visual/policy reason, `"rejected"` is preserved and recorded as an `agent_review` check.
4. **Coherent Arabic Summary Guarantee:**
   - If the runner force-overrode the VLM's verdict (or if `summary_ar` is missing/unparseable), a deterministic Arabic paragraph builder constructs `summary_ar` directly from the recorded checks, extracted fields, and warnings so the explanation paragraph **never** contradicts the verdict.
5. **Default Out-of-Band Checklist:** Merges agent items with standard Egyptian banking reminders per document type (e.g., independent HR landline verification, I-Score & NOSI check for `proof_of_income`; core-banking CD ownership, lien/encumbrance & 6-month rule check for `guarantee_proof`).

---

### 4. Data Model (`document_verifications`)

New model `DocumentVerification` in `backend/app/models/document_verification.py` + Alembic migration `d4e5f6a7b8c9_add_document_verifications.py` (revising `c3d4e5f6a7b8`), using `JSONB().with_variant(JSON, "sqlite")` for full PostgreSQL + SQLite test compatibility:

| Column | Type | Notes |
|---|---|---|
| `id` | UUID (PK) | |
| `document_id` | UUID (FK → `documents.id`, `ON DELETE CASCADE`, unique, indexed) | Latest verification per document |
| `request_id` | UUID (FK → `requests.id`, `ON DELETE CASCADE`, indexed) | |
| `status` | VARCHAR(30) | `pending`, `running`, `completed`, `failed` |
| `verdict` | VARCHAR(20), nullable | `accepted`, `rejected`, or `null` while running/failed |
| `detected_subtype` | VARCHAR(80), nullable | e.g., `hr_salary_letter`, `bank_statement`, `cd_pledge`, `salary_transfer_undertaking` |
| `summary_ar` | TEXT, nullable | Short Arabic paragraph explaining acceptance or rejection |
| `extracted_fields` | JSONB / JSON, nullable | Key fields read from the document |
| `checks` | JSONB / JSON, nullable | Array of `{ layer, name, status, reason, evidence }` |
| `warnings` | JSONB / JSON, nullable | Array of soft warning strings |
| `out_of_band_checklist` | JSONB / JSON, nullable | Array of manual bank verification steps for the employee |
| `tools_used` | JSONB / JSON, nullable | Audit list of tool names executed |
| `model_name` | VARCHAR(150), nullable | VLM identifier used |
| `error_message` | TEXT, nullable | Populated when `status == "failed"` |
| `created_at` | TIMESTAMPTZ | |
| `updated_at` | TIMESTAMPTZ | |

Add `document_verifications` relationship (`cascade="all, delete-orphan"`) on `Request` and `verification` (`uselist=False`, `cascade="all, delete-orphan"`) on `Document`.

---

### 5. API Contracts & Strict Employee-Only Isolation

- **Employee schemas (`backend/app/schemas/document_verification.py` + `EmployeeRequestResponse`):**
  - Add `document_verifications: List[DocumentVerificationResponse] = Field(default_factory=list)` to `EmployeeRequestResponse` (returned by `GET /api/employee/requests`, `GET /api/employee/requests/{id}`, `POST /api/employee/requests/{id}/verify`, and `POST /api/employee/requests/{id}/reverify`).
- **New employee endpoint:**
  - `POST /api/employee/requests/{id}/reverify` (`202 Accepted`) — re-runs the Verification Agent on verifiable documents for a `pending_review` request.
- **Strict Customer Privacy Isolation *(architectural call)*:**
  - `RequestResponse`, `ExtractedDataResponse`, `DocumentResponse`, and customer chat tools (`list_my_requests`, `get_request_details`) **never** include `document_verifications`.
  - On customer endpoints and customer chat tools, for requests whose sub-type requires `agent_verified_documents`, `auto_decision` is computed strictly as `AUTO_REJECTED` if a customer-visible standard `auto_reject_rules` check failed, and `None` otherwise — preventing customers from seeing either a misleading `auto_approved` banner or an unexplained `auto_rejected` caused by employee-only AI fraud flags.

---

### 6. Frontend Changes

- **New component `frontend/src/components/requests/DocumentVerificationCard.tsx`:**
  - Rendered inside `EmployeeRequestDetailPage` when `request.document_verifications` is non-empty.
  - Displays one card per verified document (`proof_of_income`, `guarantee_proof`):
    - Document title, detected subtype badge, and quick `"عرض الصورة"` button focusing that document in the sticky `DocumentViewer`.
    - Prominent verdict badge (`✓ مقبول بالذكاء الاصطناعي`, `✕ مرفوض بالذكاء الاصطناعي`, `◔ جاري الفحص الذكي...` with spinner, or `! تعذر إكمال الفحص`).
    - **Short Arabic AI Explanation Paragraph** prominently displayed in a highlighted summary box.
    - Soft warnings callout (e.g., omitted National ID fallback or ID job title mismatch).
    - Compact key extracted fields strip (holder name, National ID, employer, net salary, issue date / certificate number, guarantee amount, maturity date).
    - Collapsible 4-layer check breakdown (`الفحص البصري`, `جودة وبيانات الصورة`, `التواريخ والحداثة`, `الحسابات والسياسة`, `المطابقة مع المستندات`) + `قائمة التحقق اليدوي للموظف` (out-of-band checklist) + tools audit tag.
  - Header action `"إعادة الفحص الذكي"` calling `POST /api/employee/requests/{id}/reverify` (enabled on `pending_review` when not locked by another employee and not currently running).
- **Employee Review Locking & Blocking (`EmployeeRequestDetailPage`):**
  - Polls every 3 seconds while any `document_verifications` entry has `status === 'pending' || status === 'running'`, stopping automatically once complete or unmounted.
  - Disables **Approve** and **Reject** buttons with a clear info banner (*"جاري الفحص الذكي للمستندات — يرجى الانتظار حتى اكتمال التحقق قبل اتخاذ القرار."*) while verification is in progress.
- **Customer `ExtractedDataForm.tsx`:**
  - Minor copy update when `ocr_required === false` on verifiable documents: *"سيتم فحص هذا المستند آلياً بواسطة البنك عند إرسال الطلب للمراجعة."*

---

### 7. What's Left to the Builder

- Exact prompt wording and iterative tuning in `backend/app/services/verification/prompts.py`, tested against `sample_documents/` (plus negative/tampered test images).
- Verifying VLM multimodal `image_url` + `bind_tools` compatibility on both Ollama (`ChatOllama`) and OpenAI-compatible endpoints (vLLM/DashScope/OpenAI) and adding any provider-specific adapter handling if needed.
- Calibrating the Pillow edge-variance blur threshold in `forensics.py` so legitimate phone scans and synthetic `sample_documents` pass cleanly while genuinely illegible images fail.
- Exact UI layout, accordion styling, and icons matching NileOps's warm parchment, teal, and gold theme.
- Designing fast offline unit and integration tests in `pytest` using scripted fake VLM/chat models so tests run deterministically without live Ollama/network calls.
