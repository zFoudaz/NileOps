from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch
import uuid

import pytest
from temporalio.exceptions import ApplicationError

from app.models.document import Document
from app.models.document_verification import DocumentVerification
from app.models.enums import AutoDecision, DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.temporal.verification_activities import (
    ALL_VERIFICATION_ACTIVITIES,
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
from tests.conftest import TestingSessionLocal


def _seed_credit_card_request(
    db_session,
    status: RequestStatus = RequestStatus.PENDING_REVIEW,
):
    user = User(
        name="أحمد محمد علي",
        email=f"verify_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="fakehash",
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    db_session.flush()

    req = Request(
        customer_id=user.id,
        request_type=RequestType.CARD_ISSUANCE,
        sub_type="credit",
        status=status,
    )
    db_session.add(req)
    db_session.flush()

    now = datetime.now(timezone.utc)
    doc_front = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path="requests/front.jpg",
        ocr_required=True,
        ocr_completed=True,
        extracted_data={"name": "أحمد محمد علي", "national_id": "29001011234567"},
        created_at=now - timedelta(minutes=5),
    )
    doc_back = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_BACK,
        file_path="requests/back.jpg",
        ocr_required=True,
        ocr_completed=True,
        extracted_data={"job": "مهندس برمجيات", "expiry_date": "2032-01-01"},
        created_at=now - timedelta(minutes=4),
    )
    # Intentionally create guarantee_proof before proof_of_income to test ordering.
    doc_guarantee = Document(
        request_id=req.id,
        document_type=DocumentType.GUARANTEE_PROOF,
        file_path="requests/guarantee.jpg",
        ocr_required=False,
        ocr_completed=False,
        created_at=now - timedelta(minutes=3),
    )
    doc_income = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path="requests/income.jpg",
        ocr_required=False,
        ocr_completed=False,
        created_at=now - timedelta(minutes=2),
    )
    db_session.add_all([doc_front, doc_back, doc_guarantee, doc_income])
    db_session.commit()
    for obj in (req, doc_front, doc_back, doc_income, doc_guarantee):
        db_session.refresh(obj)
    return req, doc_income, doc_guarantee


def test_all_verification_activities_exports_all_twelve():
    assert len(ALL_VERIFICATION_ACTIVITIES) == 12
    assert ALL_VERIFICATION_ACTIVITIES == [
        fetch_pending_verifications,
        prepare_verification_document,
        run_verifier_llm_turn_activity,
        verify_tool_image_forensics,
        verify_tool_dates_and_freshness,
        verify_tool_math_and_policy,
        verify_tool_customer_identity,
        verify_tool_search_policy_kb,
        save_document_verification_result,
        mark_single_document_verification_failed,
        finalize_verification_request,
        fail_pending_verifications,
    ]


def test_fetch_pending_verifications_orders_income_first_and_skips_completed_preserving_income_fields(
    db_session,
):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)

    # First check ordering when both are pending (income must come before guarantee).
    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        pending_both = fetch_pending_verifications(str(req.id))
    assert [d["document_type"] for d in pending_both["documents"]] == [
        DocumentType.PROOF_OF_INCOME.value,
        DocumentType.GUARANTEE_PROOF.value,
    ]
    assert pending_both["existing_income_extracted_fields"] is None

    # Now mark proof_of_income completed and guarantee_proof pending.
    dv_income = DocumentVerification(
        document_id=doc_income.id,
        request_id=req.id,
        status="completed",
        verdict="accepted",
        extracted_fields={"employer_name": "شركة النيل"},
    )
    dv_guarantee = DocumentVerification(
        document_id=doc_guarantee.id,
        request_id=req.id,
        status="pending",
    )
    db_session.add_all([dv_income, dv_guarantee])
    db_session.commit()

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        resumed = fetch_pending_verifications(str(req.id))

    assert resumed["documents"] == [
        {
            "document_id": str(doc_guarantee.id),
            "document_type": DocumentType.GUARANTEE_PROOF.value,
        }
    ]
    assert resumed["existing_income_extracted_fields"] == {"employer_name": "شركة النيل"}

    # Missing request returns empty payload cleanly.
    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        missing = fetch_pending_verifications(str(uuid.uuid4()))
    assert missing == {"documents": [], "existing_income_extracted_fields": None}


def test_prepare_verification_document_marks_running_and_returns_context(db_session):
    req, _, doc_guarantee = _seed_credit_card_request(db_session)
    dv_existing = DocumentVerification(
        document_id=doc_guarantee.id,
        request_id=req.id,
        status="pending",
        error_message="old error",
    )
    db_session.add(dv_existing)
    db_session.commit()

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        ctx = prepare_verification_document(
            request_id=str(req.id),
            document_id=str(doc_guarantee.id),
            income_extracted_fields={"employer_name": "شركة النيل"},
            today_iso="2026-12-25",
        )

    db_session.expire_all()
    dv = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_guarantee.id)
        .first()
    )
    assert dv.status == "running"
    assert dv.error_message is None

    assert ctx["request_id"] == str(req.id)
    assert ctx["document_id"] == str(doc_guarantee.id)
    assert ctx["document_type"] == DocumentType.GUARANTEE_PROOF.value
    assert ctx["today_iso"] == "2026-12-25"
    assert ctx["income_employer_name"] == "شركة النيل"
    assert isinstance(ctx["initial_messages"], list)
    assert len(ctx["initial_messages"]) >= 2
    assert "base64" not in json.dumps(ctx, ensure_ascii=False).lower()

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        with pytest.raises(ApplicationError) as exc_info:
            prepare_verification_document(
                request_id=str(uuid.uuid4()),
                document_id=str(doc_guarantee.id),
                income_extracted_fields=None,
                today_iso="2026-12-25",
            )
    assert exc_info.value.non_retryable is True


def test_tool_activities_ignore_unexpected_vlm_kwargs(db_session):
    dates_res = verify_tool_dates_and_freshness(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        request_type=RequestType.CARD_ISSUANCE.value,
        sub_type="credit",
        today_iso="2026-12-25",
        args={
            "document_subtype": "hr_salary_letter",
            "issue_date": "2026-12-01",
            "currency": "EGP",
            "extra_junk": 123,
        },
    )
    assert "output" in dates_res
    assert dates_res["state_update"]["dates_ran"] is True

    math_res = verify_tool_math_and_policy(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        args={
            "net_salary": 15000,
            "currency": "EGP",
            "extra_junk": 123,
        },
    )
    assert "output" in math_res
    assert math_res["state_update"]["math_ran"] is True

    identity_res = verify_tool_customer_identity(
        reference_identity={
            "ref_name": "أحمد محمد علي",
            "ref_nid": "29001011234567",
            "ref_job": "مهندس برمجيات",
            "account_nid": "29001011234567",
        },
        income_employer_name="شركة النيل",
        fallback_subtype="hr_salary_letter",
        args={
            "holder_name": "أحمد محمد علي",
            "currency": "EGP",
            "extra_junk": 123,
        },
    )
    assert "output" in identity_res
    assert identity_res["state_update"]["identity_ran"] is True

    with patch(
        "app.temporal.verification_activities.execute_forensics_tool",
        return_value={"output": {"checks": []}, "state_update": {"forensics_ran": True}},
    ) as mock_forensics:
        forensics_res = verify_tool_image_forensics("requests/income.jpg")
    mock_forensics.assert_called_once_with("requests/income.jpg")
    assert forensics_res["state_update"]["forensics_ran"] is True

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch(
             "app.temporal.verification_activities.execute_kb_search_tool",
             return_value={"output": {"results": []}, "state_update": {"kb_sources": []}},
         ) as mock_kb:
        kb_res = verify_tool_search_policy_kb("credit card policy")
    assert mock_kb.call_count == 1
    assert mock_kb.call_args.args[1] == "credit card policy"
    assert kb_res["output"] == {"results": []}


def test_run_verifier_llm_turn_activity_wraps_value_error_non_retryable():
    with patch(
        "app.temporal.verification_activities.run_verifier_llm_turn",
        side_effect=ValueError("bad provider"),
    ):
        with pytest.raises(ApplicationError) as exc_info:
            run_verifier_llm_turn_activity(
                file_path="requests/income.jpg",
                mime_type="image/jpeg",
                messages=[{"role": "user", "content": "check"}],
                bind_tools=True,
            )
    assert exc_info.value.non_retryable is True
    assert "bad provider" in str(exc_info.value)


def test_save_finalize_and_fail_pending_activities(db_session):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    db_session.add(
        ValidationResult(
            request_id=req.id,
            rule_name="id_expiry",
            passed=True,
            details={"message": "البطاقة سارية"},
        )
    )
    db_session.commit()

    clean_state = {
        "tools_used": [
            "run_image_forensics",
            "verify_dates_and_freshness",
            "verify_math_and_policy",
            "cross_check_customer_identity",
        ],
        "forensics_checks": [{"layer": "forensics", "name": "ok", "status": "pass", "reason": ""}],
        "dates_checks": [{"layer": "dates", "name": "ok", "status": "pass", "reason": ""}],
        "math_checks": [{"layer": "math", "name": "ok", "status": "pass", "reason": ""}],
        "identity_checks": [{"layer": "identity", "name": "ok", "status": "pass", "reason": ""}],
        "dates_warnings": [],
        "math_warnings": [],
        "identity_warnings": [],
        "tool_extracted_fields": {"employer_name": "شركة النيل", "net_salary": 18000},
        "detected_subtype": "hr_salary_letter",
        "forensics_ran": True,
        "dates_ran": True,
        "math_ran": True,
        "identity_ran": True,
        "kb_sources": [],
    }
    parsed_final = {
        "verdict": "accepted",
        "summary_ar": "مستند دخل سليم ومطابق.",
        "visual_assessment": {"detected_subtype": "hr_salary_letter"},
        "extracted_fields": {"holder_name": "أحمد محمد علي"},
        "out_of_band_checklist": ["التأكد من الختم الأصلي"],
    }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        saved_income = save_document_verification_result(
            request_id=str(req.id),
            document_id=str(doc_income.id),
            document_type=DocumentType.PROOF_OF_INCOME.value,
            model_name="test-model",
            state_dict=clean_state,
            parsed_final=parsed_final,
        )

    assert saved_income["status"] == "completed"
    assert saved_income["verdict"] == "accepted"
    assert saved_income["detected_subtype"] == "hr_salary_letter"
    assert saved_income["extracted_fields"]["employer_name"] == "شركة النيل"
    assert saved_income["extracted_fields"]["holder_name"] == "أحمد محمد علي"

    db_session.expire_all()
    dv_income = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_income.id)
        .first()
    )
    assert dv_income.status == "completed"
    assert dv_income.verdict == "accepted"
    assert dv_income.summary_ar == "مستند دخل سليم ومطابق."
    assert dv_income.model_name == "test-model"
    assert dv_income.tools_used == clean_state["tools_used"]
    assert dv_income.error_message is None
    assert isinstance(dv_income.checks, list)
    assert isinstance(dv_income.out_of_band_checklist, list)

    # Save guarantee_proof as completed/accepted so finalize sets AUTO_APPROVED.
    guarantee_state = dict(clean_state, detected_subtype="cd_pledge")
    guarantee_final = {
        "verdict": "accepted",
        "summary_ar": "إثبات ضمان سليم.",
        "visual_assessment": {"detected_subtype": "cd_pledge"},
        "extracted_fields": {"guarantee_amount": 50000},
    }
    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        save_document_verification_result(
            request_id=str(req.id),
            document_id=str(doc_guarantee.id),
            document_type=DocumentType.GUARANTEE_PROOF.value,
            model_name="test-model",
            state_dict=guarantee_state,
            parsed_final=guarantee_final,
        )
        decision = finalize_verification_request(str(req.id))

    assert decision == AutoDecision.AUTO_APPROVED.value
    db_session.expire_all()
    refreshed_req = db_session.query(Request).filter(Request.id == req.id).first()
    assert refreshed_req.auto_decision == AutoDecision.AUTO_APPROVED

    # Reset guarantee to running, keep income completed, and test fail_pending_verifications.
    dv_guarantee = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_guarantee.id)
        .first()
    )
    dv_guarantee.status = "running"
    db_session.commit()

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        failed_count = fail_pending_verifications(str(req.id), "workflow crashed")

    assert failed_count == 1
    db_session.expire_all()
    dv_income_after = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_income.id)
        .first()
    )
    dv_guarantee_after = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_guarantee.id)
        .first()
    )
    refreshed_req_after = db_session.query(Request).filter(Request.id == req.id).first()
    assert dv_income_after.status == "completed"
    assert dv_income_after.verdict == "accepted"
    assert dv_guarantee_after.status == "failed"
    assert dv_guarantee_after.verdict is None
    assert dv_guarantee_after.error_message == "workflow crashed"
    assert refreshed_req_after.auto_decision is None

    # Test mark_single_document_verification_failed creates or updates row with Arabic prefix.
    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal):
        mark_single_document_verification_failed(str(req.id), str(doc_guarantee.id), "boom")
    db_session.expire_all()
    dv_single_fail = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.document_id == doc_guarantee.id)
        .first()
    )
    assert dv_single_fail.status == "failed"
    assert dv_single_fail.verdict is None
    assert dv_single_fail.error_message == "تعذر إكمال الفحص الذكي للمستند: boom"
