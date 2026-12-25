# Temporal Document Verification Workflow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Migrate the AI Document Verification Agent (`proof_of_income` and `guarantee_proof`) from FastAPI `BackgroundTasks` to a fine-grained Temporal workflow (`DocumentVerificationWorkflow`) running on a dedicated task queue (`nileops-verification`) inside the existing Temporal worker process, while keeping `backend/app/services/verification/` completely free of Temporal imports.

**Architecture:** Refactor `backend/app/services/verification/tools.py` and `agent.py` into pure, JSON-serializable, Temporal-free step functions (`build_verification_context`, `run_verifier_llm_turn`, 5 stateless tool executors, `apply_tool_state_update`, `finalize_document_verification`) shared by both the existing in-process `run_document_verification_agent()` and a new `DocumentVerificationWorkflow` with per-turn and named per-tool activities in `backend/app/temporal/verification_activities.py` and `verification_workflows.py`. Host both `nileops-ocr` and `nileops-verification` workers concurrently in `backend/app/temporal/worker.py`, wire `POST /api/requests/{id}/submit` with rollback + `503` on Temporal failure, replace in-process stale recovery with Temporal-aware reconciliation in `routes/employee.py`, and add read-only employee-only `GET /api/employee/requests/{id}/verification-status`.

**Tech Stack:** Python 3.12+, FastAPI, SQLAlchemy 2.0 (PostgreSQL prod / SQLite pytest), `temporalio==1.9.*`, LangChain (`langchain-core`, `langchain-ollama`, `langchain-openai`), Pillow, pytest.

**Spec:** [2026-12-25-temporal-document-verification-design.md](file:///d:/Study_2/Projects/NileOps-Fouda/docs/superpowers/specs/2026-12-25-temporal-document-verification-design.md)

## Global Constraints

- Zero `temporalio` or `app.temporal` imports anywhere inside `backend/app/services/verification/`.
- No toggle flag (`VERIFICATION_USE_TEMPORAL` must NOT exist); clean separation between `services/verification/` and `temporal/` is the reversibility boundary.
- Base64-encoded document images must NEVER be placed in Temporal workflow state, activity arguments, or event history; `run_verifier_llm_turn` reads bytes from S3 (`read_document_bytes`) and injects the `image_url` data URI only onto the first `user` message at LLM invocation time.
- Inside `@workflow.run`, never call `date.today()`, `datetime.now()`, or non-deterministic randomness/UUIDs; use `workflow.now().date().isoformat()`.
- Preserve existing `TEMPORAL_TASK_QUEUE=nileops-ocr` default and all existing OCR/non-verifiable request flows (`youth`, `minor`, `prepaid`, `debit`, `id_renewal`, `address_update`) and strict customer isolation.
- All pytest commands run from `backend/` using `.venv\Scripts\python.exe -m pytest` (Windows PowerShell; never use `&&` chaining).

## Review Focus

1. **Multi-turn message deserialization with nudge turns:** When `deserialize_messages` converts a conversation containing multiple `user` messages (initial prompt + Arabic guardrail nudge), the base64 `image_url` block must attach ONLY to the first `user` message and never duplicate onto later `user` messages. *(Pinned in Task 2)*
2. **Hallucinated/extra kwargs in VLM tool calls:** If the VLM passes unexpected extra keys (e.g., `"currency": "EGP"`) or omits optional keys inside `tool_calls[i]["args"]`, `verify_tool_*` activities must filter to known parameters instead of failing with `TypeError`. *(Pinned in Task 3)*
3. **Workflow resume after partial document completion:** If `proof_of_income` already committed `status="completed"` before a retry/restart, `fetch_pending_verifications` must skip re-verifying `proof_of_income` AND still return its saved `extracted_fields` as `existing_income_extracted_fields` for `guarantee_proof`. *(Pinned in Task 3)*
4. **Unknown tool name emitted by VLM:** If the VLM calls an unknown tool name inside `DocumentVerificationWorkflow`, the workflow must append a `{"role": "tool", ..., "content": '{"error": "Unknown tool: ..."}'}` message locally and continue the loop rather than crashing. *(Pinned in Task 4)*
5. **Commit-before-start race and Temporal outage in employee reconciliation:** Within 30 seconds of `dv.updated_at`, `get_verification_workflow_status` returning `None` (`NOT_FOUND`) must NOT mark rows `failed`; and when `workflow_status == "unknown"`, rows must NOT be marked `failed` until `max(settings.VERIFICATION_TIMEOUT_SECONDS * 3, 900)` seconds have elapsed. *(Pinned in Task 6)*

---

## File Structure

- **Modify:** `backend/app/services/verification/tools.py` — `VerificationState` JSON serialization, `get_reference_identity`, `get_verification_tool_definitions`, 5 stateless tool executors, `apply_tool_state_update`.
- **Modify:** `backend/app/services/verification/agent.py` — JSON message helpers, `build_verification_context`, `run_verifier_llm_turn`, `finalize_document_verification`, thin in-process `run_document_verification_agent`.
- **Modify:** `backend/app/services/verification/service.py` — remove obsolete in-process stale/startup recovery helpers (`_ACTIVE_VERIFICATION_IDS`, `is_verification_stale`, `mark_stale_verifications_failed`, `recover_stuck_verifications`).
- **Create:** `backend/app/temporal/verification_activities.py` — 12 synchronous Temporal activities + `ALL_VERIFICATION_ACTIVITIES`.
- **Create:** `backend/app/temporal/verification_workflows.py` — `DocumentVerificationWorkflow` with live `get_progress` query, per-turn/per-tool loop, guardrail activities, and compensation.
- **Modify:** `backend/app/config.py` — add `TEMPORAL_VERIFICATION_TASK_QUEUE` and `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`.
- **Modify:** `backend/app/temporal/client.py` — add `verification_workflow_id`, `start_verification_workflow`, `get_verification_workflow_status`.
- **Modify:** `backend/app/temporal/worker.py` — run `ocr_worker` and `verification_worker` concurrently on one `Client`.
- **Modify:** `backend/app/schemas/document_verification.py` & `backend/app/schemas/__init__.py` — add & export `DocumentVerificationStatusItem`, `VerificationStatusResponse`.
- **Modify:** `backend/app/main.py` — remove `recover_stuck_verifications` from `lifespan`.
- **Modify:** `backend/app/api/routes/requests.py` — guard duplicate `/submit`, start Temporal verification workflow, rollback + `503` on failure.
- **Modify:** `backend/app/api/routes/employee.py` — add `reconcile_stalled_verifications` and read-only `GET /api/employee/requests/{id}/verification-status`.
- **Modify:** `docker-compose.yml`, `.env.example`, `backend/.env.example`, `TEMPORAL_README.md` — wire worker env vars and document verification workflow.
- **Create:** `backend/tests/test_verification_steps.py`, `backend/tests/test_temporal_verification.py`.
- **Modify:** `backend/tests/test_document_verification_flow.py`.

---

### Task 1: Stateless Verification Tools & Serializable State

**Files:**
- Modify: `backend/app/services/verification/tools.py`
- Test: `backend/tests/test_verification_steps.py` (create)

**Interfaces:**
- Consumes: existing `run_image_forensics_check`, `evaluate_dates_and_freshness`, `evaluate_math_and_policy`, `evaluate_customer_identity`, `retrieve_knowledge`.
- Produces (in `app.services.verification.tools`):
  - `VerificationState.to_dict(self) -> dict[str, Any]`
  - `VerificationState.from_dict(cls, data: dict[str, Any]) -> VerificationState`
  - `get_reference_identity(db: Session, request: Request) -> dict[str, Optional[str]]` (keys: `ref_name`, `ref_nid`, `ref_job`, `account_nid`)
  - `get_verification_tool_definitions() -> list` (5 LangChain tools with exact names: `run_image_forensics`, `verify_dates_and_freshness`, `verify_math_and_policy`, `cross_check_customer_identity`, `search_bank_policy_kb`)
  - `execute_forensics_tool(file_path: str) -> dict[str, Any]` (returns `{"output": dict, "state_update": dict}`)
  - `execute_dates_tool(document_type: DocumentType | str, request_type: str, sub_type: Optional[str], today_iso: Optional[str], document_subtype: str, issue_date: Optional[str] = None, expiry_date: Optional[str] = None, maturity_date: Optional[str] = None, hire_date: Optional[str] = None) -> dict[str, Any]`
  - `execute_math_tool(document_type: DocumentType | str, document_subtype: str, basic_salary=None, allowances=None, gross_salary=None, deductions=None, net_salary=None, written_net_amount_numeric=None, average_monthly_salary_deposit=None, guarantee_amount=None) -> dict[str, Any]`
  - `execute_identity_tool(reference_identity: dict[str, Optional[str]], income_employer_name: Optional[str] = None, holder_name: Optional[str] = None, national_id: Optional[str] = None, job_title: Optional[str] = None, employer_name: Optional[str] = None, document_subtype: Optional[str] = None, fallback_subtype: Optional[str] = None) -> dict[str, Any]`
  - `execute_kb_search_tool(db: Session, query: str, embeddings: Optional[Any] = None) -> dict[str, Any]`
  - `apply_tool_state_update(state_dict: dict[str, Any], tool_name: str, state_update: dict[str, Any]) -> dict[str, Any]`

- [ ] **Step 1: Write failing unit tests for state serialization, stateless tool executors, and `apply_tool_state_update`**

Create `backend/tests/test_verification_steps.py` with tests:
```python
from datetime import date
from unittest.mock import patch

from app.models.enums import DocumentType
from app.services.verification.tools import (
    VerificationState,
    apply_tool_state_update,
    execute_dates_tool,
    execute_forensics_tool,
    execute_identity_tool,
    execute_kb_search_tool,
    execute_math_tool,
    get_verification_tool_definitions,
)


def test_verification_state_round_trip_dict():
    original = VerificationState(
        tools_used=["run_image_forensics", "verify_dates_and_freshness"],
        forensics_checks=[{"layer": "forensics", "name": "image_integrity", "status": "pass", "reason": "ok"}],
        dates_warnings=["soft warn"],
        tool_extracted_fields={"issue_date": "2026-12-01", "net_salary": 25000},
        detected_subtype="hr_salary_letter",
        forensics_ran=True,
        dates_ran=True,
        kb_sources=["kyc_policy.md"],
    )
    restored = VerificationState.from_dict(original.to_dict())
    assert restored.to_dict() == original.to_dict()


def test_tool_definitions_expose_all_five_tool_names():
    names = [t.name for t in get_verification_tool_definitions()]
    assert names == [
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
        "search_bank_policy_kb",
    ]


def test_stateless_tools_and_apply_state_update(db_session):
    state = VerificationState().to_dict()

    f_res = execute_forensics_tool("missing_file_xyz.png")
    state = apply_tool_state_update(state, "run_image_forensics", f_res["state_update"])
    assert state["forensics_ran"] is True
    assert state["forensics_checks"][0]["status"] == "fail"

    d_res = execute_dates_tool(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        request_type="card_issuance",
        sub_type="credit",
        today_iso="2026-12-15",
        document_subtype="hr_salary_letter",
        issue_date="2026-12-01",
    )
    state = apply_tool_state_update(state, "verify_dates_and_freshness", d_res["state_update"])
    assert state["dates_ran"] is True
    assert state["detected_subtype"] == "hr_salary_letter"
    assert state["tool_extracted_fields"]["issue_date"] == "2026-12-01"

    m_res = execute_math_tool(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        document_subtype="hr_salary_letter",
        basic_salary=20000,
        allowances=5000,
        gross_salary=25000,
        deductions=2000,
        net_salary=23000,
    )
    state = apply_tool_state_update(state, "verify_math_and_policy", m_res["state_update"])
    assert state["math_ran"] is True
    assert state["tool_extracted_fields"]["net_salary"] == 23000

    i_res = execute_identity_tool(
        reference_identity={
            "ref_name": "محمد محمد أحمد حسنين",
            "ref_nid": "29810150101235",
            "ref_job": "مهندس برمجيات",
            "account_nid": None,
        },
        holder_name="محمد محمد أحمد حسنين",
        national_id="29810150101235",
        document_subtype="hr_salary_letter",
    )
    state = apply_tool_state_update(state, "cross_check_customer_identity", i_res["state_update"])
    assert state["identity_ran"] is True

    with patch("app.services.verification.tools.retrieve_knowledge", side_effect=RuntimeError("offline")):
        kb_res = execute_kb_search_tool(db_session, "إثبات الدخل")
    state = apply_tool_state_update(state, "search_bank_policy_kb", kb_res["state_update"])
    assert kb_res["output"] == {"results": []}
    assert state["tools_used"] == [
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
        "search_bank_policy_kb",
    ]
```

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_verification_steps.py -v`
Expected: FAIL with `ImportError` for the new functions in `app.services.verification.tools`.

- [ ] **Step 3: Implement stateless tools and state serialization in `backend/app/services/verification/tools.py`**

Implement `VerificationState.to_dict` / `from_dict`, `get_reference_identity` (keep `_get_reference_identity` delegating or returning the 4-tuple for compatibility), `get_verification_tool_definitions` (defining the 5 LangChain `@tool` stubs with identical docstrings & type annotations so `.bind_tools(...)` produces the exact same JSON schemas), the 5 `execute_*_tool` functions (converting `today_iso: Optional[str]` via `date.fromisoformat(today_iso)` when present), and `apply_tool_state_update` (returning a fresh copy of `state_dict` with updated `tools_used`, checks/warnings/flags, `detected_subtype`, `tool_extracted_fields`, `kb_sources`). Refactor `build_verification_tools` to delegate to the 5 stateless executors + `apply_tool_state_update` so `VerificationState` mutates identically. Keep `retrieve_knowledge` imported at module level in `tools.py` so existing patches on `app.services.verification.tools.retrieve_knowledge` still work.

- [ ] **Step 4: Run tests to verify they pass**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_verification_steps.py tests/test_verification_agent.py tests/test_verification_rules.py -v`
Expected: PASS (all tests green).

- [ ] **Step 5: Commit**

```powershell
git add backend/app/services/verification/tools.py backend/tests/test_verification_steps.py
git commit -m "refactor(verification): extract stateless tool executors and serializable state"
```

---

### Task 2: Temporal-Free Agent Step Functions & Service Cleanup

**Files:**
- Modify: `backend/app/services/verification/agent.py`
- Modify: `backend/app/services/verification/service.py`
- Test: `backend/tests/test_verification_steps.py`

**Interfaces:**
- Consumes: Task 1 exports from `app.services.verification.tools`.
- Produces (in `app.services.verification.agent`):
  - `VerificationAgentResult.to_dict(self) -> dict[str, Any]`
  - `extract_json_dict(raw_content: Any) -> dict[str, Any]`
  - `deserialize_messages(raw_messages: list[dict[str, Any]], image_data_url: str) -> list[BaseMessage]`
  - `serialize_ai_message(ai_msg: Any) -> dict[str, Any]` (returns `{"content": str, "tool_calls": list[dict[str, Any]]}`)
  - `build_verification_context(db: Session, request: Request, document: Document, income_extracted_fields: Optional[dict[str, Any]] = None, today_iso: Optional[str] = None) -> dict[str, Any]` (keys: `request_id`, `document_id`, `document_type`, `file_path`, `mime_type`, `request_type`, `sub_type`, `today_iso`, `reference_identity`, `income_employer_name`, `model_name`, `initial_messages`)
  - `run_verifier_llm_turn(file_path: str, mime_type: str, messages: list[dict[str, Any]], bind_tools: bool = True, llm: Optional[Any] = None) -> dict[str, Any]` (returns `{"file_missing": bool, "content": str, "tool_calls": list[dict[str, Any]]}`)
  - `finalize_document_verification(document_type: DocumentType | str, state_dict: dict[str, Any], parsed_final: dict[str, Any], model_name: str) -> VerificationAgentResult`
  - `NUDGE_MISSING_TOOLS_AR: str` (shared Arabic nudge constant so direct driver and Temporal workflow use identical text)
- Produces (in `app.services.verification.service`):
  - Keeps `STALE_VERIFICATION_MSG`, `_select_verifiable_documents`, `enqueue_request_verifications`, `verify_request_documents`.
  - Removes `_ACTIVE_VERIFICATION_IDS`, `INTERRUPTED_VERIFICATION_MSG`, `is_verification_stale`, `mark_stale_verifications_failed`, `recover_stuck_verifications`.

- [ ] **Step 1: Add failing tests for message deserialization (Review Focus #1), step functions, and zero-Temporal-imports boundary**

Append to `backend/tests/test_verification_steps.py`:
```python
from pathlib import Path
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from app.services.verification.agent import (
    deserialize_messages,
    finalize_document_verification,
    run_verifier_llm_turn,
    serialize_ai_message,
)
from app.services.verification import service as verification_service


def test_deserialize_messages_attaches_image_only_to_first_user_message():
    raw = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "first prompt"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "run_image_forensics", "args": {}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "run_image_forensics", "content": '{"passed": true}'},
        {"role": "user", "content": "nudge prompt"},
    ]
    lc = deserialize_messages(raw, "data:image/png;base64,AAA")
    assert isinstance(lc[0], SystemMessage)
    assert isinstance(lc[1], HumanMessage)
    assert lc[1].content == [
        {"type": "text", "text": "first prompt"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]
    assert isinstance(lc[2], AIMessage)
    assert lc[2].tool_calls[0]["name"] == "run_image_forensics"
    assert isinstance(lc[3], ToolMessage)
    assert lc[3].tool_call_id == "c1"
    # Second user message (nudge) must remain text-only with NO duplicated base64 image
    assert isinstance(lc[4], HumanMessage)
    assert lc[4].content == "nudge prompt"


def test_run_verifier_llm_turn_returns_file_missing_without_invoking_llm():
    class FailLLM:
        def bind_tools(self, tools):
            raise AssertionError("LLM should not be called when file is missing")

    res = run_verifier_llm_turn("nonexistent/file.png", "image/png", [], llm=FailLLM())
    assert res == {"file_missing": True, "content": "", "tool_calls": []}


def test_verification_package_has_zero_temporal_imports_and_no_stale_helpers():
    verif_dir = Path(__file__).resolve().parent.parent / "app" / "services" / "verification"
    for py_file in verif_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "temporalio" not in text, f"Found temporalio import in {py_file.name}"
        assert "app.temporal" not in text, f"Found app.temporal import in {py_file.name}"

    assert not hasattr(verification_service, "_ACTIVE_VERIFICATION_IDS")
    assert not hasattr(verification_service, "recover_stuck_verifications")
    assert not hasattr(verification_service, "mark_stale_verifications_failed")
```

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_verification_steps.py -v`
Expected: FAIL with `ImportError` / missing helpers and existing stale functions in `service.py`.

- [ ] **Step 3: Implement agent step functions in `agent.py` and clean up `service.py`**

In `backend/app/services/verification/agent.py`:
- Add `to_dict()` on `VerificationAgentResult` (using `dataclasses.asdict`).
- Export `extract_json_dict` (keep `_extract_json_dict = extract_json_dict`), `NUDGE_MISSING_TOOLS_AR`, `deserialize_messages`, `serialize_ai_message`, `build_verification_context`, `run_verifier_llm_turn`, and `finalize_document_verification`.
- In `run_verifier_llm_turn`: read bytes via `read_document_bytes(file_path)` (returning `{"file_missing": True, "content": "", "tool_calls": []}` on `FileNotFoundError`), encode `data:{mime_type};base64,{b64}`, call `deserialize_messages(messages, data_url)`, invoke `(active_llm.bind_tools(get_verification_tool_definitions()) if bind_tools else active_llm).invoke(lc_messages)`, and return `{"file_missing": False, **serialize_ai_message(ai_msg)}`.
- Refactor `run_document_verification_agent(...)` to use `build_verification_context`, `run_verifier_llm_turn`, the 5 stateless tool executors + `apply_tool_state_update`, and `finalize_document_verification` (handling `file_missing` via `execute_forensics_tool` -> `finalize_document_verification`, preserving exact nudge, guardrail, and fallback behaviors).

In `backend/app/services/verification/service.py`:
- Delete `_ACTIVE_VERIFICATION_IDS`, `INTERRUPTED_VERIFICATION_MSG`, `is_verification_stale`, `mark_stale_verifications_failed`, and `recover_stuck_verifications`.
- Remove `_ACTIVE_VERIFICATION_IDS.add/discard` from `verify_request_documents`.

- [ ] **Step 4: Run tests to verify they pass**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_verification_steps.py tests/test_verification_agent.py tests/test_verification_rules.py -v`
Expected: PASS (all tests green; existing `test_verification_agent.py` passes with zero modifications).

- [ ] **Step 5: Commit**

```powershell
git add backend/app/services/verification/agent.py backend/app/services/verification/service.py backend/tests/test_verification_steps.py
git commit -m "refactor(verification): decouple agent step functions and drop in-process recovery helpers"
```

---

### Task 3: Verification Temporal Activities

**Files:**
- Create: `backend/app/temporal/verification_activities.py`
- Test: `backend/tests/test_temporal_verification.py` (create)

**Interfaces:**
- Consumes: Task 1 & Task 2 functions from `app.services.verification.{tools,agent,service}`, `SessionLocal` from `app.database`, `compute_auto_decision` from `app.services.validation.business_rules`.
- Produces (in `app.temporal.verification_activities`):
  - `fetch_pending_verifications(request_id: str) -> dict[str, Any]` (`{"documents": list[dict[str, str]], "existing_income_extracted_fields": Optional[dict[str, Any]]}`)
  - `prepare_verification_document(request_id: str, document_id: str, income_extracted_fields: Optional[dict[str, Any]], today_iso: str) -> dict[str, Any]`
  - `run_verifier_llm_turn_activity(file_path: str, mime_type: str, messages: list[dict[str, Any]], bind_tools: bool = True) -> dict[str, Any]`
  - `verify_tool_image_forensics(file_path: str) -> dict[str, Any]`
  - `verify_tool_dates_and_freshness(document_type: str, request_type: str, sub_type: Optional[str], today_iso: str, args: dict[str, Any]) -> dict[str, Any]`
  - `verify_tool_math_and_policy(document_type: str, args: dict[str, Any]) -> dict[str, Any]`
  - `verify_tool_customer_identity(reference_identity: dict[str, Optional[str]], income_employer_name: Optional[str], fallback_subtype: Optional[str], args: dict[str, Any]) -> dict[str, Any]`
  - `verify_tool_search_policy_kb(query: str) -> dict[str, Any]`
  - `save_document_verification_result(request_id: str, document_id: str, document_type: str, model_name: str, state_dict: dict[str, Any], parsed_final: dict[str, Any]) -> dict[str, Any]`
  - `mark_single_document_verification_failed(request_id: str, document_id: str, error_message: str) -> None`
  - `finalize_verification_request(request_id: str) -> Optional[str]`
  - `fail_pending_verifications(request_id: str, error_message: str) -> int`
  - `ALL_VERIFICATION_ACTIVITIES: list` (all 12 activities)

- [ ] **Step 1: Write failing activity unit tests (including Review Focus #2 and #3)**

Create `backend/tests/test_temporal_verification.py` with tests covering:
- `test_fetch_pending_verifications_orders_income_first_and_skips_completed_preserving_income_fields` (Review Focus #3): seed credit card request with `proof_of_income` already `completed` (with `extracted_fields={"employer_name": "شركة النيل"}`) and `guarantee_proof` `pending`; assert `fetch_pending_verifications` returns only `guarantee_proof` AND `existing_income_extracted_fields == {"employer_name": "شركة النيل"}`.
- `test_prepare_verification_document_marks_running_and_returns_context`: assert DB row transitions to `"running"` and returned context contains `initial_messages` without `"base64"`.
- `test_tool_activities_ignore_unexpected_vlm_kwargs` (Review Focus #2): call `verify_tool_dates_and_freshness`, `verify_tool_math_and_policy`, and `verify_tool_customer_identity` with extra unexpected keys (e.g. `"currency": "EGP"`, `"extra_junk": 123`) in `args`; assert they succeed cleanly without raising `TypeError`.
- `test_run_verifier_llm_turn_activity_wraps_value_error_non_retryable`: patch `run_verifier_llm_turn` to raise `ValueError("bad provider")`; assert `ApplicationError` with `non_retryable is True`.
- `test_save_finalize_and_fail_pending_activities`: verify `save_document_verification_result` persists all columns + `status="completed"`, `finalize_verification_request` updates `req.auto_decision`, and `fail_pending_verifications` marks only `pending`/`running` rows as `failed` without touching already-`completed` rows.

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.temporal.verification_activities'`.

- [ ] **Step 3: Implement `backend/app/temporal/verification_activities.py`**

Implement all 12 `@activity.defn` synchronous functions using `SessionLocal()` (closed in `finally`, rolled back on exception):
- In `verify_tool_dates_and_freshness`, `verify_tool_math_and_policy`, and `verify_tool_customer_identity`: explicitly extract only known keys from `args` (with safe defaults like `args.get("document_subtype") or "unknown"`) so unexpected VLM kwargs never trigger `TypeError`.
- In `prepare_verification_document`: raise non-retryable `ApplicationError` if `Request` or `Document` is missing.
- In `fail_pending_verifications`: update only rows with `status in ("pending", "running")` to `status="failed"`, `error_message=error_message`, recompute `req.auto_decision` if `req.status == RequestStatus.PENDING_REVIEW`, commit, and return count.
- Export `ALL_VERIFICATION_ACTIVITIES`.

- [ ] **Step 4: Run tests to verify they pass**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add backend/app/temporal/verification_activities.py backend/tests/test_temporal_verification.py
git commit -m "feat(temporal): add fine-grained document verification activities"
```

---

### Task 4: Verification Temporal Workflow

**Files:**
- Create: `backend/app/temporal/verification_workflows.py`
- Test: `backend/tests/test_temporal_verification.py`

**Interfaces:**
- Consumes: Task 3 activities in `app.temporal.verification_activities`, `VerificationState`, `apply_tool_state_update` from `app.services.verification.tools`, `extract_json_dict`, `NUDGE_MISSING_TOOLS_AR` from `app.services.verification.agent`, `settings` from `app.config`.
- Produces (in `app.temporal.verification_workflows`):
  - `@workflow.defn class DocumentVerificationWorkflow`:
    - `@workflow.query def get_progress(self) -> dict[str, Any]` returning keys: `stage`, `total_documents`, `completed_documents`, `current_document_id`, `current_document_type`, `current_iteration`, `current_step`, `failed_documents`
    - `@workflow.run async def run(self, request_id: str) -> dict[str, Any]` returning `{"request_id": str, "auto_decision": Optional[str], "processed_documents": int, "failed_documents": dict[str, str]}`

- [ ] **Step 1: Write failing Temporal workflow integration tests using `WorkflowEnvironment.start_time_skipping()`**

Append to `backend/tests/test_temporal_verification.py`:
1. `test_verification_workflow_dual_document_happy_path`: credit card request (`proof_of_income` + `guarantee_proof`); fake `run_verifier_llm_turn` returns tool calls on turn 1 and final accepted/rejected JSON on turn 2; verify `proof_of_income` runs first, its `extracted_fields` are passed to `prepare_verification_document` for `guarantee_proof`, both `DocumentVerification` rows are `completed`, `Request.auto_decision` is updated, and `handle.query(DocumentVerificationWorkflow.get_progress)` ends with `stage == "completed"`.
2. `test_verification_workflow_mid_loop_retry_does_not_rerun_earlier_turns`: turn 1 succeeds with 4 tool calls; turn 2 raises `ConnectionError` on attempt 1 and returns final JSON on attempt 2; assert turn 1 + each of the 4 tool calls ran **once** while turn 2 ran **twice**.
3. `test_verification_workflow_guardrail_runs_skipped_tools_as_activities`: VLM skips all tools and returns `"verdict": "accepted"` directly on a Photoshop-EXIF image; assert workflow executes the 4 missing `verify_tool_*` activities as guardrails and persists `verdict == "rejected"` with `metadata_tampering` failed.
4. `test_verification_workflow_missing_file_rejects_cleanly`: VLM turn returns `{"file_missing": True, "content": "", "tool_calls": []}`; assert `verify_tool_image_forensics` runs and row is saved `status="completed"`, `verdict="rejected"`.
5. `test_verification_workflow_unknown_tool_call_continues_loop` (Review Focus #4): turn 1 calls `{"id": "x1", "name": "nonexistent_tool", "args": {}}`, turn 2 returns final JSON; assert workflow appends error tool message locally, calls turn 2, and completes without failing.
6. `test_verification_workflow_doc1_permanent_failure_still_verifies_doc2`: `proof_of_income` hits non-retryable `ApplicationError`; assert `proof_of_income` is saved `status="failed"` while `guarantee_proof` still runs and completes, and `finalize_verification_request` runs.
7. `test_verification_workflow_fatal_error_runs_compensation`: `finalize_verification_request` raises non-retryable `ApplicationError`; assert `WorkflowFailureError` is raised AND `fail_pending_verifications` was executed.

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py -k "workflow" -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.temporal.verification_workflows'`.

- [ ] **Step 3: Implement `backend/app/temporal/verification_workflows.py`**

Use `with workflow.unsafe.imports_passed_through():` to import settings, activities, and pure helpers (`VerificationState`, `apply_tool_state_update`, `extract_json_dict`, `NUDGE_MISSING_TOOLS_AR`).
- Define `DB_RETRY_POLICY` (`1s / 2.0 / 10s / 3`), `LLM_RETRY_POLICY` (`2s / 2.0 / 30s / 3`), `TOOL_RETRY_POLICY` (`1s / 2.0 / 5s / 2`), and `_LLM_TIMEOUT_SECONDS = max(getattr(settings, "LLM_TIMEOUT_SECONDS", 120) + 30, 150)`.
- Obtain `today_iso = workflow.now().date().isoformat()` once at the top of `run()`.
- Dispatch each tool call to its dedicated named activity (`run_image_forensics` -> `verify_tool_image_forensics`, `verify_dates_and_freshness` -> `verify_tool_dates_and_freshness`, `verify_math_and_policy` -> `verify_tool_math_and_policy`, `cross_check_customer_identity` -> `verify_tool_customer_identity`, `search_bank_policy_kb` -> `verify_tool_search_policy_kb`). Unknown tool names return `{"error": f"Unknown tool: {tool_name}"}` locally without calling an activity.
- Update `self._stage`, `self._current_document_id`, `self._current_document_type`, `self._current_iteration`, and `self._current_step` (e.g. `"preparing"`, `"llm_turn"`, `f"tool:{tool_name}"`, `"guardrail"`, `"saving"`, `"finalizing"`) throughout execution.
- Enforce one-time nudge, max-iteration final `bind_tools=False` turn, mandatory 4-tool guardrail (executing skipped tools via the same named activities), per-document `ActivityError` isolation, and outer `fail_pending_verifications` compensation.

- [ ] **Step 4: Run tests to verify they pass**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py -v`
Expected: PASS (all activity + workflow tests green).

- [ ] **Step 5: Commit**

```powershell
git add backend/app/temporal/verification_workflows.py backend/tests/test_temporal_verification.py
git commit -m "feat(temporal): add DocumentVerificationWorkflow with per-turn and per-tool activities"
```

---

### Task 5: Config, Temporal Client & Dual-Queue Worker

**Files:**
- Modify: `backend/app/config.py`
- Modify: `backend/app/temporal/client.py`
- Modify: `backend/app/temporal/worker.py`
- Test: `backend/tests/test_temporal_verification.py`

**Interfaces:**
- Consumes: `DocumentVerificationWorkflow` (Task 4), `ALL_VERIFICATION_ACTIVITIES` (Task 3), existing `OcrProcessingWorkflow` and OCR activities.
- Produces:
  - `settings.TEMPORAL_VERIFICATION_TASK_QUEUE: str = "nileops-verification"`
  - `settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES: int = 4`
  - `app.temporal.client.verification_workflow_id(request_id: UUID | str) -> str` (`f"verify-docs-{request_id}"`)
  - `app.temporal.client.start_verification_workflow(request_id: UUID) -> str`
  - `app.temporal.client.get_verification_workflow_status(request_id: UUID) -> Optional[dict[str, Any]]`

- [ ] **Step 1: Write failing tests for config defaults, client helpers, and dual-queue worker construction**

Append to `backend/tests/test_temporal_verification.py`:
- `test_verification_config_and_workflow_id`: assert `settings.TEMPORAL_VERIFICATION_TASK_QUEUE == "nileops-verification"`, `settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES == 4`, and `verification_workflow_id(req_id) == f"verify-docs-{req_id}"`.
- `test_start_verification_workflow_uses_verification_queue_and_execution_timeout`: mock `_get_or_connect_client`, call `start_verification_workflow(req_id)`, assert `client.start_workflow` called with `DocumentVerificationWorkflow.run`, `task_queue=settings.TEMPORAL_VERIFICATION_TASK_QUEUE`, `id=f"verify-docs-{req_id}"`, `id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE`, `id_conflict_policy=WorkflowIDConflictPolicy.FAIL`, and `execution_timeout=timedelta(seconds=max(settings.VERIFICATION_TIMEOUT_SECONDS * 3, 900))`.
- `test_get_verification_workflow_status_handles_not_found_and_running`: mock Temporal handle `describe` + `query(DocumentVerificationWorkflow.get_progress)` for `NOT_FOUND` -> `None` and `RUNNING` -> dict containing `workflow_status == "running"` and progress keys.
- `test_worker_registers_both_ocr_and_verification_queues`: mock `_connect_with_retry` and `Worker` in `app.temporal.worker`, run `run_worker()`, assert `Worker` was constructed twice — once for `settings.TEMPORAL_TASK_QUEUE` with `[OcrProcessingWorkflow]` and once for `settings.TEMPORAL_VERIFICATION_TASK_QUEUE` with `[DocumentVerificationWorkflow]` and all 12 verification activities — and both `.run()` coroutines were awaited.

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py -k "config_and_workflow_id or start_verification_workflow or get_verification_workflow_status or worker_registers_both" -v`
Expected: FAIL with missing attributes/functions.

- [ ] **Step 3: Implement changes in `config.py`, `client.py`, and `worker.py`**

- `backend/app/config.py`: add `TEMPORAL_VERIFICATION_TASK_QUEUE: str = "nileops-verification"` and `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES: int = 4` right next to `TEMPORAL_TASK_QUEUE`.
- `backend/app/temporal/client.py`: add `verification_workflow_id`, `start_verification_workflow`, and `get_verification_workflow_status` mirroring the OCR helpers (using `DocumentVerificationWorkflow.run` and `DocumentVerificationWorkflow.get_progress`).
- `backend/app/temporal/worker.py`: construct both `ocr_worker` and `verification_worker` sharing one `Client` (with separate `ThreadPoolExecutor`s sized to `TEMPORAL_MAX_CONCURRENT_ACTIVITIES` and `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`), set `health_state["ready"] = True`, and await `asyncio.gather(ocr_worker.run(), verification_worker.run())`.

- [ ] **Step 4: Run tests to verify they pass**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_temporal_verification.py tests/test_temporal_ocr.py -v`
Expected: PASS (both OCR and verification Temporal test suites green).

- [ ] **Step 5: Commit**

```powershell
git add backend/app/config.py backend/app/temporal/client.py backend/app/temporal/worker.py backend/tests/test_temporal_verification.py
git commit -m "feat(temporal): add verification client helpers and dual-queue worker"
```

---

### Task 6: FastAPI Routes, Schemas, Startup Cleanup, Reconciliation & Ops Docs

**Files:**
- Modify: `backend/app/schemas/document_verification.py`
- Modify: `backend/app/schemas/__init__.py`
- Modify: `backend/app/main.py`
- Modify: `backend/app/api/routes/requests.py`
- Modify: `backend/app/api/routes/employee.py`
- Modify: `docker-compose.yml`
- Modify: `.env.example`
- Modify: `backend/.env.example`
- Modify: `TEMPORAL_README.md`
- Modify: `backend/tests/test_document_verification_flow.py`

**Interfaces:**
- Consumes: `start_verification_workflow`, `get_verification_workflow_status`, `verification_workflow_id` from `app.temporal.client`; `STALE_VERIFICATION_MSG`, `enqueue_request_verifications` from `app.services.verification.service`.
- Produces:
  - `DocumentVerificationStatusItem`, `VerificationStatusResponse` in `app.schemas.document_verification` (re-exported in `app.schemas.__init__`).
  - `reconcile_stalled_verifications(req: Request, db: Session) -> bool` in `app.api.routes.employee`.
  - `GET /api/employee/requests/{id}/verification-status` (and trailing-slash alias, `include_in_schema=False`) returning `VerificationStatusResponse`.

- [ ] **Step 1: Update & expand `backend/tests/test_document_verification_flow.py` with failing tests (including Review Focus #5)**

Update existing tests in `backend/tests/test_document_verification_flow.py` (replacing obsolete `verify_request_documents` / `recover_stuck_verifications` patches with Temporal workflow start / status mocks) and add tests for:
1. `test_submit_starts_temporal_workflow_and_rolls_back_on_503`:
   - When `start_verification_workflow` raises `RuntimeError("temporal down")`, `POST /api/requests/{id}/submit` returns `503`, `req.status` is restored to `pending_correction`, `req.auto_decision` is restored, and zero `DocumentVerification` rows remain in DB.
   - When `start_verification_workflow` succeeds, returns `200`, `req.status == "pending_review"`, `DocumentVerification` rows are `pending`, and customer endpoints still hide `document_verifications` and `auto_decision`.
2. `test_submit_rejects_duplicate_submission_with_409`:
   - Submitting a request already in `pending_review`, `approved`, or `rejected` returns `409 Conflict` without modifying existing `DocumentVerification` rows.
3. `test_reconcile_stalled_verifications_handles_running_terminated_not_found_and_unknown` (Review Focus #5):
   - `workflow_status == "running"` -> stays `pending`, `POST /verify` returns `409`.
   - `status is None` (`NOT_FOUND`) with `updated_at` 5 seconds ago -> stays `pending` (30s grace window protects against commit-before-start race).
   - `status is None` (`NOT_FOUND`) with `updated_at` 45 seconds ago -> transitions to `failed`, unblocks `POST /verify`.
   - `workflow_status == "unknown"` with `updated_at` 60 seconds ago -> stays `pending`; with `updated_at` 20 minutes ago (> ceiling) -> transitions to `failed`.
   - `workflow_status == "terminated"` with fresh `updated_at` -> immediately transitions to `failed` and unblocks `POST /verify`.
4. `test_employee_verification_status_endpoint_is_read_only_and_employee_only`:
   - Customer calling `GET /api/employee/requests/{id}/verification-status` gets `403`.
   - Employee calling on a credit card request with mocked Temporal progress gets `200` with `workflow_id`, `workflow_status`, `current_stage`, `current_iteration`, `current_step`, counts, and per-document statuses; does NOT mutate DB rows.
   - Employee calling on a non-verifiable (`youth`) request gets `200` with `workflow_status == "not_started"`, `total_documents == 0`, `documents == []`.

- [ ] **Step 2: Run test to verify it fails**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest tests/test_document_verification_flow.py -v`
Expected: FAIL (new endpoint 404, old BackgroundTasks wiring, missing `409`/`503` behavior).

- [ ] **Step 3: Implement route, schema, startup, Docker, and doc updates**

- `backend/app/schemas/document_verification.py` & `backend/app/schemas/__init__.py`: add `DocumentVerificationStatusItem` and `VerificationStatusResponse` (exact fields from spec §3.3) and export both.
- `backend/app/main.py`: remove `recover_stuck_verifications` import and call from `lifespan`, updating the comment to note both OCR and verification recovery are managed by Temporal.
- `backend/app/api/routes/requests.py`:
  - Remove `BackgroundTasks` parameter and `verify_request_documents` import.
  - Lock `Request` row with `with_for_update()` when `db.bind.dialect.name == "postgresql"`.
  - Check status upfront: `PROCESSING` -> `400`; `PENDING_REVIEW`, `APPROVED`, `REJECTED` -> `409`.
  - Capture `previous_status = req.status` and `previous_auto_decision = req.auto_decision`; commit `PENDING_REVIEW` + validations + `enqueue_request_verifications` + `auto_decision`.
  - If `pending_verifications`: call `start_verification_workflow(req.id)`; on `WorkflowAlreadyStartedError` raise `409`; on any other `Exception`, restore `req.status = previous_status`, `req.auto_decision = previous_auto_decision`, delete `DocumentVerification` rows with `request_id == req.id, status == "pending"`, `db.commit()`, and raise `503`.
- `backend/app/api/routes/employee.py`:
  - Implement `reconcile_stalled_verifications(req: Request, db: Session) -> bool` using `get_verification_workflow_status`, `STALE_VERIFICATION_MSG`, and `compute_auto_decision` (exact rules from spec §3.2).
  - Replace `mark_stale_verifications_failed` calls in `get_request_detail` and `verify_request` with `reconcile_stalled_verifications(req, db)`.
  - Add read-only `GET /api/employee/requests/{id}/verification-status` (and trailing slash alias) returning `VerificationStatusResponse`.
- `docker-compose.yml`: add `TEMPORAL_VERIFICATION_TASK_QUEUE` to `backend` and add `TEMPORAL_VERIFICATION_TASK_QUEUE`, `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`, `VERIFIER_PROVIDER`, `VERIFIER_MODEL`, `VERIFIER_BASE_URL`, `VERIFIER_API_KEY`, `VERIFIER_MAX_ITERATIONS`, `VERIFICATION_TIMEOUT_SECONDS`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, `KNOWLEDGE_BASE_DIR`, `RAG_TOP_K` to `temporal-worker`.
- `.env.example`, `backend/.env.example`, `TEMPORAL_README.md`: document `TEMPORAL_VERIFICATION_TASK_QUEUE`, `TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES`, `DocumentVerificationWorkflow`, and `GET /api/employee/requests/{id}/verification-status`.

- [ ] **Step 4: Run full backend test suite to verify zero regressions**

Run (from `backend/`): `.venv\Scripts\python.exe -m pytest -v`
Expected: ALL backend tests PASS with zero failures.

- [ ] **Step 5: Commit**

```powershell
git add backend/app/schemas/document_verification.py backend/app/schemas/__init__.py backend/app/main.py backend/app/api/routes/requests.py backend/app/api/routes/employee.py docker-compose.yml .env.example backend/.env.example TEMPORAL_README.md backend/tests/test_document_verification_flow.py
git commit -m "feat(temporal): wire verification workflow into submit, employee reconciliation, and ops config"
```
