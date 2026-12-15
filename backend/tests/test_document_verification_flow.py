from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import uuid
from unittest.mock import patch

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
from app.services.verification.service import recover_stuck_verifications, verify_request_documents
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

    with patch("app.services.verification.service.SessionLocal", TestingSessionLocal), \
         patch("app.services.verification.service.run_document_verification_agent", side_effect=fake_agent):
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    db_session.expire_all()

    assert sub_resp.status_code == 200
    sub_data = sub_resp.json()
    assert sub_data["status"] == "pending_review"
    # Customer NEVER sees document_verifications or AI rejection
    assert "document_verifications" not in sub_data
    assert sub_data["auto_decision"] is None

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


def test_blocking_verify_while_verification_in_progress_and_stale_recovery(client, db_session):
    token, _ = _register_customer(client, f"flow_block_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {token}"}
    emp_token = _create_employee_token(db_session, f"emp_block_{uuid.uuid4().hex[:6]}@bank.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    user = db_session.query(User).order_by(User.created_at.desc()).filter(User.role == UserRole.CUSTOMER).first()
    req = _seed_credit_card_ready_to_submit(db_session, user.id)

    # Patch background task so verifications remain 'pending' in-flight
    with patch("app.api.routes.requests.verify_request_documents"):
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)
    assert sub_resp.status_code == 200

    # Employee tries to approve while verification is pending -> 409 Conflict
    blocked_resp = client.post(
        f"/api/employee/requests/{req.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert blocked_resp.status_code == 409
    assert "in progress" in blocked_resp.json()["detail"].lower()

    # Simulate stale verification exceeding timeout -> auto-transitions to 'failed' and unblocks employee
    verifications = (
        db_session.query(DocumentVerification)
        .filter(DocumentVerification.request_id == req.id)
        .all()
    )
    for dv in verifications:
        dv.updated_at = datetime.now(timezone.utc) - timedelta(minutes=15)
    db_session.commit()

    detail_resp = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert detail_resp.status_code == 200
    assert all(dv["status"] == "failed" for dv in detail_resp.json()["document_verifications"])

    # Now employee can decide normally
    approve_resp = client.post(
        f"/api/employee/requests/{req.id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert approve_resp.status_code == 200
    assert approve_resp.json()["status"] == "approved"


def test_recover_stuck_verifications_on_startup(db_session):
    user = User(
        name="اختبار استعادة",
        email=f"rec_{uuid.uuid4().hex[:6]}@example.com",
        password_hash=get_password_hash("Password123!"),
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    db_session.flush()

    req = Request(
        customer_id=user.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        status=RequestStatus.PENDING_REVIEW,
    )
    db_session.add(req)
    db_session.flush()

    doc = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path="uploads/inc.png",
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add(doc)
    db_session.flush()

    dv = DocumentVerification(
        document_id=doc.id,
        request_id=req.id,
        status="running",
    )
    db_session.add(dv)
    db_session.commit()

    count = recover_stuck_verifications(db=db_session)
    assert count == 1
    db_session.refresh(dv)
    assert dv.status == "failed"
    assert dv.error_message is not None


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
            tools_used=["run_image_forensics", "verify_dates_and_freshness", "verify_math_and_policy", "cross_check_customer_identity"],
            model_name="ollama:qwen4",
        )

    with patch("app.services.verification.service.SessionLocal", TestingSessionLocal), \
         patch("app.services.verification.service.run_document_verification_agent", side_effect=accept_agent):
        sub_resp = client.post(f"/api/requests/{req.id}/submit", headers=cust_headers)

    assert sub_resp.status_code == 200
    assert sub_resp.json()["auto_decision"] is None

    db_session.expire_all()
    emp_resp = client.get(f"/api/employee/requests/{req.id}", headers=emp_headers)
    assert emp_resp.status_code == 200
    assert emp_resp.json()["auto_decision"] == "auto_approved"
    assert emp_resp.json()["document_verifications"][0]["verdict"] == "accepted"

    # Customer still sees auto_decision=None
    assert client.get(f"/api/requests/{req.id}", headers=cust_headers).json()["auto_decision"] is None

