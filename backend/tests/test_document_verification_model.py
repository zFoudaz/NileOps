import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_password_hash
from app.models.document import Document
from app.models.document_verification import DocumentVerification
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.schemas.document import DocumentResponse
from app.schemas.request import (
    EmployeeRequestResponse,
    ExtractedDataResponse,
    RequestResponse,
)


def _create_request_and_doc(db_session):
    user = User(
        name="أحمد حسن",
        email=f"dv_model_{uuid.uuid4().hex[:8]}@example.com",
        password_hash=get_password_hash("Password123!"),
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    db_session.flush()

    req = Request(
        customer_id=user.id,
        request_type=RequestType.CARD_ISSUANCE,
        sub_type="credit",
        status=RequestStatus.PENDING_REVIEW,
    )
    db_session.add(req)
    db_session.flush()

    doc = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path="uploads/income.png",
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(req)
    db_session.refresh(doc)
    return req, doc


def test_document_verification_crud_unique_and_cascade(db_session):
    req, doc = _create_request_and_doc(db_session)

    dv = DocumentVerification(
        document_id=doc.id,
        request_id=req.id,
        status="completed",
        verdict="accepted",
        detected_subtype="hr_salary_letter",
        summary_ar="تم قبول شهادة إثبات الدخل لاستيفائها الشروط.",
        extracted_fields={"net_salary": 29400},
        checks=[{"layer": "math", "name": "net_check", "status": "pass", "reason": "OK"}],
        warnings=[],
        out_of_band_checklist=["التواصل مع الموارد البشرية"],
        tools_used=["run_image_forensics"],
        model_name="ollama:qwen4",
    )
    db_session.add(dv)
    db_session.commit()
    db_session.refresh(dv)

    assert dv.id is not None
    assert doc.verification.id == dv.id
    assert len(req.document_verifications) == 1

    # Unique constraint on document_id
    dup = DocumentVerification(
        document_id=doc.id,
        request_id=req.id,
        status="pending",
    )
    db_session.add(dup)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Cascade delete when Request is deleted
    req_to_delete = db_session.query(Request).filter(Request.id == req.id).first()
    db_session.delete(req_to_delete)
    db_session.commit()
    assert db_session.query(DocumentVerification).filter(DocumentVerification.request_id == req.id).count() == 0


def test_schema_isolation_only_employee_response_exposes_verifications():
    assert "document_verifications" not in RequestResponse.model_fields
    assert "document_verifications" not in ExtractedDataResponse.model_fields
    assert "verification" not in DocumentResponse.model_fields
    assert "document_verifications" in EmployeeRequestResponse.model_fields
