import io
import uuid

from PIL import Image
import pytest

from app.models.document import Document
from app.models.enums import DocumentType, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.api.deps import create_access_token, get_password_hash
from app.utils import file_storage


def _make_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (60, 60), color="green")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _register_customer(client, email: str, name: str = "Customer") -> tuple[str, dict]:
    resp = client.post(
        "/api/auth/register",
        json={"name": name, "email": email, "password": "password123"},
    )
    assert resp.status_code == 201
    token = resp.json()["access_token"]
    return token, {"Authorization": f"Bearer {token}"}


def _create_employee_headers(db_session, email: str = "emp_content@example.com") -> dict:
    emp = User(
        name="Employee",
        email=email,
        password_hash=get_password_hash("password123"),
        role=UserRole.EMPLOYEE,
    )
    db_session.add(emp)
    db_session.commit()
    db_session.refresh(emp)
    token = create_access_token({"sub": str(emp.id), "role": UserRole.EMPLOYEE.value})
    return {"Authorization": f"Bearer {token}"}


def _upload_sample_doc(client, headers) -> tuple[str, str, bytes]:
    req_resp = client.post(
        "/api/requests/",
        json={"request_type": "account_opening", "sub_type": "individual"},
        headers=headers,
    )
    assert req_resp.status_code == 201
    req_id = req_resp.json()["id"]

    img_bytes = _make_jpeg_bytes()
    doc_resp = client.post(
        f"/api/requests/{req_id}/documents",
        data={"document_type": DocumentType.NATIONAL_ID_FRONT.value},
        files={"file": ("front.jpg", img_bytes, "image/jpeg")},
        headers=headers,
    )
    assert doc_resp.status_code == 201
    doc_data = doc_resp.json()
    assert doc_data["image_url"] == f"/api/documents/{doc_data['id']}/content"
    return req_id, doc_data["id"], img_bytes


def test_document_content_auth_and_headers(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(file_storage.settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(file_storage.settings, "UPLOAD_DIR", str(tmp_path / "uploads"))

    _, owner_headers = _register_customer(client, "owner_doc@example.com", "Owner")
    _, other_headers = _register_customer(client, "other_doc@example.com", "Other")
    emp_headers = _create_employee_headers(db_session)

    req_id, doc_id, img_bytes = _upload_sample_doc(client, owner_headers)

    # Unauthenticated -> 401
    unauth = client.get(f"/api/documents/{doc_id}/content")
    assert unauth.status_code == 401

    # Owner customer -> 200
    owner_resp = client.get(f"/api/documents/{doc_id}/content", headers=owner_headers)
    assert owner_resp.status_code == 200
    assert owner_resp.content == img_bytes
    assert owner_resp.headers["content-type"].startswith("image/jpeg")
    assert "private" in owner_resp.headers.get("cache-control", "")
    assert owner_resp.headers.get("x-content-type-options") == "nosniff"

    # Another customer -> 404
    other_resp = client.get(f"/api/documents/{doc_id}/content", headers=other_headers)
    assert other_resp.status_code == 404

    # Employee -> 200
    emp_resp = client.get(f"/api/documents/{doc_id}/content", headers=emp_headers)
    assert emp_resp.status_code == 200
    assert emp_resp.content == img_bytes

    # Employee detail response exposes authenticated content URL
    emp_detail = client.get(f"/api/employee/requests/{req_id}", headers=emp_headers)
    assert emp_detail.status_code == 200
    assert emp_detail.json()["documents"][0]["image_url"] == f"/api/documents/{doc_id}/content"

    # Customer extracted-data response exposes authenticated content URL
    extracted_resp = client.get(f"/api/requests/{req_id}/extracted-data", headers=owner_headers)
    assert extracted_resp.status_code == 200
    assert extracted_resp.json()["documents"][0]["image_url"] == f"/api/documents/{doc_id}/content"

    # Unknown document ID -> 404
    missing_id_resp = client.get(f"/api/documents/{uuid.uuid4()}/content", headers=emp_headers)
    assert missing_id_resp.status_code == 404


def test_document_content_missing_storage_object_returns_404(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(file_storage.settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(file_storage.settings, "UPLOAD_DIR", str(tmp_path / "uploads"))

    _, owner_headers = _register_customer(client, "missing_blob@example.com", "Owner")
    owner = db_session.query(User).filter(User.email == "missing_blob@example.com").first()

    req = Request(
        customer_id=owner.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
    )
    db_session.add(req)
    db_session.commit()
    db_session.refresh(req)

    doc = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path=f"{req.id}/does_not_exist.jpg",
        ocr_required=True,
        ocr_completed=False,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)

    resp = client.get(f"/api/documents/{doc.id}/content", headers=owner_headers)
    assert resp.status_code == 404
