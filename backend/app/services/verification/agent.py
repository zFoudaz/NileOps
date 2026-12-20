import base64
from dataclasses import dataclass, field
from datetime import date
import json
import logging
import mimetypes
import re
from typing import Any, Optional

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from sqlalchemy.orm import Session

from app.config import settings
from app.models.document import Document
from app.models.enums import DocumentType
from app.models.request import Request
from app.services.llm.factory import get_verifier_llm, get_verifier_model_name
from app.services.verification.prompts import (
    DEFAULT_OUT_OF_BAND_CHECKLIST,
    VERIFICATION_SYSTEM_PROMPT,
    build_verification_user_prompt,
)
from app.services.verification.rules import evaluate_visual_assessment
from app.services.verification.tools import VerificationState, build_verification_tools
from app.utils.file_storage import read_document_bytes

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


@dataclass
class VerificationAgentResult:
    verdict: str
    detected_subtype: str
    summary_ar: str
    extracted_fields: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    out_of_band_checklist: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    model_name: str = ""


def _raw_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return str(content)


def _extract_json_dict(raw_content: Any) -> dict[str, Any]:
    text = _THINK_TAG_RE.sub("", _raw_text(raw_content)).strip()
    if not text:
        return {}

    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    first = text.find("{")
    last = text.rfind("}")
    if first != -1 and last != -1 and last > first:
        try:
            parsed = json.loads(text[first : last + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    return {}


def _execute_tool_call(tool_map: dict[str, Any], call: dict[str, Any]) -> ToolMessage:
    tool_name = call.get("name", "")
    tool_args = call.get("args") or {}
    tool_call_id = call.get("id") or tool_name

    selected = tool_map.get(tool_name)
    if selected is None:
        output = json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)
    else:
        try:
            output = selected.invoke(tool_args)
        except Exception as exc:
            logger.exception("Verification tool '%s' failed: %s", tool_name, exc)
            output = json.dumps({"error": f"Tool execution error: {exc}"}, ensure_ascii=False)

    return ToolMessage(content=str(output), tool_call_id=str(tool_call_id))


def _build_fallback_summary_ar(
    document_type: DocumentType | str,
    subtype: str,
    verdict: str,
    extracted_fields: dict[str, Any],
    checks: list[dict[str, Any]],
    warnings: list[str],
) -> str:
    dtype_val = (
        document_type.value
        if hasattr(document_type, "value")
        else str(document_type).strip().lower()
    )
    doc_label = "مستند إثبات الدخل" if dtype_val == DocumentType.PROOF_OF_INCOME.value else "مستند إثبات الضمان"
    failed_reasons = [c["reason"] for c in checks if c.get("status") == "fail" and c.get("reason")]

    facts: list[str] = []
    if extracted_fields.get("holder_name"):
        facts.append(f"باسم ({extracted_fields['holder_name']})")
    if extracted_fields.get("net_salary"):
        facts.append(f"بصافي دخل شهري ({extracted_fields['net_salary']})")
    elif extracted_fields.get("guarantee_amount"):
        facts.append(f"بقيمة ضمان ({extracted_fields['guarantee_amount']})")
    if extracted_fields.get("issue_date"):
        facts.append(f"بتاريخ إصدار ({extracted_fields['issue_date']})")
    facts_str = (" " + "، ".join(facts)) if facts else ""

    if verdict == "accepted":
        base = (
            f"تم قبول {doc_label} (النوع: {subtype}){facts_str} بعد اجتياز الفحص البصري، "
            "وفحص سلامة الصورة، والتواريخ، والحسابات، والمطابقة مع بيانات العميل."
        )
        if warnings:
            return f"{base} ملاحظات إضافية للموظف: {'؛ '.join(warnings[:2])}."
        return base

    reasons_str = "؛ ".join(failed_reasons[:3]) if failed_reasons else "عدم استيفاء معايير التحقق الآلي"
    base = f"تم رفض {doc_label} (النوع: {subtype}){facts_str} للأسباب التالية: {reasons_str}."
    if warnings:
        return f"{base} تنبيهات إضافية: {'؛ '.join(warnings[:2])}."
    return base


def _merge_checklist(
    document_type: DocumentType | str,
    agent_items: Any,
) -> list[str]:
    dtype_val = (
        document_type.value
        if hasattr(document_type, "value")
        else str(document_type).strip().lower()
    )
    merged: list[str] = []
    seen: set[str] = set()
    if isinstance(agent_items, list):
        for item in agent_items:
            if isinstance(item, str) and item.strip() and item.strip() not in seen:
                seen.add(item.strip())
                merged.append(item.strip())
    for default_item in DEFAULT_OUT_OF_BAND_CHECKLIST.get(dtype_val, []):
        if default_item not in seen:
            seen.add(default_item)
            merged.append(default_item)
    return merged


def run_document_verification_agent(
    db: Session,
    request: Request,
    document: Document,
    income_extracted_fields: Optional[dict[str, Any]] = None,
    llm: Optional[Any] = None,
    embeddings: Optional[Any] = None,
    max_iterations: Optional[int] = None,
    today: Optional[date] = None,
) -> VerificationAgentResult:
    """Run the VLM-native tool-calling verification agent for one document."""
    ref_today = today or date.today()
    state = VerificationState()
    tools = build_verification_tools(
        db=db,
        request=request,
        document=document,
        state=state,
        income_extracted_fields=income_extracted_fields,
        embeddings=embeddings,
        today=ref_today,
    )
    tool_map = {t.name: t for t in tools}
    model_name = get_verifier_model_name()

    req_type_val = (
        request.request_type.value
        if hasattr(request.request_type, "value")
        else str(request.request_type)
    )
    try:
        image_bytes = read_document_bytes(document.file_path)
    except FileNotFoundError:
        tool_map["run_image_forensics"].invoke({})
        checks = state.all_checks()
        summary = _build_fallback_summary_ar(
            document.document_type,
            "unknown",
            "rejected",
            {},
            checks,
            [],
        )
        return VerificationAgentResult(
            verdict="rejected",
            detected_subtype="unknown",
            summary_ar=summary,
            extracted_fields={},
            checks=checks,
            warnings=[],
            out_of_band_checklist=_merge_checklist(document.document_type, []),
            tools_used=state.tools_used,
            model_name=model_name,
        )

    b64_image = base64.b64encode(image_bytes).decode("utf-8")
    mime_type = mimetypes.guess_type(document.file_path)[0] or "image/jpeg"
    user_prompt = build_verification_user_prompt(
        document_type=document.document_type,
        request_type=req_type_val,
        sub_type=request.sub_type,
        today_iso=ref_today.isoformat(),
    )

    messages: list[BaseMessage] = [
        SystemMessage(content=VERIFICATION_SYSTEM_PROMPT),
        HumanMessage(
            content=[
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_image}"}},
            ]
        ),
    ]

    active_llm = llm or get_verifier_llm()
    llm_with_tools = active_llm.bind_tools(tools)
    iterations = max_iterations or settings.VERIFIER_MAX_ITERATIONS

    parsed_final: dict[str, Any] = {}
    nudged_once = False

    for _ in range(iterations):
        ai_msg = llm_with_tools.invoke(messages)
        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        if not tool_calls:
            parsed_final = _extract_json_dict(getattr(ai_msg, "content", ""))
            missing_core = not (
                state.forensics_ran and state.dates_ran and state.math_ran and state.identity_ran
            )
            has_extracted = bool(
                (parsed_final.get("extracted_fields") if isinstance(parsed_final.get("extracted_fields"), dict) else None)
                or state.tool_extracted_fields
            )
            if missing_core and not has_extracted and not nudged_once:
                nudged_once = True
                messages.append(ai_msg)
                messages.append(
                    HumanMessage(
                        content=(
                            "يرجى استدعاء الأدوات الأربع الأساسية (run_image_forensics, "
                            "verify_dates_and_freshness, verify_math_and_policy, "
                            "cross_check_customer_identity) أولاً قبل إرجاع JSON النهائي."
                        )
                    )
                )
                continue
            break

        messages.append(ai_msg)
        for call in tool_calls:
            messages.append(_execute_tool_call(tool_map, call))
    else:
        # Max iterations reached while still calling tools -> request final JSON once without tools
        final_msg = active_llm.invoke(messages)
        parsed_final = _extract_json_dict(getattr(final_msg, "content", ""))

    # Merge extracted fields (VLM final JSON overrides/augments tool arguments)
    extracted_fields: dict[str, Any] = dict(state.tool_extracted_fields)
    if isinstance(parsed_final.get("extracted_fields"), dict):
        for k, v in parsed_final["extracted_fields"].items():
            if v is not None and (not isinstance(v, str) or v.strip()):
                extracted_fields[k] = v

    visual_assessment = (
        parsed_final.get("visual_assessment")
        if isinstance(parsed_final.get("visual_assessment"), dict)
        else {}
    )
    detected_subtype = (
        str(visual_assessment.get("detected_subtype") or state.detected_subtype or "unknown")
        .strip()
        .lower()
        or "unknown"
    )

    # Mandatory Tool-Coverage Guardrail: execute any skipped deterministic tool
    if not state.forensics_ran:
        tool_map["run_image_forensics"].invoke({})

    if not state.dates_ran:
        tool_map["verify_dates_and_freshness"].invoke(
            {
                "document_subtype": detected_subtype,
                "issue_date": extracted_fields.get("issue_date"),
                "expiry_date": extracted_fields.get("expiry_date"),
                "maturity_date": extracted_fields.get("maturity_date"),
                "hire_date": extracted_fields.get("hire_date"),
            }
        )

    if not state.math_ran:
        tool_map["verify_math_and_policy"].invoke(
            {
                "document_subtype": detected_subtype,
                "basic_salary": extracted_fields.get("basic_salary"),
                "allowances": extracted_fields.get("allowances"),
                "gross_salary": extracted_fields.get("gross_salary"),
                "deductions": extracted_fields.get("deductions"),
                "net_salary": extracted_fields.get("net_salary"),
                "written_net_amount_numeric": extracted_fields.get("written_net_amount_numeric"),
                "average_monthly_salary_deposit": extracted_fields.get("average_monthly_salary_deposit"),
                "guarantee_amount": extracted_fields.get("guarantee_amount"),
            }
        )

    if not state.identity_ran:
        tool_map["cross_check_customer_identity"].invoke(
            {
                "holder_name": extracted_fields.get("holder_name"),
                "national_id": extracted_fields.get("national_id"),
                "job_title": extracted_fields.get("job_title"),
                "employer_name": extracted_fields.get("employer_name"),
                "document_subtype": detected_subtype,
            }
        )

    visual_eval = evaluate_visual_assessment(document.document_type, visual_assessment)
    all_checks = list(visual_eval["checks"]) + state.all_checks()
    all_warnings: list[str] = []
    seen_warn: set[str] = set()
    for w in list(visual_eval["warnings"]) + state.all_warnings():
        if w and w not in seen_warn:
            seen_warn.add(w)
            all_warnings.append(w)

    # Fail-Safe Verdict Enforcement
    llm_verdict = str(parsed_final.get("verdict") or "").strip().lower()
    has_hard_fail = any(c.get("status") == "fail" for c in all_checks)
    overridden = False

    if has_hard_fail:
        final_verdict = "rejected"
        if llm_verdict == "accepted":
            overridden = True
    elif llm_verdict == "rejected":
        final_verdict = "rejected"
        raw_reason = parsed_final.get("summary_ar")
        all_checks.append(
            {
                "layer": "visual",
                "name": "agent_judgment",
                "status": "fail",
                "reason": raw_reason.strip() if isinstance(raw_reason, str) and raw_reason.strip() else "رفض المستند بناءً على تقييم نموذج الفحص",
                "evidence": {"visual_notes": visual_assessment.get("visual_notes")},
            }
        )
    else:
        final_verdict = "accepted"

    raw_summary = parsed_final.get("summary_ar")
    if (
        overridden
        or not isinstance(raw_summary, str)
        or not raw_summary.strip()
        or not parsed_final
    ):
        summary_ar = _build_fallback_summary_ar(
            document.document_type,
            detected_subtype,
            final_verdict,
            extracted_fields,
            all_checks,
            all_warnings,
        )
    else:
        summary_ar = raw_summary.strip()

    checklist = _merge_checklist(
        document.document_type,
        parsed_final.get("out_of_band_checklist"),
    )

    return VerificationAgentResult(
        verdict=final_verdict,
        detected_subtype=detected_subtype,
        summary_ar=summary_ar,
        extracted_fields=extracted_fields,
        checks=all_checks,
        warnings=all_warnings,
        out_of_band_checklist=checklist,
        tools_used=state.tools_used,
        model_name=model_name,
    )
