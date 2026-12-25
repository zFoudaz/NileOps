import base64
from dataclasses import asdict, dataclass, field
from datetime import date
import json
import logging
import mimetypes
import re
from typing import Any, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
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
from app.services.verification.tools import (
    VerificationState,
    apply_tool_state_update,
    execute_dates_tool,
    execute_forensics_tool,
    execute_identity_tool,
    execute_kb_search_tool,
    execute_math_tool,
    get_reference_identity,
    get_verification_tool_definitions,
)
from app.utils.file_storage import read_document_bytes

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

NUDGE_MISSING_TOOLS_AR: str = (
    "يرجى استدعاء الأدوات الأربع الأساسية (run_image_forensics, "
    "verify_dates_and_freshness, verify_math_and_policy, "
    "cross_check_customer_identity) أولاً قبل إرجاع JSON النهائي."
)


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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


def extract_json_dict(raw_content: Any) -> dict[str, Any]:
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


_extract_json_dict = extract_json_dict


def _normalize_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    name = str(call.get("name") or "")
    raw_id = call.get("id")
    raw_args = call.get("args")
    return {
        "id": str(raw_id) if raw_id is not None and str(raw_id) != "" else name,
        "name": name,
        "args": raw_args if isinstance(raw_args, dict) else {},
    }


def deserialize_messages(
    raw_messages: list[dict[str, Any]],
    image_data_url: str,
) -> list[BaseMessage]:
    """Convert message dicts into LangChain messages, attaching the image only to the first user message."""
    messages: list[BaseMessage] = []
    image_attached = False
    for msg in raw_messages:
        role = str(msg.get("role") or "").strip().lower()
        content = _raw_text(msg.get("content", ""))
        if role == "system":
            messages.append(SystemMessage(content=content))
        elif role == "user":
            if not image_attached:
                image_attached = True
                messages.append(
                    HumanMessage(
                        content=[
                            {"type": "text", "text": content},
                            {"type": "image_url", "image_url": {"url": image_data_url}},
                        ]
                    )
                )
            else:
                messages.append(HumanMessage(content=content))
        elif role == "assistant":
            tool_calls = [_normalize_tool_call(c) for c in (msg.get("tool_calls") or [])]
            messages.append(AIMessage(content=content, tool_calls=tool_calls))
        elif role == "tool":
            tool_name = msg.get("name")
            messages.append(
                ToolMessage(
                    content=content,
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    name=str(tool_name) if tool_name else None,
                )
            )
        else:
            raise ValueError(f"Unsupported message role: {role!r}")
    return messages


def serialize_ai_message(ai_msg: Any) -> dict[str, Any]:
    content = _raw_text(getattr(ai_msg, "content", ""))
    raw_calls = getattr(ai_msg, "tool_calls", None) or []
    tool_calls = [_normalize_tool_call(call) for call in raw_calls]
    return {"content": content, "tool_calls": tool_calls}


def build_verification_context(
    db: Session,
    request: Request,
    document: Document,
    income_extracted_fields: Optional[dict[str, Any]] = None,
    today_iso: Optional[str] = None,
) -> dict[str, Any]:
    doc_type_val = (
        document.document_type.value
        if hasattr(document.document_type, "value")
        else str(document.document_type)
    )
    req_type_val = (
        request.request_type.value
        if hasattr(request.request_type, "value")
        else str(request.request_type)
    )
    resolved_today_iso = today_iso or date.today().isoformat()
    mime_type = mimetypes.guess_type(document.file_path)[0] or "image/jpeg"
    user_prompt = build_verification_user_prompt(
        document_type=doc_type_val,
        request_type=req_type_val,
        sub_type=request.sub_type,
        today_iso=resolved_today_iso,
    )
    return {
        "request_id": str(request.id),
        "document_id": str(document.id),
        "document_type": doc_type_val,
        "file_path": document.file_path,
        "mime_type": mime_type,
        "request_type": req_type_val,
        "sub_type": request.sub_type,
        "today_iso": resolved_today_iso,
        "reference_identity": get_reference_identity(db, request),
        "income_employer_name": (income_extracted_fields or {}).get("employer_name"),
        "model_name": get_verifier_model_name(),
        "initial_messages": [
            {"role": "system", "content": VERIFICATION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }


def run_verifier_llm_turn(
    file_path: str,
    mime_type: str,
    messages: list[dict[str, Any]],
    bind_tools: bool = True,
    llm: Optional[Any] = None,
) -> dict[str, Any]:
    try:
        image_bytes = read_document_bytes(file_path)
    except FileNotFoundError:
        return {"file_missing": True, "content": "", "tool_calls": []}

    b64_image = base64.b64encode(image_bytes).decode("utf-8")
    data_url = f"data:{mime_type};base64,{b64_image}"
    lc_messages = deserialize_messages(messages, data_url)
    active_llm = llm or get_verifier_llm()
    runnable = (
        active_llm.bind_tools(get_verification_tool_definitions())
        if bind_tools
        else active_llm
    )
    ai_msg = runnable.invoke(lc_messages)
    return {"file_missing": False, **serialize_ai_message(ai_msg)}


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


def _resolve_fields_and_subtype(
    state: VerificationState,
    parsed_final: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str]:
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
    return extracted_fields, visual_assessment, detected_subtype


def finalize_document_verification(
    document_type: DocumentType | str,
    state_dict: dict[str, Any],
    parsed_final: dict[str, Any],
    model_name: str,
) -> VerificationAgentResult:
    state = VerificationState.from_dict(state_dict)
    extracted_fields, visual_assessment, detected_subtype = _resolve_fields_and_subtype(
        state, parsed_final
    )

    visual_eval = evaluate_visual_assessment(document_type, visual_assessment)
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
                "reason": (
                    raw_reason.strip()
                    if isinstance(raw_reason, str) and raw_reason.strip()
                    else "رفض المستند بناءً على تقييم نموذج الفحص"
                ),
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
            document_type,
            detected_subtype,
            final_verdict,
            extracted_fields,
            all_checks,
            all_warnings,
        )
    else:
        summary_ar = raw_summary.strip()

    checklist = _merge_checklist(
        document_type,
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


def _dispatch_tool_call(
    tool_name: str,
    tool_args: dict[str, Any],
    ctx: dict[str, Any],
    state_dict: dict[str, Any],
    db: Session,
    embeddings: Optional[Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if tool_name == "run_image_forensics":
        res = execute_forensics_tool(ctx["file_path"])
    elif tool_name == "verify_dates_and_freshness":
        res = execute_dates_tool(
            document_type=ctx["document_type"],
            request_type=ctx["request_type"],
            sub_type=ctx["sub_type"],
            today_iso=ctx["today_iso"],
            document_subtype=tool_args.get("document_subtype") or "unknown",
            issue_date=tool_args.get("issue_date"),
            expiry_date=tool_args.get("expiry_date"),
            maturity_date=tool_args.get("maturity_date"),
            hire_date=tool_args.get("hire_date"),
        )
    elif tool_name == "verify_math_and_policy":
        res = execute_math_tool(
            document_type=ctx["document_type"],
            document_subtype=tool_args.get("document_subtype") or "unknown",
            basic_salary=tool_args.get("basic_salary"),
            allowances=tool_args.get("allowances"),
            gross_salary=tool_args.get("gross_salary"),
            deductions=tool_args.get("deductions"),
            net_salary=tool_args.get("net_salary"),
            written_net_amount_numeric=tool_args.get("written_net_amount_numeric"),
            average_monthly_salary_deposit=tool_args.get("average_monthly_salary_deposit"),
            guarantee_amount=tool_args.get("guarantee_amount"),
        )
    elif tool_name == "cross_check_customer_identity":
        res = execute_identity_tool(
            reference_identity=ctx["reference_identity"],
            income_employer_name=ctx["income_employer_name"],
            fallback_subtype=state_dict.get("detected_subtype"),
            holder_name=tool_args.get("holder_name"),
            national_id=tool_args.get("national_id"),
            job_title=tool_args.get("job_title"),
            employer_name=tool_args.get("employer_name"),
            document_subtype=tool_args.get("document_subtype"),
        )
    elif tool_name == "search_bank_policy_kb":
        res = execute_kb_search_tool(
            db=db,
            query=str(tool_args.get("query") or ""),
            embeddings=embeddings,
        )
    else:
        return {"error": f"Unknown tool: {tool_name}"}, state_dict

    return res["output"], apply_tool_state_update(state_dict, tool_name, res["state_update"])


def _finalize_missing_file(ctx: dict[str, Any], state_dict: dict[str, Any]) -> VerificationAgentResult:
    if not state_dict["forensics_ran"]:
        f_res = execute_forensics_tool(ctx["file_path"])
        state_dict = apply_tool_state_update(state_dict, "run_image_forensics", f_res["state_update"])
    return finalize_document_verification(ctx["document_type"], state_dict, {}, ctx["model_name"])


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
    ctx = build_verification_context(
        db=db,
        request=request,
        document=document,
        income_extracted_fields=income_extracted_fields,
        today_iso=today.isoformat() if today else None,
    )
    state_dict = VerificationState().to_dict()
    messages: list[dict[str, Any]] = list(ctx["initial_messages"])
    iterations = max_iterations or settings.VERIFIER_MAX_ITERATIONS

    parsed_final: dict[str, Any] = {}
    nudged_once = False

    for _ in range(iterations):
        turn = run_verifier_llm_turn(
            file_path=ctx["file_path"],
            mime_type=ctx["mime_type"],
            messages=messages,
            bind_tools=True,
            llm=llm,
        )
        if turn["file_missing"]:
            return _finalize_missing_file(ctx, state_dict)

        tool_calls = turn["tool_calls"]
        if not tool_calls:
            parsed_final = extract_json_dict(turn["content"])
            missing_core = not (
                state_dict["forensics_ran"]
                and state_dict["dates_ran"]
                and state_dict["math_ran"]
                and state_dict["identity_ran"]
            )
            has_extracted = bool(
                (parsed_final.get("extracted_fields") if isinstance(parsed_final.get("extracted_fields"), dict) else None)
                or state_dict["tool_extracted_fields"]
            )
            if missing_core and not has_extracted and not nudged_once:
                nudged_once = True
                messages.append({"role": "assistant", "content": turn["content"], "tool_calls": []})
                messages.append({"role": "user", "content": NUDGE_MISSING_TOOLS_AR})
                continue
            break

        messages.append({"role": "assistant", "content": turn["content"], "tool_calls": tool_calls})
        for call in tool_calls:
            tool_name = call.get("name", "")
            tool_args = call.get("args") or {}
            tool_call_id = call.get("id") or tool_name
            try:
                output, state_dict = _dispatch_tool_call(
                    tool_name=tool_name,
                    tool_args=tool_args,
                    ctx=ctx,
                    state_dict=state_dict,
                    db=db,
                    embeddings=embeddings,
                )
            except Exception as exc:
                logger.exception("Verification tool '%s' failed: %s", tool_name, exc)
                output = {"error": f"Tool execution error: {exc}"}
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(tool_call_id),
                    "name": str(tool_name),
                    "content": json.dumps(output, ensure_ascii=False),
                }
            )
    else:
        final_turn = run_verifier_llm_turn(
            file_path=ctx["file_path"],
            mime_type=ctx["mime_type"],
            messages=messages,
            bind_tools=False,
            llm=llm,
        )
        if final_turn["file_missing"]:
            return _finalize_missing_file(ctx, state_dict)
        parsed_final = extract_json_dict(final_turn["content"])

    extracted_fields, _, detected_subtype = _resolve_fields_and_subtype(
        VerificationState.from_dict(state_dict),
        parsed_final,
    )

    # Mandatory Tool-Coverage Guardrail: execute any skipped deterministic tool
    if not state_dict["forensics_ran"]:
        f_res = execute_forensics_tool(ctx["file_path"])
        state_dict = apply_tool_state_update(state_dict, "run_image_forensics", f_res["state_update"])

    if not state_dict["dates_ran"]:
        d_res = execute_dates_tool(
            document_type=ctx["document_type"],
            request_type=ctx["request_type"],
            sub_type=ctx["sub_type"],
            today_iso=ctx["today_iso"],
            document_subtype=detected_subtype,
            issue_date=extracted_fields.get("issue_date"),
            expiry_date=extracted_fields.get("expiry_date"),
            maturity_date=extracted_fields.get("maturity_date"),
            hire_date=extracted_fields.get("hire_date"),
        )
        state_dict = apply_tool_state_update(state_dict, "verify_dates_and_freshness", d_res["state_update"])

    if not state_dict["math_ran"]:
        m_res = execute_math_tool(
            document_type=ctx["document_type"],
            document_subtype=detected_subtype,
            basic_salary=extracted_fields.get("basic_salary"),
            allowances=extracted_fields.get("allowances"),
            gross_salary=extracted_fields.get("gross_salary"),
            deductions=extracted_fields.get("deductions"),
            net_salary=extracted_fields.get("net_salary"),
            written_net_amount_numeric=extracted_fields.get("written_net_amount_numeric"),
            average_monthly_salary_deposit=extracted_fields.get("average_monthly_salary_deposit"),
            guarantee_amount=extracted_fields.get("guarantee_amount"),
        )
        state_dict = apply_tool_state_update(state_dict, "verify_math_and_policy", m_res["state_update"])

    if not state_dict["identity_ran"]:
        i_res = execute_identity_tool(
            reference_identity=ctx["reference_identity"],
            income_employer_name=ctx["income_employer_name"],
            holder_name=extracted_fields.get("holder_name"),
            national_id=extracted_fields.get("national_id"),
            job_title=extracted_fields.get("job_title"),
            employer_name=extracted_fields.get("employer_name"),
            document_subtype=detected_subtype,
            fallback_subtype=state_dict.get("detected_subtype"),
        )
        state_dict = apply_tool_state_update(state_dict, "cross_check_customer_identity", i_res["state_update"])

    return finalize_document_verification(ctx["document_type"], state_dict, parsed_final, ctx["model_name"])
