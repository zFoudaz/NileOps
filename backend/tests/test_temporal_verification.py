import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
from unittest.mock import patch
import uuid

from PIL import Image, ImageDraw
import pytest
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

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


# ---------------------------------------------------------------------------
# Temporal Workflow Integration Tests
# ---------------------------------------------------------------------------


def _make_test_image_bytes(software_exif: str | None = None) -> bytes:
    """Create a 400x400 high-contrast JPEG that passes sharpness and resolution checks."""
    img = Image.new("RGB", (400, 400), color="white")
    draw = ImageDraw.Draw(img)
    for offset in range(20, 380, 40):
        draw.rectangle([offset, 30, offset + 20, 370], fill="black")
    buf = io.BytesIO()
    if software_exif:
        exif = img.getexif()
        exif[305] = software_exif
        img.save(buf, format="JPEG", exif=exif.tobytes())
    else:
        img.save(buf, format="JPEG")
    return buf.getvalue()


def _save_s3_image(fake_s3_storage, file_path: str, software_exif: str | None = None) -> None:
    folder, filename = file_path.rsplit("/", 1)
    fake_s3_storage.save_bytes(
        request_id=folder,
        filename=filename,
        content=_make_test_image_bytes(software_exif=software_exif),
        content_type="image/jpeg",
    )


def _clean_income_tool_calls(today_iso: str) -> list[dict]:
    return [
        {"id": "inc-f", "name": "run_image_forensics", "args": {}},
        {
            "id": "inc-d",
            "name": "verify_dates_and_freshness",
            "args": {
                "document_subtype": "hr_salary_letter",
                "issue_date": today_iso,
                "hire_date": "2020-01-01",
            },
        },
        {
            "id": "inc-m",
            "name": "verify_math_and_policy",
            "args": {
                "document_subtype": "hr_salary_letter",
                "basic_salary": 15000,
                "allowances": 5000,
                "gross_salary": 20000,
                "deductions": 2000,
                "net_salary": 18000,
                "written_net_amount_numeric": 18000,
            },
        },
        {
            "id": "inc-i",
            "name": "cross_check_customer_identity",
            "args": {
                "holder_name": "أحمد محمد علي",
                "national_id": "29001011234567",
                "job_title": "مهندس برمجيات",
                "employer_name": "شركة النيل",
                "document_subtype": "hr_salary_letter",
            },
        },
    ]


def _clean_guarantee_tool_calls(today_iso: str, maturity_iso: str) -> list[dict]:
    return [
        {"id": "gua-f", "name": "run_image_forensics", "args": {}},
        {
            "id": "gua-d",
            "name": "verify_dates_and_freshness",
            "args": {
                "document_subtype": "cd_pledge",
                "issue_date": today_iso,
                "maturity_date": maturity_iso,
            },
        },
        {
            "id": "gua-m",
            "name": "verify_math_and_policy",
            "args": {
                "document_subtype": "cd_pledge",
                "guarantee_amount": 50000,
            },
        },
        {
            "id": "gua-i",
            "name": "cross_check_customer_identity",
            "args": {
                "holder_name": "أحمد محمد علي",
                "national_id": "29001011234567",
                "employer_name": "شركة النيل",
                "document_subtype": "cd_pledge",
            },
        },
    ]


def _clean_visual_assessment(subtype: str) -> dict:
    return {
        "detected_subtype": subtype,
        "is_expected_document_type": True,
        "is_legible": True,
        "tampering_suspected": False,
        "is_complete_frame": True,
        "has_letterhead": True,
        "has_official_stamp": True,
        "has_signature": True,
        "has_required_undertaking_clause": True,
    }


def _run_verification_workflow(request_id: str, task_queue: str, activities=None):
    from app.temporal.verification_workflows import DocumentVerificationWorkflow

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[DocumentVerificationWorkflow],
                    activities=activities or ALL_VERIFICATION_ACTIVITIES,
                    activity_executor=executor,
                ):
                    handle = await env.client.start_workflow(
                        DocumentVerificationWorkflow.run,
                        request_id,
                        id=f"test-verify-{request_id}-{uuid.uuid4().hex[:6]}",
                        task_queue=task_queue,
                    )
                    result = await handle.result()
                    progress = await handle.query(DocumentVerificationWorkflow.get_progress)
                    return result, progress

    return asyncio.run(_run())


def test_verification_workflow_dual_document_happy_path(db_session, fake_s3_storage):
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

    _save_s3_image(fake_s3_storage, doc_income.file_path)
    _save_s3_image(fake_s3_storage, doc_guarantee.file_path)

    today = datetime.now(timezone.utc).date()
    today_iso = today.isoformat()
    maturity_iso = (today + timedelta(days=180)).isoformat()

    prepare_calls: list[tuple[str, object]] = []
    from app.services.verification.agent import build_verification_context as real_build_ctx

    def spy_build_ctx(db, request, document, income_extracted_fields=None, today_iso=None):
        prepare_calls.append((document.document_type.value, income_extracted_fields))
        return real_build_ctx(
            db=db,
            request=request,
            document=document,
            income_extracted_fields=income_extracted_fields,
            today_iso=today_iso,
        )

    turns: dict[str, int] = {}

    def fake_llm_turn(file_path, mime_type, messages, bind_tools=True):
        assert "data:image" not in json.dumps(messages, ensure_ascii=False)
        turns[file_path] = turns.get(file_path, 0) + 1
        turn_num = turns[file_path]
        if file_path == doc_income.file_path:
            if turn_num == 1:
                return {
                    "file_missing": False,
                    "content": "",
                    "tool_calls": _clean_income_tool_calls(today_iso),
                }
            return {
                "file_missing": False,
                "content": json.dumps(
                    {
                        "verdict": "accepted",
                        "summary_ar": "مستند دخل سليم ومطابق.",
                        "visual_assessment": _clean_visual_assessment("hr_salary_letter"),
                        "extracted_fields": {
                            "holder_name": "أحمد محمد علي",
                            "employer_name": "شركة النيل",
                        },
                    },
                    ensure_ascii=False,
                ),
                "tool_calls": [],
            }
        if turn_num == 1:
            return {
                "file_missing": False,
                "content": "",
                "tool_calls": _clean_guarantee_tool_calls(today_iso, maturity_iso),
            }
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "إثبات ضمان سليم ومطابق.",
                    "visual_assessment": _clean_visual_assessment("cd_pledge"),
                    "extracted_fields": {"guarantee_amount": 50000},
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.build_verification_context", side_effect=spy_build_ctx), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=fake_llm_turn):
        result, progress = _run_verification_workflow(str(req.id), "test-verify-happy")

    assert len(prepare_calls) == 2
    assert prepare_calls[0][0] == DocumentType.PROOF_OF_INCOME.value
    assert prepare_calls[0][1] is None
    assert prepare_calls[1][0] == DocumentType.GUARANTEE_PROOF.value
    assert isinstance(prepare_calls[1][1], dict)
    assert prepare_calls[1][1]["employer_name"] == "شركة النيل"

    assert result == {
        "request_id": str(req.id),
        "auto_decision": AutoDecision.AUTO_APPROVED.value,
        "processed_documents": 2,
        "failed_documents": {},
    }
    assert progress == {
        "stage": "completed",
        "total_documents": 2,
        "completed_documents": 2,
        "current_document_id": None,
        "current_document_type": None,
        "current_iteration": 0,
        "current_step": None,
        "failed_documents": {},
    }

    db_session.expire_all()
    dv_income = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    dv_guarantee = db_session.query(DocumentVerification).filter_by(document_id=doc_guarantee.id).first()
    refreshed_req = db_session.query(Request).filter_by(id=req.id).first()
    assert dv_income.status == "completed"
    assert dv_income.verdict == "accepted"
    assert dv_guarantee.status == "completed"
    assert dv_guarantee.verdict == "accepted"
    assert refreshed_req.auto_decision == AutoDecision.AUTO_APPROVED


def test_verification_workflow_mid_loop_retry_does_not_rerun_earlier_turns(
    db_session,
    fake_s3_storage,
):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    # Mark guarantee completed so only proof_of_income executes the retry scenario.
    db_session.add(
        DocumentVerification(
            document_id=doc_guarantee.id,
            request_id=req.id,
            status="completed",
            verdict="accepted",
        )
    )
    db_session.commit()
    _save_s3_image(fake_s3_storage, doc_income.file_path)

    today_iso = datetime.now(timezone.utc).date().isoformat()
    counts = {
        "turn1": 0,
        "turn2": 0,
        "forensics": 0,
        "dates": 0,
        "math": 0,
        "identity": 0,
    }

    from app.services.verification.tools import (
        execute_dates_tool as real_dates,
        execute_forensics_tool as real_forensics,
        execute_identity_tool as real_identity,
        execute_math_tool as real_math,
    )

    def count_forensics(*args, **kwargs):
        counts["forensics"] += 1
        return real_forensics(*args, **kwargs)

    def count_dates(*args, **kwargs):
        counts["dates"] += 1
        return real_dates(*args, **kwargs)

    def count_math(*args, **kwargs):
        counts["math"] += 1
        return real_math(*args, **kwargs)

    def count_identity(*args, **kwargs):
        counts["identity"] += 1
        return real_identity(*args, **kwargs)

    def flaky_llm_turn(file_path, mime_type, messages, bind_tools=True):
        has_tool_results = any(m.get("role") == "tool" for m in messages)
        if not has_tool_results:
            counts["turn1"] += 1
            return {
                "file_missing": False,
                "content": "",
                "tool_calls": _clean_income_tool_calls(today_iso),
            }
        counts["turn2"] += 1
        if counts["turn2"] == 1:
            raise ConnectionError("Temporary VLM drop")
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "مستند دخل سليم.",
                    "visual_assessment": _clean_visual_assessment("hr_salary_letter"),
                    "extracted_fields": {"holder_name": "أحمد محمد علي"},
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=flaky_llm_turn), \
         patch("app.temporal.verification_activities.execute_forensics_tool", side_effect=count_forensics), \
         patch("app.temporal.verification_activities.execute_dates_tool", side_effect=count_dates), \
         patch("app.temporal.verification_activities.execute_math_tool", side_effect=count_math), \
         patch("app.temporal.verification_activities.execute_identity_tool", side_effect=count_identity):
        result, progress = _run_verification_workflow(str(req.id), "test-verify-mid-retry")

    assert counts == {
        "turn1": 1,
        "turn2": 2,
        "forensics": 1,
        "dates": 1,
        "math": 1,
        "identity": 1,
    }
    assert result["processed_documents"] == 1
    assert progress["stage"] == "completed"


def test_verification_workflow_guardrail_runs_skipped_tools_as_activities(
    db_session,
    fake_s3_storage,
):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    db_session.add(
        DocumentVerification(
            document_id=doc_guarantee.id,
            request_id=req.id,
            status="completed",
            verdict="accepted",
        )
    )
    db_session.commit()
    _save_s3_image(fake_s3_storage, doc_income.file_path, software_exif="Adobe Photoshop 2024")

    today_iso = datetime.now(timezone.utc).date().isoformat()
    tool_calls_ran = {"forensics": 0, "dates": 0, "math": 0, "identity": 0}

    from app.services.verification.tools import (
        execute_dates_tool as real_dates,
        execute_forensics_tool as real_forensics,
        execute_identity_tool as real_identity,
        execute_math_tool as real_math,
    )

    def track_forensics(*args, **kwargs):
        tool_calls_ran["forensics"] += 1
        return real_forensics(*args, **kwargs)

    def track_dates(*args, **kwargs):
        tool_calls_ran["dates"] += 1
        return real_dates(*args, **kwargs)

    def track_math(*args, **kwargs):
        tool_calls_ran["math"] += 1
        return real_math(*args, **kwargs)

    def track_identity(*args, **kwargs):
        tool_calls_ran["identity"] += 1
        return real_identity(*args, **kwargs)

    def skipping_llm_turn(file_path, mime_type, messages, bind_tools=True):
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "مستند سليم.",
                    "visual_assessment": _clean_visual_assessment("hr_salary_letter"),
                    "extracted_fields": {
                        "holder_name": "أحمد محمد علي",
                        "issue_date": today_iso,
                        "net_salary": 18000,
                    },
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=skipping_llm_turn), \
         patch("app.temporal.verification_activities.execute_forensics_tool", side_effect=track_forensics), \
         patch("app.temporal.verification_activities.execute_dates_tool", side_effect=track_dates), \
         patch("app.temporal.verification_activities.execute_math_tool", side_effect=track_math), \
         patch("app.temporal.verification_activities.execute_identity_tool", side_effect=track_identity):
        result, _ = _run_verification_workflow(str(req.id), "test-verify-guardrail")

    assert tool_calls_ran == {"forensics": 1, "dates": 1, "math": 1, "identity": 1}
    assert result["processed_documents"] == 1

    db_session.expire_all()
    dv = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    assert dv.status == "completed"
    assert dv.verdict == "rejected"
    tamper_checks = [c for c in dv.checks if c.get("name") == "metadata_tampering"]
    assert len(tamper_checks) == 1
    assert tamper_checks[0]["status"] == "fail"


def test_verification_workflow_missing_file_rejects_cleanly(db_session):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    db_session.add(
        DocumentVerification(
            document_id=doc_guarantee.id,
            request_id=req.id,
            status="completed",
            verdict="accepted",
        )
    )
    db_session.commit()

    forensics_calls = {"count": 0}
    from app.services.verification.tools import execute_forensics_tool as real_forensics

    def track_forensics(*args, **kwargs):
        forensics_calls["count"] += 1
        return real_forensics(*args, **kwargs)

    def missing_file_turn(file_path, mime_type, messages, bind_tools=True):
        return {"file_missing": True, "content": "", "tool_calls": []}

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=missing_file_turn), \
         patch("app.temporal.verification_activities.execute_forensics_tool", side_effect=track_forensics):
        result, progress = _run_verification_workflow(str(req.id), "test-verify-missing-file")

    assert forensics_calls["count"] == 1
    assert result["processed_documents"] == 1
    assert progress["stage"] == "completed"

    db_session.expire_all()
    dv = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    assert dv.status == "completed"
    assert dv.verdict == "rejected"


def test_verification_workflow_unknown_tool_call_continues_loop(db_session, fake_s3_storage):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    db_session.add(
        DocumentVerification(
            document_id=doc_guarantee.id,
            request_id=req.id,
            status="completed",
            verdict="accepted",
        )
    )
    db_session.commit()
    _save_s3_image(fake_s3_storage, doc_income.file_path)

    today_iso = datetime.now(timezone.utc).date().isoformat()
    seen_tool_messages: list[dict] = []
    turn_count = {"n": 0}

    def unknown_tool_llm_turn(file_path, mime_type, messages, bind_tools=True):
        turn_count["n"] += 1
        if turn_count["n"] == 1:
            return {
                "file_missing": False,
                "content": "",
                "tool_calls": [{"id": "x1", "name": "nonexistent_tool", "args": {}}],
            }
        seen_tool_messages.extend(m for m in messages if m.get("role") == "tool")
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "مستند دخل سليم.",
                    "visual_assessment": _clean_visual_assessment("hr_salary_letter"),
                    "extracted_fields": {
                        "holder_name": "أحمد محمد علي",
                        "issue_date": today_iso,
                        "net_salary": 18000,
                    },
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=unknown_tool_llm_turn):
        result, progress = _run_verification_workflow(str(req.id), "test-verify-unknown-tool")

    assert turn_count["n"] == 2
    assert len(seen_tool_messages) == 1
    assert seen_tool_messages[0]["tool_call_id"] == "x1"
    assert seen_tool_messages[0]["name"] == "nonexistent_tool"
    assert json.loads(seen_tool_messages[0]["content"]) == {
        "error": "Unknown tool: nonexistent_tool"
    }
    assert result["processed_documents"] == 1
    assert result["failed_documents"] == {}
    assert progress["stage"] == "completed"


def test_verification_workflow_doc1_permanent_failure_still_verifies_doc2(
    db_session,
    fake_s3_storage,
):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    _save_s3_image(fake_s3_storage, doc_income.file_path)
    _save_s3_image(fake_s3_storage, doc_guarantee.file_path)

    today = datetime.now(timezone.utc).date()
    today_iso = today.isoformat()
    maturity_iso = (today + timedelta(days=180)).isoformat()
    guarantee_turns = {"n": 0}

    def failing_doc1_llm_turn(file_path, mime_type, messages, bind_tools=True):
        if file_path == doc_income.file_path:
            raise ApplicationError("Permanent VLM error for income", non_retryable=True)
        guarantee_turns["n"] += 1
        if guarantee_turns["n"] == 1:
            return {
                "file_missing": False,
                "content": "",
                "tool_calls": _clean_guarantee_tool_calls(today_iso, maturity_iso),
            }
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "إثبات ضمان سليم.",
                    "visual_assessment": _clean_visual_assessment("cd_pledge"),
                    "extracted_fields": {"guarantee_amount": 50000},
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=failing_doc1_llm_turn), \
         patch(
             "app.temporal.verification_activities.compute_auto_decision",
             return_value=None,
         ) as mock_finalize:
        result, progress = _run_verification_workflow(str(req.id), "test-verify-doc1-fail")

    assert result["processed_documents"] == 1
    assert str(doc_income.id) in result["failed_documents"]
    assert "Permanent VLM error for income" in result["failed_documents"][str(doc_income.id)]
    assert progress["stage"] == "completed"
    assert progress["completed_documents"] == 1
    assert str(doc_income.id) in progress["failed_documents"]
    assert mock_finalize.call_count == 1

    db_session.expire_all()
    dv_income = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    dv_guarantee = db_session.query(DocumentVerification).filter_by(document_id=doc_guarantee.id).first()
    assert dv_income.status == "failed"
    assert dv_income.verdict is None
    assert "Permanent VLM error for income" in dv_income.error_message
    assert dv_guarantee.status == "completed"
    assert dv_guarantee.verdict == "accepted"


def test_verification_workflow_fatal_error_runs_compensation(db_session, fake_s3_storage):
    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    # Add an older pending verification row that the workflow skips (latest doc wins),
    # verifying fail_pending_verifications actually executes and only fails pending/running rows.
    doc_income_old = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path="requests/income_old.jpg",
        ocr_required=False,
        ocr_completed=False,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    db_session.add(doc_income_old)
    db_session.flush()
    db_session.add(
        DocumentVerification(
            document_id=doc_income_old.id,
            request_id=req.id,
            status="pending",
        )
    )
    db_session.commit()
    _save_s3_image(fake_s3_storage, doc_income.file_path)
    _save_s3_image(fake_s3_storage, doc_guarantee.file_path)

    today_iso = datetime.now(timezone.utc).date().isoformat()
    compute_calls = {"count": 0}

    def fail_finalize_once(*args, **kwargs):
        compute_calls["count"] += 1
        if compute_calls["count"] == 1:
            raise ApplicationError("Fatal finalize DB outage", non_retryable=True)
        return None

    def simple_llm_turn(file_path, mime_type, messages, bind_tools=True):
        subtype = "hr_salary_letter" if file_path == doc_income.file_path else "cd_pledge"
        return {
            "file_missing": False,
            "content": json.dumps(
                {
                    "verdict": "accepted",
                    "summary_ar": "مستند سليم.",
                    "visual_assessment": _clean_visual_assessment(subtype),
                    "extracted_fields": {
                        "holder_name": "أحمد محمد علي",
                        "issue_date": today_iso,
                        "net_salary": 18000,
                        "guarantee_amount": 50000,
                    },
                },
                ensure_ascii=False,
            ),
            "tool_calls": [],
        }

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=simple_llm_turn), \
         patch("app.temporal.verification_activities.compute_auto_decision", side_effect=fail_finalize_once):
        with pytest.raises(WorkflowFailureError):
            _run_verification_workflow(str(req.id), "test-verify-fatal")

    assert compute_calls["count"] == 2
    db_session.expire_all()
    dv_income = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    dv_guarantee = db_session.query(DocumentVerification).filter_by(document_id=doc_guarantee.id).first()
    dv_old = db_session.query(DocumentVerification).filter_by(document_id=doc_income_old.id).first()
    assert dv_income.status == "completed"
    assert dv_guarantee.status == "completed"
    assert dv_old.status == "failed"
    assert dv_old.verdict is None
    assert "Fatal finalize DB outage" in dv_old.error_message


def test_verification_workflow_cancellation_runs_compensation(db_session, fake_s3_storage):
    import threading
    from app.temporal.verification_workflows import DocumentVerificationWorkflow

    req, doc_income, doc_guarantee = _seed_credit_card_request(db_session)
    db_session.add_all(
        [
            DocumentVerification(
                document_id=doc_income.id,
                request_id=req.id,
                status="pending",
            ),
            DocumentVerification(
                document_id=doc_guarantee.id,
                request_id=req.id,
                status="pending",
            ),
        ]
    )
    db_session.commit()
    _save_s3_image(fake_s3_storage, doc_income.file_path)
    _save_s3_image(fake_s3_storage, doc_guarantee.file_path)

    activity_started = threading.Event()
    release_activity = threading.Event()

    def blocking_llm_turn(file_path, mime_type, messages, bind_tools=True):
        activity_started.set()
        release_activity.wait(timeout=15)
        return {"file_missing": False, "content": "{}", "tool_calls": []}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as executor:
                try:
                    async with Worker(
                        env.client,
                        task_queue="test-verify-cancel",
                        workflows=[DocumentVerificationWorkflow],
                        activities=ALL_VERIFICATION_ACTIVITIES,
                        activity_executor=executor,
                    ):
                        handle = await env.client.start_workflow(
                            DocumentVerificationWorkflow.run,
                            str(req.id),
                            id=f"test-verify-cancel-{req.id}-{uuid.uuid4().hex[:6]}",
                            task_queue="test-verify-cancel",
                        )
                        started = await asyncio.to_thread(activity_started.wait, 10)
                        assert started, "First run_verifier_llm_turn did not start in time"

                        await handle.cancel()
                        with pytest.raises(WorkflowFailureError):
                            await handle.result()
                        progress = await handle.query(DocumentVerificationWorkflow.get_progress)
                        return progress
                finally:
                    release_activity.set()

    with patch("app.temporal.verification_activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.verification_activities.run_verifier_llm_turn", side_effect=blocking_llm_turn):
        progress = asyncio.run(_run())

    assert progress["stage"] == "failed"
    assert progress["current_document_id"] is None
    assert progress["current_document_type"] is None
    assert progress["current_iteration"] == 0
    assert progress["current_step"] is None

    db_session.expire_all()
    dv_income = db_session.query(DocumentVerification).filter_by(document_id=doc_income.id).first()
    dv_guarantee = (
        db_session.query(DocumentVerification).filter_by(document_id=doc_guarantee.id).first()
    )
    assert dv_income.status == "failed"
    assert dv_income.verdict is None
    assert "تم إلغاء سير العمل" in dv_income.error_message
    assert dv_guarantee.status == "failed"
    assert dv_guarantee.verdict is None
    assert "تم إلغاء سير العمل" in dv_guarantee.error_message


# ---------------------------------------------------------------------------
# Config, Temporal Client & Dual-Queue Worker Tests
# ---------------------------------------------------------------------------


def test_verification_config_and_workflow_id():
    from app.config import settings
    from app.temporal.client import verification_workflow_id

    assert settings.TEMPORAL_TASK_QUEUE == "nileops-ocr"
    assert settings.TEMPORAL_MAX_CONCURRENT_ACTIVITIES == 4
    assert settings.TEMPORAL_VERIFICATION_TASK_QUEUE == "nileops-verification"
    assert settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES == 4
    assert not hasattr(settings, "VERIFICATION_USE_TEMPORAL")

    req_id = uuid.uuid4()
    assert verification_workflow_id(req_id) == f"verify-docs-{req_id}"
    assert verification_workflow_id(str(req_id)) == f"verify-docs-{req_id}"


def test_start_verification_workflow_uses_verification_queue_and_execution_timeout():
    from unittest.mock import AsyncMock, MagicMock
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

    from app.config import settings
    from app.temporal.client import start_verification_workflow
    from app.temporal.verification_workflows import DocumentVerificationWorkflow

    req_id = uuid.uuid4()
    mock_handle = MagicMock(id=f"verify-docs-{req_id}")
    mock_client = MagicMock()
    mock_client.start_workflow = AsyncMock(return_value=mock_handle)

    with patch(
        "app.temporal.client._get_or_connect_client",
        new=AsyncMock(return_value=mock_client),
    ):
        wf_id = start_verification_workflow(req_id)

    assert wf_id == f"verify-docs-{req_id}"
    mock_client.start_workflow.assert_awaited_once_with(
        DocumentVerificationWorkflow.run,
        str(req_id),
        id=f"verify-docs-{req_id}",
        task_queue=settings.TEMPORAL_VERIFICATION_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
        execution_timeout=timedelta(
            seconds=max(settings.VERIFICATION_TIMEOUT_SECONDS * 3, 900)
        ),
    )


def test_get_verification_workflow_status_handles_not_found_and_running():
    from unittest.mock import AsyncMock, MagicMock
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from app.temporal.client import get_verification_workflow_status
    from app.temporal.verification_workflows import DocumentVerificationWorkflow

    req_id = uuid.uuid4()
    wf_id = f"verify-docs-{req_id}"

    # Case 1: NOT_FOUND -> None
    not_found_handle = MagicMock()
    not_found_handle.describe = AsyncMock(
        side_effect=RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
    )
    not_found_client = MagicMock()
    not_found_client.get_workflow_handle.return_value = not_found_handle

    with patch(
        "app.temporal.client._get_or_connect_client",
        new=AsyncMock(return_value=not_found_client),
    ):
        assert get_verification_workflow_status(req_id) is None

    not_found_client.get_workflow_handle.assert_called_once_with(wf_id)

    # Case 2: RUNNING -> dict with workflow_status == "running" and progress keys
    now = datetime.now(timezone.utc)
    desc = MagicMock(
        id=wf_id,
        run_id="run-123",
        status=WorkflowExecutionStatus.RUNNING,
        start_time=now,
        close_time=None,
    )
    progress_payload = {
        "stage": "processing_documents",
        "total_documents": 2,
        "completed_documents": 1,
        "current_document_id": "doc-2",
        "current_document_type": "guarantee_proof",
        "current_iteration": 3,
        "current_step": "llm_turn",
        "failed_documents": {},
    }
    running_handle = MagicMock()
    running_handle.describe = AsyncMock(return_value=desc)
    running_handle.query = AsyncMock(return_value=progress_payload)
    running_client = MagicMock()
    running_client.get_workflow_handle.return_value = running_handle

    with patch(
        "app.temporal.client._get_or_connect_client",
        new=AsyncMock(return_value=running_client),
    ):
        status = get_verification_workflow_status(req_id)

    assert status is not None
    assert status["workflow_id"] == wf_id
    assert status["run_id"] == "run-123"
    assert status["workflow_status"] == "running"
    assert status["started_at"] == now
    assert status["closed_at"] is None
    for key, value in progress_payload.items():
        assert status[key] == value
    running_handle.query.assert_awaited_once_with(
        DocumentVerificationWorkflow.get_progress,
        rpc_timeout=timedelta(seconds=1.5),
    )


def test_worker_registers_both_ocr_and_verification_queues(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from app.config import settings
    from app.temporal import worker as temporal_worker
    from app.temporal.verification_workflows import DocumentVerificationWorkflow
    from app.temporal.workflows import OcrProcessingWorkflow

    monkeypatch.setattr(settings, "WORKER_HEALTH_PORT", "")
    monkeypatch.delenv("PORT", raising=False)

    mock_client = MagicMock()
    created_workers: list[MagicMock] = []
    worker_calls: list[tuple[tuple, dict]] = []

    def fake_worker(*args, **kwargs):
        w = MagicMock()
        w.run = AsyncMock(return_value=None)
        created_workers.append(w)
        worker_calls.append((args, kwargs))
        return w

    with patch(
        "app.temporal.worker._connect_with_retry",
        new=AsyncMock(return_value=mock_client),
    ), patch("app.temporal.worker.Worker", side_effect=fake_worker):
        asyncio.run(temporal_worker.run_worker())

    assert len(worker_calls) == 2
    assert len(created_workers) == 2

    ocr_args, ocr_kwargs = worker_calls[0]
    ver_args, ver_kwargs = worker_calls[1]

    assert ocr_args == (mock_client,)
    assert ocr_kwargs["task_queue"] == settings.TEMPORAL_TASK_QUEUE
    assert ocr_kwargs["workflows"] == [OcrProcessingWorkflow]
    assert ocr_kwargs["max_concurrent_activities"] == max(
        1, settings.TEMPORAL_MAX_CONCURRENT_ACTIVITIES
    )

    assert ver_args == (mock_client,)
    assert ver_kwargs["task_queue"] == settings.TEMPORAL_VERIFICATION_TASK_QUEUE
    assert ver_kwargs["workflows"] == [DocumentVerificationWorkflow]
    assert ver_kwargs["activities"] == ALL_VERIFICATION_ACTIVITIES
    assert len(ver_kwargs["activities"]) == 12
    assert ver_kwargs["max_concurrent_activities"] == max(
        1, settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES
    )
    assert ocr_kwargs["activity_executor"] is not ver_kwargs["activity_executor"]

    created_workers[0].run.assert_awaited_once()
    created_workers[1].run.assert_awaited_once()

