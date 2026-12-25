from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import uuid
from unittest.mock import patch

from temporalio.exceptions import WorkflowAlreadyStartedError

from app.api.deps import create_access_token, get_password_hash
from app.models.document import Document
from app.models.document_verification import DocumentVerification
from app.models.enums import (
    AutoDecision,
    DocumentType,
    RequestStatus,
    RequestType,
    UserRole,
)
from app.models.request import Request
from app.models.user import User
from app.services.agent.tools import build_customer_tools
from app.services.verification.agent import VerificationAgentResult
from app.services.verification.service import verify_request_documents
from tests.conftest import TestingSessionLocal

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _sample_doc(rel_path: str) -> str:
    candidates = [
        REPO_ROOT / "sample_documents" / rel_path,
        Path("/app/sample_documents") / rel_path,
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    raise FileNotFoundError(rel_path)


def _register_customer(client, email: str, name: str = "محمد محمد أحمد حسنين") -> tuple[str, str]:
    resp = client.post(
        "/api/auth/register",
        json={"name": name, "email": email, "password": "Password123!"},
    )
    assert resp.status_code == 201
    return resp.json()["access_token"], resp.json()["user"]["id"] if "user" in resp.json() else ""


def _create_employee_token(db_session, email: str) -> str:
    emp = User(
        name="موظف المراجعة",
        email=email,
        password_hash=get_password_hash("EmpPass123!"),
        role=UserRole.EMPLOYEE,
    )
    db_session.add(emp)
    db_session.commit()
    db_session.refresh(emp)
    return create_access_token({"sub": str(emp.id), "email": emp.email, "role": emp.role.value})


def _seed_credit_card_ready_to_submit(db_session, cust_id: uuid.UUID) -> Request:
    req = Request(
        customer_id=cust_id,
        request_type=RequestType.CARD_ISSUANCE,
        sub_type="credit",
        status=RequestStatus.PENDING_CORRECTION,
    )
    db_session.add(req)
    db_session.flush()

    db_session.add_all(
        [
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_FRONT,
                file_path="uploads/nid_front.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={
                    "name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "address": "15 شارع النصر",
                },
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_BACK,
                file_path="uploads/nid_back.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={"expiry_date": "2031-10-14", "job": "مهندس برمجيات"},
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.PROOF_OF_RESIDENCE,
                file_path="uploads/res.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={"holder_name": "محمد محمد أحمد حسنين", "address": "15 شارع النصر"},
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.PROOF_OF_INCOME,
                file_path=_sample_doc("card_issuance/credit/proof_of_income.png"),
                ocr_required=False,
                ocr_completed=False,
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.GUARANTEE_PROOF,
                file_path=_sample_doc("card_issuance/credit/guarantee_proof.png"),
                ocr_required=False,
                ocr_completed=False,
            ),
        ]
    )
    db_session.commit()
    db_session.refresh(req)
    return req


def test_submit_triggers_dual_document_verification_and_employee_sees_summary_only(client, db_session):
    token, _ = _register_customer(client, f"flow_credit_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    emp_token = _create_employee_token(db_session, f"emp_flow_{uuid.uuid4().hex[:6]}@bank.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()
    req = _seed_credit_card_ready_to_submit(db_session, user.id)

    call_order: list[tuple[str, object]] = []

    def fake_agent(db, request, document, income_extracted_fields=None, **kwargs):
        dtype = document.document_type.value
        call_order.append((dtype, income_extracted_fields))
        if dtype == "proof_of_income":
            return VerificationAgentResult(
                verdict="accepted",
                detected_subtype="hr_salary_letter",
                summary_ar="تم قبول مفردات المرتب بصافي 29,400 ج.م.",
                extracted_fields={"employer_name": "شركة النيل", "net_salary": 29400},
                checks=[{"layer": "math_policy", "name": "net_salary_positive", "status": "pass", "reason": "OK"}],
                warnings=[],
                out_of_band_checklist=["التواصل مع الموارد البشرية"],
                tools_used=["run_image_forensics", "verify_math_and_policy"],
                model_name="ollama:qwen4",
            )
        return VerificationAgentResult(
            verdict="rejected",
            detected_subtype="cd_pledge",
            summary_ar="تم رفض شهادة الضمان لانتهاء تاريخ الاستحقاق.",
            extracted_fields={"guarantee_amount": 100000, "maturity_date": "2025-01-01"},
            checks=[{"layer": "dates", "name": "guarantee_maturity", "status": "fail", "reason": "منتهية"}],
            warnings=["ملاحظة"],
            out_of_band_checklist=["مراجعة النظام الأساسي"],
            tools_used=["run_image_forensics", "verify_dates_and_freshness"],
            model_name="ollama:qwen4",
        )

    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req.id}",
    ) as mock_start:
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    assert sub_resp.status_code == 200
    sub_data = sub_resp.json()
    assert sub_data["status"] == "pending_review"
    mock_start.assert_called_once_with(req.id)
    # Customer NEVER sees document_verifications or AI rejection
    assert "document_verifications" not in sub_data
    assert sub_data["auto_decision"] is None

    with patch("app.services.verification.service.SessionLocal", TestingSessionLocal), \
         patch("app.services.verification.service.run_document_verification_agent", side_effect=fake_agent):
        verify_request_documents(req.id)

    db_session.expire_all()

    # Dual document order: proof_of_income ran first, its extracted_fields passed to guarantee_proof
    assert [c[0] for c in call_order] == ["proof_of_income", "guarantee_proof"]
    assert call_order[0][1] is None
    assert call_order[1][1] == {"employer_name": "شركة النيل", "net_salary": 29400}

    # Employee sees both verifications, Arabic summaries, and auto_rejected
    emp_resp = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert emp_resp.status_code == 200
    emp_data = emp_resp.json()
    assert emp_data["auto_decision"] == "auto_rejected"
    assert len(emp_data["document_verifications"]) == 2
    assert emp_data["document_verifications"][0]["document_type"] == "proof_of_income"
    assert emp_data["document_verifications"][0]["verdict"] == "accepted"
    assert "29,400" in emp_data["document_verifications"][0]["summary_ar"]
    assert emp_data["document_verifications"][1]["document_type"] == "guarantee_proof"
    assert emp_data["document_verifications"][1]["verdict"] == "rejected"

    # Strict customer isolation across all customer endpoints and chat tools
    cust_detail = client.get(f"/api/requests/{req.id}", headers=cust_headers).json()
    assert "document_verifications" not in cust_detail
    assert cust_detail["auto_decision"] is None

    cust_list = client.get("/api/requests/", headers=cust_headers).json()
    assert "document_verifications" not in cust_list[0]
    assert cust_list[0]["auto_decision"] is None

    cust_ext = client.get(f"/api/requests/{req.id}/extracted-data", headers=cust_headers).json()
    assert "document_verifications" not in cust_ext
    assert cust_ext["auto_decision"] is None

    tools = {t.name: t for t in build_customer_tools(db_session, user)}
    chat_list = json.loads(tools["list_my_requests"].invoke({}))
    assert chat_list["requests"][0]["auto_decision"] is None
    chat_detail = json.loads(tools["get_request_details"].invoke({"request_id": str(req.id)}))
    assert "document_verifications" not in chat_detail
    assert chat_detail["auto_decision"] is None

    # Confirm no /reverify endpoint exists
    reverify_resp = client.post(f"/api/employee/requests/{req.id}/reverify", headers=emp_headers)
    assert reverify_resp.status_code in (404, 405)


def test_submit_starts_temporal_workflow_and_rolls_back_on_503(client, db_session):
    token, _ = _register_customer(client, f"flow_temporal_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()

    # 1. Temporal unavailable -> 503 and full rollback of status, auto_decision, and pending rows
    req = _seed_credit_card_ready_to_submit(db_session, user.id)
    req.auto_decision = AutoDecision.AUTO_APPROVED
    db_session.commit()

    with patch(
        "app.api.routes.requests.start_verification_workflow",
        side_effect=RuntimeError("temporal down"),
    ):
        fail_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    assert fail_resp.status_code == 503
    db_session.expire_all()
    rolled_back = db_session.query(Request).filter(Request.id == req.id).first()
    assert rolled_back.status == RequestStatus.PENDING_CORRECTION
    assert rolled_back.auto_decision == AutoDecision.AUTO_APPROVED
    assert (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req.id)
        .count()
        == 0
    )

    # 2. WorkflowAlreadyStartedError -> 409 Conflict
    req_conflict = _seed_credit_card_ready_to_submit(db_session, user.id)
    with patch(
        "app.api.routes.requests.start_verification_workflow",
        side_effect=WorkflowAlreadyStartedError(
            f"verify-docs-{req_conflict.id}",
            "DocumentVerificationWorkflow",
        ),
    ):
        conflict_resp = client.post(f"/api/requests/{req_conflict.id}/submit", headers=cust_headers)
    assert conflict_resp.status_code == 409
    db_session.expire_all()
    conflict_req = db_session.query(Request).filter(Request.id == req_conflict.id).first()
    assert conflict_req.status == RequestStatus.PENDING_REVIEW
    conflict_dvs = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req_conflict.id)
        .all()
    )
    assert len(conflict_dvs) == 2
    assert all(dv.status == "pending" for dv in conflict_dvs)

    # 3. Successful start -> 200, pending rows created, customer endpoints stay isolated
    req_ok = _seed_credit_card_ready_to_submit(db_session, user.id)
    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req_ok.id}",
    ) as mock_start:
        ok_resp = client.post(f"/api/requests/{req_ok.id}/submit", headers=cust_headers)

    assert ok_resp.status_code == 200
    mock_start.assert_called_once_with(req_ok.id)
    ok_data = ok_resp.json()
    assert ok_data["status"] == "pending_review"
    assert "document_verifications" not in ok_data
    assert ok_data["auto_decision"] is None

    db_session.expire_all()
    dvs = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req_ok.id)
        .all()
    )
    assert len(dvs) == 2
    assert all(dv.status == "pending" for dv in dvs)

    cust_detail = client.get(f"/api/requests/{req_ok.id}", headers=cust_headers).json()
    assert "document_verifications" not in cust_detail
    assert cust_detail["auto_decision"] is None


def test_submit_rejects_duplicate_submission_with_409(client, db_session):
    token, _ = _register_customer(client, f"flow_dup_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()

    for existing_status in (
        RequestStatus.PENDING_REVIEW,
        RequestStatus.APPROVED,
        RequestStatus.REJECTED,
    ):
        req = _seed_credit_card_ready_to_submit(db_session, user.id)
        req.status = existing_status
        income_doc = next(
            d for d in req.documents if d.document_type == DocumentType.PROOF_OF_INCOME
        )
        original_ts = datetime(2026, 12, 1, 10, 0, 0)
        dv = DocumentVerification(
            document_id=income_doc.id,
            request_id=req.id,
            status="completed",
            verdict="accepted",
            summary_ar="تم الفحص مسبقاً",
            created_at=original_ts,
            updated_at=original_ts,
        )
        db_session.add(dv)
        db_session.commit()

        with patch("app.api.routes.requests.start_verification_workflow") as mock_start:
            resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

        assert resp.status_code == 409, f"Expected 409 for status {existing_status}"
        mock_start.assert_not_called()

        db_session.expire_all()
        refreshed_dv = (
            db_session.query(DocumentVerification)
            .filter(DocumentVerification.document_id == income_doc.id)
            .first()
        )
        assert refreshed_dv is not None
        assert refreshed_dv.status == "completed"
        assert refreshed_dv.verdict == "accepted"
        assert refreshed_dv.summary_ar == "تم الفحص مسبقاً"
        assert refreshed_dv.updated_at.replace(tzinfo=None) == original_ts


def test_employee_verify_blocks_while_pending_and_unblocks_once_failed_or_completed(client, db_session):
    token, _ = _register_customer(client, f"flow_block_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    emp_token = _create_employee_token(db_session, f"emp_block_{uuid.uuid4().hex[:6]}@bank.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()
    req = _seed_credit_card_ready_to_submit(db_session, user.id)

    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req.id}",
    ):
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)
    assert sub_resp.status_code == 200

    # Backdate updated_at far past VERIFICATION_TIMEOUT_SECONDS -> employee GET must NOT auto-fail them
    stale_ts = datetime.now(timezone.utc) - timedelta(minutes=15)
    verifications = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req.id)
        .all()
    )
    for dv in verifications:
        dv.updated_at = stale_ts
    db_session.commit()

    detail_resp = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert detail_resp.status_code == 200
    assert all(dv["status"] == "pending" for dv in detail_resp.json()["document_verifications"])

    blocked_resp = client.post(
        f"/api/employee/requests/{req.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert blocked_resp.status_code == 409
    assert "in progress" in blocked_resp.json()["detail"].lower()

    # Same behavior when rows are 'running' and stale
    for dv in verifications:
        dv.status = "running"
        dv.updated_at = stale_ts
    db_session.commit()

    running_detail = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert running_detail.status_code == 200
    assert all(dv["status"] == "running" for dv in running_detail.json()["document_verifications"])

    running_blocked = client.post(
        f"/api/employee/requests/{req.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert running_blocked.status_code == 409

    # Once rows are marked 'failed', verify succeeds with 200
    for dv in verifications:
        dv.status = "failed"
    db_session.commit()

    approve_failed_resp = client.post(
        f"/api/employee/requests/{req.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert approve_failed_resp.status_code == 200
    assert approve_failed_resp.json()["status"] == "approved"

    # Once rows are marked 'completed', verify succeeds with 200
    req_done = _seed_credit_card_ready_to_submit(db_session, user.id)
    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req_done.id}",
    ):
        assert client.post(f"/api/requests/{req_done.id}/submit", headers=cust_headers).status_code == 200

    for dv in (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req_done.id)
        .all()
    ):
        dv.status = "completed"
        dv.verdict = "accepted"
    db_session.commit()

    approve_done_resp = client.post(
        f"/api/employee/requests/{req_done.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert approve_done_resp.status_code == 200
    assert approve_done_resp.json()["status"] == "approved"


def test_employee_verification_status_endpoint_is_read_only_and_employee_only(client, db_session):
    token, _ = _register_customer(client, f"flow_status_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    emp_token = _create_employee_token(db_session, f"emp_status_{uuid.uuid4().hex[:6]}@bank.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()
    req = _seed_credit_card_ready_to_submit(db_session, user.id)

    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req.id}",
    ):
        assert client.post(f"/api/requests/{req.id}/submit", headers=cust_headers).status_code == 200

    income_doc = next(d for d in req.documents if d.document_type == DocumentType.PROOF_OF_INCOME)
    guarantee_doc = next(d for d in req.documents if d.document_type == DocumentType.GUARANTEE_PROOF)
    stale_ts = datetime(2026, 12, 1, 8, 30, 0)

    dv_income = db_session.query(DocumentVerification).filter_by(document_id=income_doc.id).first()
    dv_guarantee = db_session.query(DocumentVerification).filter_by(document_id=guarantee_doc.id).first()
    dv_income.status = "completed"
    dv_income.verdict = "accepted"
    dv_income.detected_subtype = "hr_salary_letter"
    dv_income.updated_at = stale_ts
    dv_guarantee.status = "running"
    dv_guarantee.updated_at = stale_ts
    db_session.commit()

    # Customer gets 403 Forbidden
    cust_resp = client.get(
        f"/api/employee/requests/{req.id}/verification-status",
        headers=cust_headers,
    )
    assert cust_resp.status_code == 403

    # Employee gets live Temporal progress + DB document statuses without mutating DB
    started_at = datetime(2026, 12, 25, 20, 0, 0, tzinfo=timezone.utc)
    fake_progress = {
        "workflow_id": f"verify-docs-{req.id}",
        "run_id": "run-abc-123",
        "workflow_status": "running",
        "stage": "processing_documents",
        "current_document_id": str(guarantee_doc.id),
        "current_document_type": "guarantee_proof",
        "current_iteration": 2,
        "current_step": "llm_turn",
        "started_at": started_at,
        "closed_at": None,
    }
    with patch(
        "app.api.routes.employee.get_verification_workflow_status",
        return_value=fake_progress,
    ) as mock_status:
        emp_resp = client.get(
            f"/api/employee/requests/{req.id}/verification-status",
            headers=emp_headers,
        )
        emp_slash_resp = client.get(
            f"/api/employee/requests/{req.id}/verification-status/",
            headers=emp_headers,
        )

    assert emp_resp.status_code == 200
    assert emp_slash_resp.status_code == 200
    assert mock_status.call_count == 2
    data = emp_resp.json()
    assert data["request_id"] == str(req.id)
    assert data["request_status"] == "pending_review"
    assert data["workflow_id"] == f"verify-docs-{req.id}"
    assert data["run_id"] == "run-abc-123"
    assert data["workflow_status"] == "running"
    assert data["current_stage"] == "processing_documents"
    assert data["current_document_id"] == str(guarantee_doc.id)
    assert data["current_document_type"] == "guarantee_proof"
    assert data["current_iteration"] == 2
    assert data["current_step"] == "llm_turn"
    assert data["total_documents"] == 2
    assert data["completed_documents"] == 1
    assert data["pending_documents"] == 1
    assert data["started_at"] is not None
    assert data["closed_at"] is None
    assert [d["document_type"] for d in data["documents"]] == [
        "proof_of_income",
        "guarantee_proof",
    ]
    assert data["documents"][0]["status"] == "completed"
    assert data["documents"][0]["verdict"] == "accepted"
    assert data["documents"][0]["detected_subtype"] == "hr_salary_letter"
    assert data["documents"][1]["status"] == "running"

    # Confirm strictly read-only (stale 'running' row untouched)
    db_session.expire_all()
    dv_g_after = db_session.query(DocumentVerification).filter_by(document_id=guarantee_doc.id).first()
    assert dv_g_after.status == "running"
    assert dv_g_after.updated_at.replace(tzinfo=None) == stale_ts

    # Non-verifiable (youth) request returns not_started with zero counts and empty list
    youth_req = Request(
        customer_id=user.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="youth",
        status=RequestStatus.PENDING_REVIEW,
    )
    db_session.add(youth_req)
    db_session.commit()

    with patch(
        "app.api.routes.employee.get_verification_workflow_status",
        return_value=None,
    ):
        youth_resp = client.get(
            f"/api/employee/requests/{youth_req.id}/verification-status",
            headers=emp_headers,
        )

    assert youth_resp.status_code == 200
    youth_data = youth_resp.json()
    assert youth_data["workflow_id"] == f"verify-docs-{youth_req.id}"
    assert youth_data["workflow_status"] == "not_started"
    assert youth_data["total_documents"] == 0
    assert youth_data["completed_documents"] == 0
    assert youth_data["pending_documents"] == 0
    assert youth_data["documents"] == []

    # Missing request returns 404
    missing_resp = client.get(
        f"/api/employee/requests/{uuid.uuid4()}/verification-status",
        headers=emp_headers,
    )
    assert missing_resp.status_code == 404


def test_individual_account_accepted_flow_suppresses_auto_approved_for_customer(client, db_session):
    token, _ = _register_customer(client, f"flow_ind_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    emp_token = _create_employee_token(db_session, f"emp_ind_{uuid.uuid4().hex[:6]}@bank.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()
    req = Request(
        customer_id=user.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        status=RequestStatus.PENDING_CORRECTION,
    )
    db_session.add(req)
    db_session.flush()
    db_session.add_all(
        [
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_FRONT,
                file_path="uploads/ind_f.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={"name": "محمد محمد أحمد حسنين", "national_id": "29810150101235"},
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_BACK,
                file_path="uploads/ind_b.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={"expiry_date": "2031-10-14", "job": "مهندس برمجيات"},
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.PROOF_OF_INCOME,
                file_path=_sample_doc("card_issuance/credit/proof_of_income.png"),
                ocr_required=False,
                ocr_completed=False,
            ),
        ]
    )
    db_session.commit()

    def accept_agent(db, request, document, income_extracted_fields=None, **kwargs):
        return VerificationAgentResult(
            verdict="accepted",
            detected_subtype="hr_salary_letter",
            summary_ar="تم قبول مستند إثبات الدخل بعد استيفاء كافة الشروط.",
            extracted_fields={"holder_name": "محمد محمد أحمد حسنين", "net_salary": 29400},
            checks=[],
            warnings=[],
            out_of_band_checklist=["التحقق الهاتفي من جهة العمل"],
            tools_used=[
                "run_image_forensics",
                "verify_dates_and_freshness",
                "verify_math_and_policy",
                "cross_check_customer_identity",
            ],
            model_name="ollama:qwen4",
        )

    with patch(
        "app.api.routes.requests.start_verification_workflow",
        return_value=f"verify-docs-{req.id}",
    ) as mock_start:
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    assert sub_resp.status_code == 200
    assert sub_resp.json()["auto_decision"] is None
    mock_start.assert_called_once_with(req.id)

    with patch("app.services.verification.service.SessionLocal", TestingSessionLocal), \
         patch("app.services.verification.service.run_document_verification_agent", side_effect=accept_agent):
        verify_request_documents(req.id)

    db_session.expire_all()
    emp_resp = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert emp_resp.status_code == 200
    assert emp_resp.json()["auto_decision"] == "auto_approved"
    assert emp_resp.json()["document_verifications"][0]["verdict"] == "accepted"

    # Customer still sees auto_decision=None
    assert client.get(f"/api/requests/{req.id}", headers=cust_headers).json()["auto_decision"] is None


def test_submit_retry_when_prior_workflow_still_running_preserves_completed_rows_and_heals_status(
    client,
    db_session,
):
    token, _ = _register_customer(client, f"flow_retry_race_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    user = (
        db_session.query(User)
        .order_by(User.created_at.desc())
        .filter(User.role == UserRole.CUSTOMER)
        .first()
    )
    req = _seed_credit_card_ready_to_submit(db_session, user.id)
    income_doc = next(d for d in req.documents if d.document_type == DocumentType.PROOF_OF_INCOME)
    guarantee_doc = next(d for d in req.documents if d.document_type == DocumentType.GUARANTEE_PROOF)

    db_session.add_all(
        [
            DocumentVerification(
                document_id=income_doc.id,
                request_id=req.id,
                status="completed",
                verdict="accepted",
                summary_ar="تم القبول",
            ),
            DocumentVerification(
                document_id=guarantee_doc.id,
                request_id=req.id,
                status="running",
            ),
        ]
    )
    db_session.commit()

    with patch(
        "app.api.routes.requests.get_verification_workflow_status",
        return_value={"workflow_status": "running"},
    ) as mock_get_status, patch(
        "app.api.routes.requests.start_verification_workflow",
        side_effect=AssertionError("start_verification_workflow must not be called"),
    ) as mock_start:
        resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    assert resp.status_code == 409
    mock_get_status.assert_called_once_with(req.id)
    mock_start.assert_not_called()

    db_session.expire_all()
    healed_req = db_session.query(Request).filter(Request.id == req.id).first()
    assert healed_req.status == RequestStatus.PENDING_REVIEW

    dv_income = db_session.query(DocumentVerification).filter_by(document_id=income_doc.id).first()
    dv_guarantee = (
        db_session.query(DocumentVerification).filter_by(document_id=guarantee_doc.id).first()
    )
    assert dv_income.status == "completed"
    assert dv_income.verdict == "accepted"
    assert dv_income.summary_ar == "تم القبول"
    assert dv_guarantee.status == "running"
