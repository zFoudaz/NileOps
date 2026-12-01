import io
import uuid

from PIL import Image

from app.api.deps import create_access_token, get_password_hash
from app.models.bank_account import BankAccount
from app.models.document import Document
from app.models.enums import (
    AutoDecision,
    DocumentType,
    RequestStatus,
    RequestType,
    UserRole,
)
from app.models.request import Request
from app.models.user import User
from app.services.validation.business_rules import compute_auto_decision
from app.services.validation.cross_validator import validate_request


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), color=(20, 120, 80)).save(buf, format="PNG")
    return buf.getvalue()


def _register_customer(client, email: str, name: str = "عميل تجريبي") -> str:
    resp = client.post(
        "/api/auth/register",
        json={"name": name, "email": email, "password": "Password123!"},
    )
    assert resp.status_code == 201
    return resp.json()["access_token"]


def _create_employee_token(db_session, email: str) -> str:
    emp = User(
        name="موظف بنك",
        email=email,
        password_hash=get_password_hash("EmpPass123!"),
        role=UserRole.EMPLOYEE,
    )
    db_session.add(emp)
    db_session.commit()
    db_session.refresh(emp)
    return create_access_token({"sub": str(emp.id), "email": emp.email, "role": emp.role.value})


def _open_and_approve_account(
    client,
    db_session,
    cust_headers: dict,
    emp_headers: dict,
    *,
    name: str = "محمد محمد أحمد حسنين",
    national_id: str = "29810150101235",
    address: str = "15 شارع النصر - المعادي",
    expiry_date: str = "2027-01-01",
    job: str = "مهندس برمجيات",
    marital_status: str = "أعزب",
) -> dict:
    open_resp = client.post(
        "/api/requests/",
        json={"request_type": "account_opening", "sub_type": "individual"},
        headers=cust_headers,
    )
    assert open_resp.status_code == 201
    open_req_id = uuid.UUID(open_resp.json()["id"])

    db_session.add_all(
        [
            Document(
                request_id=open_req_id,
                document_type=DocumentType.NATIONAL_ID_FRONT,
                file_path="uploads/open_front.png",
                extracted_data={
                    "name": name,
                    "national_id": national_id,
                    "address": address,
                },
                ocr_completed=True,
            ),
            Document(
                request_id=open_req_id,
                document_type=DocumentType.NATIONAL_ID_BACK,
                file_path="uploads/open_back.png",
                extracted_data={
                    "expiry_date": expiry_date,
                    "job": job,
                    "marital_status": marital_status,
                },
                ocr_completed=True,
            ),
        ]
    )
    req_obj = db_session.query(Request).filter(Request.id == open_req_id).first()
    req_obj.status = RequestStatus.PENDING_REVIEW
    db_session.commit()

    verify_resp = client.post(
        f"/api/employee/requests/{open_req_id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert verify_resp.status_code == 200

    acc_resp = client.get("/api/accounts/me", headers=cust_headers)
    assert acc_resp.status_code == 200
    accounts = acc_resp.json()
    assert len(accounts) == 1
    return accounts[0]


def test_kyc_update_blocked_without_active_bank_account(client):
    token = _register_customer(client, f"kyc_noacc_{uuid.uuid4().hex[:6]}@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    for sub_type in ("id_renewal", "address_update", "full_kyc"):
        resp = client.post(
            "/api/requests/",
            json={"request_type": "kyc_update", "sub_type": sub_type},
            headers=headers,
        )
        assert resp.status_code == 400
        assert "حساب بنكي" in resp.json()["detail"]


def test_account_opening_populates_kyc_fields_on_bank_account(client, db_session):
    cust_token = _register_customer(client, f"open_kyc_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    emp_token = _create_employee_token(db_session, f"emp_open_{uuid.uuid4().hex[:6]}@nileops.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    account = _open_and_approve_account(
        client,
        db_session,
        cust_headers,
        emp_headers,
        expiry_date="2028/05/10",
        job="محاسب قانوني",
        marital_status="متزوج",
    )

    assert account["id_expiry_date"] == "2028-05-10"
    assert account["job"] == "محاسب قانوني"
    assert account["marital_status"] == "متزوج"
    assert account["updated_at"] is not None


def test_kyc_id_renewal_full_lifecycle(client, db_session):
    cust_token = _register_customer(
        client,
        f"kyc_renew_{uuid.uuid4().hex[:6]}@example.com",
        name="محمد محمد أحمد حسنين",
    )
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    emp_token = _create_employee_token(db_session, f"emp_renew_{uuid.uuid4().hex[:6]}@nileops.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    initial_acc = _open_and_approve_account(client, db_session, cust_headers, emp_headers)

    # 1. Create id_renewal KYC request
    kyc_resp = client.post(
        "/api/requests/",
        json={"request_type": "kyc_update", "sub_type": "id_renewal"},
        headers=cust_headers,
    )
    assert kyc_resp.status_code == 201
    kyc_data = kyc_resp.json()
    assert kyc_data["request_type"] == "kyc_update"
    assert kyc_data["sub_type"] == "id_renewal"
    assert kyc_data["required_documents"] == ["national_id_front", "national_id_back"]
    kyc_req_id = uuid.UUID(kyc_data["id"])

    front_doc = Document(
        request_id=kyc_req_id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path="uploads/kyc_front.png",
        extracted_data={
            "name": "محمد محمد أحمد حسنين",
            "national_id": "29810150101235",
            "address": "20 شارع التحرير - الدقي",
        },
        ocr_completed=True,
    )
    back_doc = Document(
        request_id=kyc_req_id,
        document_type=DocumentType.NATIONAL_ID_BACK,
        file_path="uploads/kyc_back.png",
        extracted_data={
            "expiry_date": "2033-12-01",
            "job": "مهندس أول",
            "marital_status": "متزوج",
        },
        ocr_completed=True,
    )
    db_session.add_all([front_doc, back_doc])
    db_session.commit()

    # 2. Validation passes when ID is valid and matches active account
    results = validate_request(kyc_req_id, db_session)
    by_rule = {r.rule_name: r for r in results}
    assert by_rule["id_expiry"].passed is True
    assert by_rule["bank_account_check"].passed is True
    assert compute_auto_decision(results, request_type=RequestType.KYC_UPDATE) == AutoDecision.AUTO_APPROVED

    # 3. Partial correction preserves untouched extracted_data fields; expiry_date stays locked
    lock_resp = client.patch(
        f"/api/requests/{kyc_req_id}/corrections",
        json={"document_id": str(back_doc.id), "corrected_fields": {"expiry_date": "2040-01-01"}},
        headers=cust_headers,
    )
    assert lock_resp.status_code == 400

    patch_resp = client.patch(
        f"/api/requests/{kyc_req_id}/corrections",
        json={"document_id": str(back_doc.id), "corrected_fields": {"job": "مدير هندسة برمجيات"}},
        headers=cust_headers,
    )
    assert patch_resp.status_code == 200

    # Submit for employee review
    sub_resp = client.post(f"/api/requests/{kyc_req_id}/submit", headers=cust_headers)
    assert sub_resp.status_code == 200
    assert sub_resp.json()["status"] == "pending_review"

    # 4. Employee detail exposes current_account before approval
    emp_detail = client.get(f"/api/employee/requests/{kyc_req_id}", headers=emp_headers)
    assert emp_detail.status_code == 200
    detail_json = emp_detail.json()
    assert detail_json["current_account"] is not None
    assert detail_json["current_account"]["id"] == initial_acc["id"]
    assert detail_json["current_account"]["id_expiry_date"] == "2027-01-01"
    assert detail_json["current_account"]["job"] == "مهندس برمجيات"
    assert detail_json["current_account"]["marital_status"] == "أعزب"

    # 5. Employee approves -> BankAccount updated with merged extracted + corrected fields
    verify_resp = client.post(
        f"/api/employee/requests/{kyc_req_id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert verify_resp.status_code == 200
    assert verify_resp.json()["status"] == "approved"

    acc_after = client.get("/api/accounts/me", headers=cust_headers).json()[0]
    assert acc_after["id_expiry_date"] == "2033-12-01"
    assert acc_after["job"] == "مدير هندسة برمجيات"
    assert acc_after["marital_status"] == "متزوج"
    assert acc_after["address"] == "20 شارع التحرير - الدقي"
    assert acc_after["holder_name"] == "محمد محمد أحمد حسنين"


def test_kyc_validation_auto_rejects_expired_and_mismatched_id(client, db_session):
    cust_token = _register_customer(client, f"kyc_rej_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    emp_token = _create_employee_token(db_session, f"emp_kyc_rej_{uuid.uuid4().hex[:6]}@nileops.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    _open_and_approve_account(client, db_session, cust_headers, emp_headers)

    kyc_resp = client.post(
        "/api/requests/",
        json={"request_type": "kyc_update", "sub_type": "id_renewal"},
        headers=cust_headers,
    )
    kyc_req_id = uuid.UUID(kyc_resp.json()["id"])

    front_doc = Document(
        request_id=kyc_req_id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path="uploads/front_bad.png",
        extracted_data={"national_id": "29810150101235"},
        ocr_completed=True,
    )
    back_doc = Document(
        request_id=kyc_req_id,
        document_type=DocumentType.NATIONAL_ID_BACK,
        file_path="uploads/back_expired.png",
        extracted_data={"expiry_date": "2020-01-01"},
        ocr_completed=True,
    )
    db_session.add_all([front_doc, back_doc])
    db_session.commit()

    # Expired ID -> auto_rejected
    expired_res = validate_request(kyc_req_id, db_session)
    assert next(r for r in expired_res if r.rule_name == "id_expiry").passed is False
    assert compute_auto_decision(expired_res, request_type=RequestType.KYC_UPDATE) == AutoDecision.AUTO_REJECTED

    # Valid expiry, mismatched NID -> auto_rejected
    back_doc.extracted_data = {"expiry_date": "2032-05-05"}
    front_doc.corrected_data = {"national_id": "29901010109999"}
    db_session.commit()

    mismatch_res = validate_request(kyc_req_id, db_session)
    assert next(r for r in mismatch_res if r.rule_name == "id_expiry").passed is True
    assert next(r for r in mismatch_res if r.rule_name == "bank_account_check").passed is False
    assert compute_auto_decision(mismatch_res, request_type=RequestType.KYC_UPDATE) == AutoDecision.AUTO_REJECTED


def test_kyc_address_update_prioritizes_proof_of_residence_and_full_kyc_visual_income(client, db_session):
    cust_token = _register_customer(client, f"kyc_addr_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    emp_token = _create_employee_token(db_session, f"emp_addr_{uuid.uuid4().hex[:6]}@nileops.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    _open_and_approve_account(client, db_session, cust_headers, emp_headers)

    addr_resp = client.post(
        "/api/requests/",
        json={"request_type": "kyc_update", "sub_type": "address_update"},
        headers=cust_headers,
    )
    assert addr_resp.status_code == 201
    assert addr_resp.json()["required_documents"] == [
        "national_id_front",
        "national_id_back",
        "proof_of_residence",
    ]
    addr_req_id = uuid.UUID(addr_resp.json()["id"])

    db_session.add_all(
        [
            Document(
                request_id=addr_req_id,
                document_type=DocumentType.NATIONAL_ID_FRONT,
                file_path="uploads/addr_front.png",
                extracted_data={
                    "name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "address": "عنوان قديم بالبطاقة",
                },
                ocr_completed=True,
            ),
            Document(
                request_id=addr_req_id,
                document_type=DocumentType.NATIONAL_ID_BACK,
                file_path="uploads/addr_back.png",
                extracted_data={"expiry_date": "2033-01-01", "job": "مهندس", "marital_status": "متزوج"},
                ocr_completed=True,
            ),
            Document(
                request_id=addr_req_id,
                document_type=DocumentType.PROOF_OF_RESIDENCE,
                file_path="uploads/addr_res.png",
                extracted_data={
                    "holder_name": "محمد محمد أحمد حسنين",
                    "address": "45 شارع التسعين الشمالي - التجمع الخامس",
                },
                ocr_completed=True,
            ),
        ]
    )
    req_obj = db_session.query(Request).filter(Request.id == addr_req_id).first()
    req_obj.status = RequestStatus.PENDING_REVIEW
    db_session.commit()

    verify_resp = client.post(
        f"/api/employee/requests/{addr_req_id}/verify",
        json={"decision": "approved"},
        headers=emp_headers,
    )
    assert verify_resp.status_code == 200

    acc = db_session.query(BankAccount).filter(BankAccount.national_id == "29810150101235").first()
    assert acc.address == "45 شارع التسعين الشمالي - التجمع الخامس"
    assert acc.id_expiry_date == "2033-01-01"

    # Full KYC required docs & proof_of_income visual-only (ocr_required=False)
    full_resp = client.post(
        "/api/requests/",
        json={"request_type": "kyc_update", "sub_type": "full_kyc"},
        headers=cust_headers,
    )
    assert full_resp.status_code == 201
    full_data = full_resp.json()
    assert full_data["required_documents"] == [
        "national_id_front",
        "national_id_back",
        "proof_of_residence",
        "proof_of_income",
    ]
    income_upload = client.post(
        f"/api/requests/{full_data['id']}/documents",
        data={"document_type": "proof_of_income"},
        files={"file": ("income.png", _make_png_bytes(), "image/png")},
        headers=cust_headers,
    )
    assert income_upload.status_code == 201
    assert income_upload.json()["ocr_required"] is False


def test_rejected_kyc_update_does_not_modify_bank_account(client, db_session):
    cust_token = _register_customer(client, f"kyc_nochange_{uuid.uuid4().hex[:6]}@example.com")
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    emp_token = _create_employee_token(db_session, f"emp_nochange_{uuid.uuid4().hex[:6]}@nileops.com")
    emp_headers = {"Authorization": f"Bearer {emp_token}"}

    _open_and_approve_account(
        client,
        db_session,
        cust_headers,
        emp_headers,
        address="العنوان الأصلي",
        expiry_date="2027-01-01",
        job="محاسب",
        marital_status="أعزب",
    )

    kyc_resp = client.post(
        "/api/requests/",
        json={"request_type": "kyc_update", "sub_type": "id_renewal"},
        headers=cust_headers,
    )
    kyc_req_id = uuid.UUID(kyc_resp.json()["id"])

    db_session.add(
        Document(
            request_id=kyc_req_id,
            document_type=DocumentType.NATIONAL_ID_BACK,
            file_path="uploads/back.png",
            extracted_data={"expiry_date": "2034-06-06", "job": "وظيفة جديدة", "marital_status": "متزوج"},
            ocr_completed=True,
        )
    )
    req_obj = db_session.query(Request).filter(Request.id == kyc_req_id).first()
    req_obj.status = RequestStatus.PENDING_REVIEW
    db_session.commit()

    verify_resp = client.post(
        f"/api/employee/requests/{kyc_req_id}/verify",
        json={"decision": "rejected", "reason": "صورة غير واضحة"},
        headers=emp_headers,
    )
    assert verify_resp.status_code == 200

    acc = client.get("/api/accounts/me", headers=cust_headers).json()[0]
    assert acc["address"] == "العنوان الأصلي"
    assert acc["id_expiry_date"] == "2027-01-01"
    assert acc["job"] == "محاسب"
    assert acc["marital_status"] == "أعزب"
