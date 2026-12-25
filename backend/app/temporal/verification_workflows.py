import asyncio
from datetime import timedelta
import json
from typing import Any, Optional

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from app.config import settings
    from app.services.verification.agent import (
        NUDGE_MISSING_TOOLS_AR,
        extract_json_dict,
    )
    from app.services.verification.tools import (
        VerificationState,
        apply_tool_state_update,
    )
    from app.temporal.verification_activities import (
        fail_pending_verifications,
        fetch_pending_verifications,
        finalize_verification_request,
        mark_single_document_verification_failed,
        prepare_verification_document,
        run_verifier_llm_turn_activity,
        save_document_verification_result,
        verify_tool_customer_identity,
        verify_tool_dates_and_freshness,
        verify_tool_image_forensics,
        verify_tool_math_and_policy,
        verify_tool_search_policy_kb,
    )

_LLM_TIMEOUT_SECONDS = max(getattr(settings, "LLM_TIMEOUT_SECONDS", 120) + 30, 150)
_MAX_ITERATIONS = max(1, int(getattr(settings, "VERIFIER_MAX_ITERATIONS", 8)))

DB_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    maximum_attempts=3,
)

LLM_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
)

TOOL_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=5),
    maximum_attempts=2,
)


def _error_cause(exc: BaseException) -> str:
    if isinstance(exc, ActivityError) and exc.cause:
        return str(exc.cause)
    return str(exc)


def _resolve_fields_and_subtype(
    state_dict: dict[str, Any],
    parsed_final: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    extracted_fields: dict[str, Any] = dict(state_dict.get("tool_extracted_fields") or {})
    final_fields = parsed_final.get("extracted_fields")
    if isinstance(final_fields, dict):
        for key, value in final_fields.items():
            if value is not None and (not isinstance(value, str) or value.strip()):
                extracted_fields[key] = value

    visual_assessment = (
        parsed_final.get("visual_assessment")
        if isinstance(parsed_final.get("visual_assessment"), dict)
        else {}
    )
    detected_subtype = (
        str(
            visual_assessment.get("detected_subtype")
            or state_dict.get("detected_subtype")
            or "unknown"
        )
        .strip()
        .lower()
        or "unknown"
    )
    return extracted_fields, detected_subtype


@workflow.defn
class DocumentVerificationWorkflow:
    """Durable workflow orchestrating the AI Document Verification Agent for a request."""

    def __init__(self) -> None:
        self._stage: str = "initializing"
        self._total_documents: int = 0
        self._completed_documents: int = 0
        self._current_document_id: Optional[str] = None
        self._current_document_type: Optional[str] = None
        self._current_iteration: int = 0
        self._current_step: Optional[str] = None
        self._failed_documents: dict[str, str] = {}

    @workflow.query
    def get_progress(self) -> dict[str, Any]:
        """Expose live verification progress for status polling endpoints."""
        return {
            "stage": self._stage,
            "total_documents": self._total_documents,
            "completed_documents": self._completed_documents,
            "current_document_id": self._current_document_id,
            "current_document_type": self._current_document_type,
            "current_iteration": self._current_iteration,
            "current_step": self._current_step,
            "failed_documents": dict(self._failed_documents),
        }

    async def _run_tool_activity(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        ctx: dict[str, Any],
        state_dict: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        safe_args = tool_args if isinstance(tool_args, dict) else {}
        if tool_name == "run_image_forensics":
            res = await workflow.execute_activity(
                verify_tool_image_forensics,
                args=[ctx["file_path"]],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=TOOL_RETRY_POLICY,
            )
        elif tool_name == "verify_dates_and_freshness":
            res = await workflow.execute_activity(
                verify_tool_dates_and_freshness,
                args=[
                    ctx["document_type"],
                    ctx["request_type"],
                    ctx["sub_type"],
                    ctx["today_iso"],
                    safe_args,
                ],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=TOOL_RETRY_POLICY,
            )
        elif tool_name == "verify_math_and_policy":
            res = await workflow.execute_activity(
                verify_tool_math_and_policy,
                args=[ctx["document_type"], safe_args],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=TOOL_RETRY_POLICY,
            )
        elif tool_name == "cross_check_customer_identity":
            res = await workflow.execute_activity(
                verify_tool_customer_identity,
                args=[
                    ctx["reference_identity"],
                    ctx["income_employer_name"],
                    state_dict.get("detected_subtype"),
                    safe_args,
                ],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=TOOL_RETRY_POLICY,
            )
        elif tool_name == "search_bank_policy_kb":
            res = await workflow.execute_activity(
                verify_tool_search_policy_kb,
                args=[str(safe_args.get("query") or "")],
                start_to_close_timeout=timedelta(seconds=45),
                retry_policy=TOOL_RETRY_POLICY,
            )
        else:
            return {"error": f"Unknown tool: {tool_name}"}, state_dict

        updated_state = apply_tool_state_update(
            state_dict,
            tool_name,
            res["state_update"],
        )
        return res["output"], updated_state

    async def _run_forensics_if_needed(
        self,
        ctx: dict[str, Any],
        state_dict: dict[str, Any],
    ) -> dict[str, Any]:
        if state_dict["forensics_ran"]:
            return state_dict
        self._current_step = "guardrail"
        _, state_dict = await self._run_tool_activity(
            "run_image_forensics",
            {},
            ctx,
            state_dict,
        )
        return state_dict

    async def _run_missing_guardrails(
        self,
        ctx: dict[str, Any],
        state_dict: dict[str, Any],
        parsed_final: dict[str, Any],
    ) -> dict[str, Any]:
        extracted_fields, detected_subtype = _resolve_fields_and_subtype(
            state_dict,
            parsed_final,
        )
        state_dict = await self._run_forensics_if_needed(ctx, state_dict)

        if not state_dict["dates_ran"]:
            self._current_step = "guardrail"
            _, state_dict = await self._run_tool_activity(
                "verify_dates_and_freshness",
                {
                    "document_subtype": detected_subtype,
                    "issue_date": extracted_fields.get("issue_date"),
                    "expiry_date": extracted_fields.get("expiry_date"),
                    "maturity_date": extracted_fields.get("maturity_date"),
                    "hire_date": extracted_fields.get("hire_date"),
                },
                ctx,
                state_dict,
            )

        if not state_dict["math_ran"]:
            self._current_step = "guardrail"
            _, state_dict = await self._run_tool_activity(
                "verify_math_and_policy",
                {
                    "document_subtype": detected_subtype,
                    "basic_salary": extracted_fields.get("basic_salary"),
                    "allowances": extracted_fields.get("allowances"),
                    "gross_salary": extracted_fields.get("gross_salary"),
                    "deductions": extracted_fields.get("deductions"),
                    "net_salary": extracted_fields.get("net_salary"),
                    "written_net_amount_numeric": extracted_fields.get(
                        "written_net_amount_numeric"
                    ),
                    "average_monthly_salary_deposit": extracted_fields.get(
                        "average_monthly_salary_deposit"
                    ),
                    "guarantee_amount": extracted_fields.get("guarantee_amount"),
                },
                ctx,
                state_dict,
            )

        if not state_dict["identity_ran"]:
            self._current_step = "guardrail"
            _, state_dict = await self._run_tool_activity(
                "cross_check_customer_identity",
                {
                    "holder_name": extracted_fields.get("holder_name"),
                    "national_id": extracted_fields.get("national_id"),
                    "job_title": extracted_fields.get("job_title"),
                    "employer_name": extracted_fields.get("employer_name"),
                    "document_subtype": detected_subtype,
                },
                ctx,
                state_dict,
            )

        return state_dict

    async def _verify_single_document(
        self,
        request_id: str,
        doc_id: str,
        income_extracted_fields: Optional[dict[str, Any]],
        today_iso: str,
    ) -> dict[str, Any]:
        self._current_iteration = 0
        self._current_step = "preparing"
        ctx = await workflow.execute_activity(
            prepare_verification_document,
            args=[request_id, doc_id, income_extracted_fields, today_iso],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=DB_RETRY_POLICY,
        )

        state_dict = VerificationState().to_dict()
        messages: list[dict[str, Any]] = list(ctx["initial_messages"])
        parsed_final: dict[str, Any] = {}
        nudged_once = False
        file_missing = False

        for iteration in range(1, _MAX_ITERATIONS + 1):
            self._current_iteration = iteration
            self._current_step = "llm_turn"
            turn = await workflow.execute_activity(
                run_verifier_llm_turn_activity,
                args=[ctx["file_path"], ctx["mime_type"], messages, True],
                start_to_close_timeout=timedelta(seconds=_LLM_TIMEOUT_SECONDS),
                retry_policy=LLM_RETRY_POLICY,
            )

            if turn.get("file_missing"):
                file_missing = True
                state_dict = await self._run_forensics_if_needed(ctx, state_dict)
                parsed_final = {}
                break

            tool_calls = turn.get("tool_calls") or []
            if not tool_calls:
                parsed_final = extract_json_dict(turn.get("content"))
                missing_core = not (
                    state_dict["forensics_ran"]
                    and state_dict["dates_ran"]
                    and state_dict["math_ran"]
                    and state_dict["identity_ran"]
                )
                raw_extracted = parsed_final.get("extracted_fields")
                has_extracted = bool(
                    (raw_extracted if isinstance(raw_extracted, dict) else None)
                    or state_dict["tool_extracted_fields"]
                )
                if missing_core and not has_extracted and not nudged_once:
                    nudged_once = True
                    messages.append(
                        {
                            "role": "assistant",
                            "content": turn.get("content") or "",
                            "tool_calls": [],
                        }
                    )
                    messages.append(
                        {"role": "user", "content": NUDGE_MISSING_TOOLS_AR}
                    )
                    continue
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": turn.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                tool_name = str(call.get("name") or "")
                tool_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                tool_call_id = str(call.get("id") or tool_name)
                self._current_step = f"tool:{tool_name}"
                try:
                    output, state_dict = await self._run_tool_activity(
                        tool_name,
                        tool_args,
                        ctx,
                        state_dict,
                    )
                except ActivityError as exc:
                    if is_cancelled_exception(exc):
                        raise
                    err_cause = _error_cause(exc)
                    workflow.logger.error(
                        "Verification tool '%s' failed for document %s (request %s): %s",
                        tool_name,
                        doc_id,
                        request_id,
                        err_cause,
                    )
                    output = {"error": f"Tool execution error: {err_cause}"}
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "name": tool_name,
                        "content": json.dumps(output, ensure_ascii=False),
                    }
                )
        else:
            self._current_step = "llm_turn"
            final_turn = await workflow.execute_activity(
                run_verifier_llm_turn_activity,
                args=[ctx["file_path"], ctx["mime_type"], messages, False],
                start_to_close_timeout=timedelta(seconds=_LLM_TIMEOUT_SECONDS),
                retry_policy=LLM_RETRY_POLICY,
            )
            if final_turn.get("file_missing"):
                file_missing = True
                state_dict = await self._run_forensics_if_needed(ctx, state_dict)
                parsed_final = {}
            else:
                parsed_final = extract_json_dict(final_turn.get("content"))

        if not file_missing:
            state_dict = await self._run_missing_guardrails(ctx, state_dict, parsed_final)

        self._current_step = "saving"
        return await workflow.execute_activity(
            save_document_verification_result,
            args=[
                request_id,
                doc_id,
                ctx["document_type"],
                ctx["model_name"],
                state_dict,
                parsed_final,
            ],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=DB_RETRY_POLICY,
        )

    @workflow.run
    async def run(self, request_id: str) -> dict[str, Any]:
        today_iso = workflow.now().date().isoformat()
        try:
            pending_payload = await workflow.execute_activity(
                fetch_pending_verifications,
                args=[request_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )
            pending_docs = pending_payload.get("documents") or []
            income_extracted_fields = pending_payload.get(
                "existing_income_extracted_fields"
            )
            self._total_documents = len(pending_docs)
            self._stage = "processing_documents"

            for doc in pending_docs:
                doc_id = doc["document_id"]
                doc_type = doc["document_type"]
                self._current_document_id = doc_id
                self._current_document_type = doc_type

                try:
                    save_res = await self._verify_single_document(
                        request_id=request_id,
                        doc_id=doc_id,
                        income_extracted_fields=income_extracted_fields,
                        today_iso=today_iso,
                    )
                    self._completed_documents += 1
                    if doc_type == "proof_of_income":
                        income_extracted_fields = save_res.get("extracted_fields")
                except ActivityError as exc:
                    if is_cancelled_exception(exc):
                        raise
                    err_cause = _error_cause(exc)
                    self._failed_documents[doc_id] = err_cause
                    workflow.logger.error(
                        "Verification activity failed permanently for document %s (request %s): %s",
                        doc_id,
                        request_id,
                        err_cause,
                    )
                    await workflow.execute_activity(
                        mark_single_document_verification_failed,
                        args=[request_id, doc_id, err_cause],
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=DB_RETRY_POLICY,
                    )

            self._current_document_id = None
            self._current_document_type = None
            self._current_iteration = 0
            self._stage = "finalizing"
            self._current_step = "finalizing"

            auto_decision = await workflow.execute_activity(
                finalize_verification_request,
                args=[request_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )

            self._stage = "completed"
            self._current_step = None
            return {
                "request_id": request_id,
                "auto_decision": auto_decision,
                "processed_documents": self._completed_documents,
                "failed_documents": dict(self._failed_documents),
            }
        except (Exception, asyncio.CancelledError) as exc:
            self._stage = "failed"
            self._current_document_id = None
            self._current_document_type = None
            self._current_iteration = 0
            self._current_step = None
            err_msg = (
                "تم إلغاء سير العمل"
                if is_cancelled_exception(exc)
                else _error_cause(exc)
            )
            await workflow.execute_activity(
                fail_pending_verifications,
                args=[request_id, f"تعذر إكمال التحقق الذكي للمستندات: {err_msg}"],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )
            raise
