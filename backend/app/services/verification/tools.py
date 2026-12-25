import copy
from dataclasses import dataclass, field, fields
from datetime import date
import json
from typing import Any, Optional, Union

from langchain_core.tools import StructuredTool, tool
from sqlalchemy.orm import Session

from app.models.document import Document
from app.models.enums import DocumentType
from app.models.request import Request
from app.services.rag.retriever import retrieve_knowledge
from app.services.validation.helpers import get_doc_data, index_documents_by_type, normalize_digits
from app.services.verification.forensics import run_image_forensics_check
from app.services.verification.rules import (
    evaluate_customer_identity,
    evaluate_dates_and_freshness,
    evaluate_math_and_policy,
)

_CHECK_LIST_KEYS = (
    "forensics_checks",
    "dates_checks",
    "math_checks",
    "identity_checks",
    "dates_warnings",
    "math_warnings",
    "identity_warnings",
)
_FLAG_KEYS = (
    "forensics_ran",
    "dates_ran",
    "math_ran",
    "identity_ran",
)


@dataclass
class VerificationState:
    tools_used: list[str] = field(default_factory=list)
    forensics_checks: list[dict[str, Any]] = field(default_factory=list)
    dates_checks: list[dict[str, Any]] = field(default_factory=list)
    math_checks: list[dict[str, Any]] = field(default_factory=list)
    identity_checks: list[dict[str, Any]] = field(default_factory=list)
    dates_warnings: list[str] = field(default_factory=list)
    math_warnings: list[str] = field(default_factory=list)
    identity_warnings: list[str] = field(default_factory=list)
    tool_extracted_fields: dict[str, Any] = field(default_factory=dict)
    detected_subtype: Optional[str] = None
    forensics_ran: bool = False
    dates_ran: bool = False
    math_ran: bool = False
    identity_ran: bool = False
    kb_sources: list[str] = field(default_factory=list)

    def record_tool(self, name: str) -> None:
        if name not in self.tools_used:
            self.tools_used.append(name)

    def all_checks(self) -> list[dict[str, Any]]:
        return (
            list(self.forensics_checks)
            + list(self.dates_checks)
            + list(self.math_checks)
            + list(self.identity_checks)
        )

    def all_warnings(self) -> list[str]:
        seen: set[str] = set()
        merged: list[str] = []
        for item in self.dates_warnings + self.math_warnings + self.identity_warnings:
            if item and item not in seen:
                seen.add(item)
                merged.append(item)
        return merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "tools_used": list(self.tools_used),
            "forensics_checks": copy.deepcopy(self.forensics_checks),
            "dates_checks": copy.deepcopy(self.dates_checks),
            "math_checks": copy.deepcopy(self.math_checks),
            "identity_checks": copy.deepcopy(self.identity_checks),
            "dates_warnings": list(self.dates_warnings),
            "math_warnings": list(self.math_warnings),
            "identity_warnings": list(self.identity_warnings),
            "tool_extracted_fields": copy.deepcopy(self.tool_extracted_fields),
            "detected_subtype": self.detected_subtype,
            "forensics_ran": self.forensics_ran,
            "dates_ran": self.dates_ran,
            "math_ran": self.math_ran,
            "identity_ran": self.identity_ran,
            "kb_sources": list(self.kb_sources),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VerificationState":
        return cls(
            tools_used=list(data.get("tools_used") or []),
            forensics_checks=copy.deepcopy(list(data.get("forensics_checks") or [])),
            dates_checks=copy.deepcopy(list(data.get("dates_checks") or [])),
            math_checks=copy.deepcopy(list(data.get("math_checks") or [])),
            identity_checks=copy.deepcopy(list(data.get("identity_checks") or [])),
            dates_warnings=list(data.get("dates_warnings") or []),
            math_warnings=list(data.get("math_warnings") or []),
            identity_warnings=list(data.get("identity_warnings") or []),
            tool_extracted_fields=copy.deepcopy(dict(data.get("tool_extracted_fields") or {})),
            detected_subtype=data.get("detected_subtype"),
            forensics_ran=bool(data.get("forensics_ran", False)),
            dates_ran=bool(data.get("dates_ran", False)),
            math_ran=bool(data.get("math_ran", False)),
            identity_ran=bool(data.get("identity_ran", False)),
            kb_sources=list(data.get("kb_sources") or []),
        )


def _normalize_subtype(document_subtype: Optional[str]) -> Optional[str]:
    if document_subtype and document_subtype.strip():
        return document_subtype.strip().lower()
    return None


def get_reference_identity(db: Session, request: Request) -> dict[str, Optional[str]]:
    docs = (
        db.query(Document)
        .filter(Document.request_id == request.id)
        .all()
    )
    docs_by_type = index_documents_by_type(docs)
    front_doc = (
        docs_by_type.get(DocumentType.NATIONAL_ID_FRONT.value.lower())
        or docs_by_type.get(DocumentType.GUARDIAN_NATIONAL_ID_FRONT.value.lower())
    )
    back_doc = (
        docs_by_type.get(DocumentType.NATIONAL_ID_BACK.value.lower())
        or docs_by_type.get(DocumentType.GUARDIAN_NATIONAL_ID_BACK.value.lower())
    )
    front_data = get_doc_data(front_doc)
    back_data = get_doc_data(back_doc)

    ref_name = front_data.get("name") or (request.customer.name if request.customer else None)
    raw_nid = front_data.get("national_id")
    ref_nid = normalize_digits(str(raw_nid)) if raw_nid else None
    ref_job = back_data.get("job")

    account_nid = None
    if request.customer and getattr(request.customer, "bank_accounts", None):
        active_accounts = [a for a in request.customer.bank_accounts if a.status == "active"]
        if active_accounts:
            matched_acc = next(
                (
                    a
                    for a in active_accounts
                    if a.national_id and ref_nid and normalize_digits(str(a.national_id)) == ref_nid
                ),
                active_accounts[0],
            )
            if matched_acc.national_id:
                account_nid = normalize_digits(str(matched_acc.national_id))

    return {
        "ref_name": ref_name,
        "ref_nid": ref_nid,
        "ref_job": ref_job,
        "account_nid": account_nid,
    }


def _get_reference_identity(db: Session, request: Request) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    ref = get_reference_identity(db, request)
    return ref["ref_name"], ref["ref_nid"], ref["ref_job"], ref["account_nid"]


def get_verification_tool_definitions() -> list:
    """Return stateless LangChain tool definitions for binding schemas to the VLM."""

    @tool
    def run_image_forensics() -> str:
        """Inspect uploaded image integrity, resolution (>=300px), EXIF/PNG editing-software traces, and sharpness."""
        raise NotImplementedError("Use execute_forensics_tool for execution.")

    @tool
    def verify_dates_and_freshness(
        document_subtype: str,
        issue_date: Optional[str] = None,
        expiry_date: Optional[str] = None,
        maturity_date: Optional[str] = None,
        hire_date: Optional[str] = None,
    ) -> str:
        """Validate document issue recency, expiry/maturity date validity, and employment tenure rules.

        Args:
            document_subtype: Subtype (e.g. hr_salary_letter, payslip, bank_statement, commercial_register, tax_card, pension_statement, cd_pledge, salary_transfer_undertaking, bank_guarantee).
            issue_date: Document issue date string (YYYY-MM-DD or DD/MM/YYYY).
            expiry_date: Document expiry date string if applicable.
            maturity_date: Certificate/deposit maturity date if applicable.
            hire_date: Employee hiring/joining date if stated.
        """
        raise NotImplementedError("Use execute_dates_tool for execution.")

    @tool
    def verify_math_and_policy(
        document_subtype: str,
        basic_salary: Optional[Union[float, int, str]] = None,
        allowances: Optional[Union[float, int, str]] = None,
        gross_salary: Optional[Union[float, int, str]] = None,
        deductions: Optional[Union[float, int, str]] = None,
        net_salary: Optional[Union[float, int, str]] = None,
        written_net_amount_numeric: Optional[Union[float, int, str]] = None,
        average_monthly_salary_deposit: Optional[Union[float, int, str]] = None,
        guarantee_amount: Optional[Union[float, int, str]] = None,
    ) -> str:
        """Verify salary arithmetic, Arabic written-out amount parity, and guarantee LTV thresholds.

        Args:
            document_subtype: Detected document subtype.
            basic_salary: Basic monthly salary if stated.
            allowances: Fixed allowances/bonuses if stated.
            gross_salary: Gross monthly income if stated.
            deductions: Taxes and social insurance deductions if stated.
            net_salary: Net monthly salary or pension if stated.
            written_net_amount_numeric: Numeric equivalent of Arabic written-out salary (التفقيط) if present.
            average_monthly_salary_deposit: Average monthly salary credit on bank statement if applicable.
            guarantee_amount: CD/deposit/bank guarantee principal amount in EGP if applicable.
        """
        raise NotImplementedError("Use execute_math_tool for execution.")

    @tool
    def cross_check_customer_identity(
        holder_name: Optional[str] = None,
        national_id: Optional[str] = None,
        job_title: Optional[str] = None,
        employer_name: Optional[str] = None,
        document_subtype: Optional[str] = None,
    ) -> str:
        """Cross-check document holder National ID, Arabic full name, and job/employer against customer ID and bank account.

        Args:
            holder_name: Full name extracted from the document.
            national_id: 14-digit National ID if printed on the document (omit or pass null if not printed).
            job_title: Job title / profession stated on the document.
            employer_name: Employer or issuing bank/company name.
            document_subtype: Detected document subtype.
        """
        raise NotImplementedError("Use execute_identity_tool for execution.")

    @tool
    def search_bank_policy_kb(query: str) -> str:
        """Search NileOps bank policy knowledge base for document requirements, card limits, or KYC rules."""
        raise NotImplementedError("Use execute_kb_search_tool for execution.")

    return [
        run_image_forensics,
        verify_dates_and_freshness,
        verify_math_and_policy,
        cross_check_customer_identity,
        search_bank_policy_kb,
    ]


def execute_forensics_tool(file_path: str) -> dict[str, Any]:
    res = run_image_forensics_check(file_path)
    return {
        "output": res,
        "state_update": {
            "forensics_checks": res["checks"],
            "forensics_ran": True,
        },
    }


def execute_dates_tool(
    document_type: DocumentType | str,
    request_type: str,
    sub_type: Optional[str],
    today_iso: Optional[str],
    document_subtype: str,
    issue_date: Optional[str] = None,
    expiry_date: Optional[str] = None,
    maturity_date: Optional[str] = None,
    hire_date: Optional[str] = None,
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    for key, val in (
        ("issue_date", issue_date),
        ("expiry_date", expiry_date),
        ("maturity_date", maturity_date),
        ("hire_date", hire_date),
    ):
        if val is not None and str(val).strip():
            extracted[key] = val

    ref_today = date.fromisoformat(today_iso) if today_iso else None
    res = evaluate_dates_and_freshness(
        document_type=document_type,
        document_subtype=document_subtype,
        issue_date=issue_date,
        expiry_date=expiry_date,
        maturity_date=maturity_date,
        hire_date=hire_date,
        request_type=request_type,
        sub_type=sub_type,
        today=ref_today,
    )
    return {
        "output": res,
        "state_update": {
            "dates_checks": res["checks"],
            "dates_warnings": res["warnings"],
            "dates_ran": True,
            "detected_subtype": _normalize_subtype(document_subtype),
            "tool_extracted_fields": extracted,
        },
    }


def execute_math_tool(
    document_type: DocumentType | str,
    document_subtype: str,
    basic_salary: Optional[Union[float, int, str]] = None,
    allowances: Optional[Union[float, int, str]] = None,
    gross_salary: Optional[Union[float, int, str]] = None,
    deductions: Optional[Union[float, int, str]] = None,
    net_salary: Optional[Union[float, int, str]] = None,
    written_net_amount_numeric: Optional[Union[float, int, str]] = None,
    average_monthly_salary_deposit: Optional[Union[float, int, str]] = None,
    guarantee_amount: Optional[Union[float, int, str]] = None,
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    for key, val in (
        ("basic_salary", basic_salary),
        ("allowances", allowances),
        ("gross_salary", gross_salary),
        ("deductions", deductions),
        ("net_salary", net_salary),
        ("written_net_amount_numeric", written_net_amount_numeric),
        ("average_monthly_salary_deposit", average_monthly_salary_deposit),
        ("guarantee_amount", guarantee_amount),
    ):
        if val is not None:
            extracted[key] = val

    res = evaluate_math_and_policy(
        document_type=document_type,
        document_subtype=document_subtype,
        basic_salary=basic_salary,
        allowances=allowances,
        gross_salary=gross_salary,
        deductions=deductions,
        net_salary=net_salary,
        written_net_amount_numeric=written_net_amount_numeric,
        average_monthly_salary_deposit=average_monthly_salary_deposit,
        guarantee_amount=guarantee_amount,
    )
    return {
        "output": res,
        "state_update": {
            "math_checks": res["checks"],
            "math_warnings": res["warnings"],
            "math_ran": True,
            "detected_subtype": _normalize_subtype(document_subtype),
            "tool_extracted_fields": extracted,
        },
    }


def execute_identity_tool(
    reference_identity: dict[str, Optional[str]],
    income_employer_name: Optional[str] = None,
    holder_name: Optional[str] = None,
    national_id: Optional[str] = None,
    job_title: Optional[str] = None,
    employer_name: Optional[str] = None,
    document_subtype: Optional[str] = None,
    fallback_subtype: Optional[str] = None,
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    for key, val in (
        ("holder_name", holder_name),
        ("national_id", national_id),
        ("job_title", job_title),
        ("employer_name", employer_name),
    ):
        if val is not None and str(val).strip():
            extracted[key] = val

    res = evaluate_customer_identity(
        doc_holder_name=holder_name,
        doc_national_id=national_id,
        doc_job_title=job_title,
        doc_employer_name=employer_name,
        reference_name=reference_identity.get("ref_name"),
        reference_national_id=reference_identity.get("ref_nid"),
        reference_job=reference_identity.get("ref_job"),
        account_national_id=reference_identity.get("account_nid"),
        income_employer_name=income_employer_name,
        document_subtype=document_subtype or fallback_subtype,
    )
    return {
        "output": res,
        "state_update": {
            "identity_checks": res["checks"],
            "identity_warnings": res["warnings"],
            "identity_ran": True,
            "detected_subtype": _normalize_subtype(document_subtype),
            "tool_extracted_fields": extracted,
        },
    }


def execute_kb_search_tool(
    db: Session,
    query: str,
    embeddings: Optional[Any] = None,
) -> dict[str, Any]:
    try:
        results = retrieve_knowledge(db=db, query=query, embeddings=embeddings)
    except Exception:
        results = []

    kb_sources: list[str] = []
    for r in results:
        src = r.get("source_file")
        if src and src not in kb_sources:
            kb_sources.append(src)

    return {
        "output": {"results": results},
        "state_update": {"kb_sources": kb_sources},
    }


def apply_tool_state_update(
    state_dict: dict[str, Any],
    tool_name: str,
    state_update: dict[str, Any],
) -> dict[str, Any]:
    state = VerificationState.from_dict(state_dict)
    if tool_name:
        state.record_tool(tool_name)

    raw_subtype = state_update.get("detected_subtype")
    if isinstance(raw_subtype, str):
        normalized_subtype = _normalize_subtype(raw_subtype)
        if normalized_subtype:
            state.detected_subtype = normalized_subtype

    extracted_update = state_update.get("tool_extracted_fields")
    if isinstance(extracted_update, dict):
        state.tool_extracted_fields.update(copy.deepcopy(extracted_update))

    for key in _CHECK_LIST_KEYS:
        if key in state_update:
            setattr(state, key, copy.deepcopy(list(state_update[key] or [])))

    for key in _FLAG_KEYS:
        if key in state_update:
            setattr(state, key, bool(state_update[key]))

    for src in state_update.get("kb_sources") or []:
        if src and src not in state.kb_sources:
            state.kb_sources.append(src)

    return state.to_dict()


def _apply_update_in_place(
    state: VerificationState,
    tool_name: str,
    state_update: dict[str, Any],
) -> None:
    updated = VerificationState.from_dict(
        apply_tool_state_update(state.to_dict(), tool_name, state_update)
    )
    for f in fields(VerificationState):
        setattr(state, f.name, getattr(updated, f.name))


def build_verification_tools(
    db: Session,
    request: Request,
    document: Document,
    state: VerificationState,
    income_extracted_fields: Optional[dict[str, Any]] = None,
    embeddings: Optional[Any] = None,
    today: Optional[date] = None,
) -> list:
    """Build scoped LangChain tools for the VLM Document Verification Agent."""
    req_type_val = (
        request.request_type.value
        if hasattr(request.request_type, "value")
        else str(request.request_type)
    )
    reference_identity = get_reference_identity(db, request)
    income_employer = (income_extracted_fields or {}).get("employer_name")
    today_iso = today.isoformat() if today else None
    defs = {t.name: t for t in get_verification_tool_definitions()}

    def _run_image_forensics() -> str:
        result = execute_forensics_tool(document.file_path)
        _apply_update_in_place(state, "run_image_forensics", result["state_update"])
        return json.dumps(result["output"], ensure_ascii=False)

    def _verify_dates_and_freshness(
        document_subtype: str,
        issue_date: Optional[str] = None,
        expiry_date: Optional[str] = None,
        maturity_date: Optional[str] = None,
        hire_date: Optional[str] = None,
    ) -> str:
        result = execute_dates_tool(
            document_type=document.document_type,
            request_type=req_type_val,
            sub_type=request.sub_type,
            today_iso=today_iso,
            document_subtype=document_subtype,
            issue_date=issue_date,
            expiry_date=expiry_date,
            maturity_date=maturity_date,
            hire_date=hire_date,
        )
        _apply_update_in_place(state, "verify_dates_and_freshness", result["state_update"])
        return json.dumps(result["output"], ensure_ascii=False)

    def _verify_math_and_policy(
        document_subtype: str,
        basic_salary: Optional[Union[float, int, str]] = None,
        allowances: Optional[Union[float, int, str]] = None,
        gross_salary: Optional[Union[float, int, str]] = None,
        deductions: Optional[Union[float, int, str]] = None,
        net_salary: Optional[Union[float, int, str]] = None,
        written_net_amount_numeric: Optional[Union[float, int, str]] = None,
        average_monthly_salary_deposit: Optional[Union[float, int, str]] = None,
        guarantee_amount: Optional[Union[float, int, str]] = None,
    ) -> str:
        result = execute_math_tool(
            document_type=document.document_type,
            document_subtype=document_subtype,
            basic_salary=basic_salary,
            allowances=allowances,
            gross_salary=gross_salary,
            deductions=deductions,
            net_salary=net_salary,
            written_net_amount_numeric=written_net_amount_numeric,
            average_monthly_salary_deposit=average_monthly_salary_deposit,
            guarantee_amount=guarantee_amount,
        )
        _apply_update_in_place(state, "verify_math_and_policy", result["state_update"])
        return json.dumps(result["output"], ensure_ascii=False)

    def _cross_check_customer_identity(
        holder_name: Optional[str] = None,
        national_id: Optional[str] = None,
        job_title: Optional[str] = None,
        employer_name: Optional[str] = None,
        document_subtype: Optional[str] = None,
    ) -> str:
        result = execute_identity_tool(
            reference_identity=reference_identity,
            income_employer_name=income_employer,
            holder_name=holder_name,
            national_id=national_id,
            job_title=job_title,
            employer_name=employer_name,
            document_subtype=document_subtype,
            fallback_subtype=state.detected_subtype,
        )
        _apply_update_in_place(state, "cross_check_customer_identity", result["state_update"])
        return json.dumps(result["output"], ensure_ascii=False)

    def _search_bank_policy_kb(query: str) -> str:
        result = execute_kb_search_tool(db=db, query=query, embeddings=embeddings)
        _apply_update_in_place(state, "search_bank_policy_kb", result["state_update"])
        return json.dumps(result["output"], ensure_ascii=False)

    runners = {
        "run_image_forensics": _run_image_forensics,
        "verify_dates_and_freshness": _verify_dates_and_freshness,
        "verify_math_and_policy": _verify_math_and_policy,
        "cross_check_customer_identity": _cross_check_customer_identity,
        "search_bank_policy_kb": _search_bank_policy_kb,
    }
    return [
        StructuredTool.from_function(
            func=runners[name],
            name=stub.name,
            description=stub.description,
            args_schema=stub.args_schema,
        )
        for name, stub in defs.items()
    ]
