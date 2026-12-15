from dataclasses import dataclass, field
from datetime import date
import json
from typing import Any, Optional, Union

from langchain_core.tools import tool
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


def _get_reference_identity(db: Session, request: Request) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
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

    return ref_name, ref_nid, ref_job, account_nid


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
    ref_name, ref_nid, ref_job, account_nid = _get_reference_identity(db, request)
    income_employer = (income_extracted_fields or {}).get("employer_name")

    @tool
    def run_image_forensics() -> str:
        """Inspect uploaded image integrity, resolution (>=300px), EXIF/PNG editing-software traces, and sharpness."""
        state.record_tool("run_image_forensics")
        res = run_image_forensics_check(document.file_path)
        state.forensics_checks = res["checks"]
        state.forensics_ran = True
        return json.dumps(res, ensure_ascii=False)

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
        state.record_tool("verify_dates_and_freshness")
        if document_subtype and document_subtype.strip():
            state.detected_subtype = document_subtype.strip().lower()
        for key, val in (
            ("issue_date", issue_date),
            ("expiry_date", expiry_date),
            ("maturity_date", maturity_date),
            ("hire_date", hire_date),
        ):
            if val is not None and str(val).strip():
                state.tool_extracted_fields[key] = val

        res = evaluate_dates_and_freshness(
            document_type=document.document_type,
            document_subtype=document_subtype,
            issue_date=issue_date,
            expiry_date=expiry_date,
            maturity_date=maturity_date,
            hire_date=hire_date,
            request_type=req_type_val,
            sub_type=request.sub_type,
            today=today,
        )
        state.dates_checks = res["checks"]
        state.dates_warnings = res["warnings"]
        state.dates_ran = True
        return json.dumps(res, ensure_ascii=False)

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
        state.record_tool("verify_math_and_policy")
        if document_subtype and document_subtype.strip():
            state.detected_subtype = document_subtype.strip().lower()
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
                state.tool_extracted_fields[key] = val

        res = evaluate_math_and_policy(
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
        state.math_checks = res["checks"]
        state.math_warnings = res["warnings"]
        state.math_ran = True
        return json.dumps(res, ensure_ascii=False)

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
        state.record_tool("cross_check_customer_identity")
        if document_subtype and document_subtype.strip():
            state.detected_subtype = document_subtype.strip().lower()
        for key, val in (
            ("holder_name", holder_name),
            ("national_id", national_id),
            ("job_title", job_title),
            ("employer_name", employer_name),
        ):
            if val is not None and str(val).strip():
                state.tool_extracted_fields[key] = val

        res = evaluate_customer_identity(
            doc_holder_name=holder_name,
            doc_national_id=national_id,
            doc_job_title=job_title,
            doc_employer_name=employer_name,
            reference_name=ref_name,
            reference_national_id=ref_nid,
            reference_job=ref_job,
            account_national_id=account_nid,
            income_employer_name=income_employer,
            document_subtype=document_subtype or state.detected_subtype,
        )
        state.identity_checks = res["checks"]
        state.identity_warnings = res["warnings"]
        state.identity_ran = True
        return json.dumps(res, ensure_ascii=False)

    @tool
    def search_bank_policy_kb(query: str) -> str:
        """Search NileOps bank policy knowledge base for document requirements, card limits, or KYC rules."""
        state.record_tool("search_bank_policy_kb")
        try:
            results = retrieve_knowledge(db=db, query=query, embeddings=embeddings)
        except Exception:
            results = []
        for r in results:
            src = r.get("source_file")
            if src and src not in state.kb_sources:
                state.kb_sources.append(src)
        return json.dumps({"results": results}, ensure_ascii=False)

    return [
        run_image_forensics,
        verify_dates_and_freshness,
        verify_math_and_policy,
        cross_check_customer_identity,
        search_bank_policy_kb,
    ]
