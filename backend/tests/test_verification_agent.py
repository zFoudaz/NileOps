from datetime import date
import io
import json
from pathlib import Path
import uuid
from unittest.mock import patch

from langchain_core.messages import AIMessage
from PIL import Image, ImageDraw

from app.api.deps import get_password_hash
from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.services.verification.agent import run_document_verification_agent

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _sample_doc(rel_path: str) -> Path:
    candidates = [
        REPO_ROOT / "sample_documents" / rel_path,
        Path("/app/sample_documents") / rel_path,
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(rel_path)


class ScriptedFakeVLM:
    def __init__(self, responses: list[AIMessage]):
        self._responses = list(responses)
        self.invocations: list[list] = []

    def bind_tools(self, tools):
        self.bound_tools = tools
        return self

    def invoke(self, messages):
        self.invocations.append(messages)
        if not self._responses:
            return AIMessage(content="{}")
        return self._responses.pop(0)


def _seed_credit_request(db_session, income_path: str):
    user = User(
        name="محمد محمد أحمد حسنين",
        email=f"agent_test_{uuid.uuid4().hex[:8]}@example.com",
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

    id_front = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path="uploads/id_front.png",
        ocr_required=True,
        ocr_completed=True,
        extracted_data={
            "name": "محمد محمد أحمد حسنين",
            "national_id": "29810150101235",
            "address": "15 شارع النصر - المعادي",
        },
    )
    id_back = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_BACK,
        file_path="uploads/id_back.png",
        ocr_required=True,
        ocr_completed=True,
        extracted_data={
            "expiry_date": "2031-10-14",
            "job": "مهندس برمجيات",
        },
    )
    income_doc = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path=income_path,
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add_all([id_front, id_back, income_doc])
    db_session.commit()
    db_session.refresh(req)
    db_session.refresh(income_doc)
    return req, income_doc


def test_agent_happy_path_receives_image_directly_and_accepts(db_session, fake_s3_storage):
    income_path = fake_s3_storage.save_bytes(
        "sample",
        "proof_of_income.png",
        _sample_doc("card_issuance/credit/proof_of_income.png").read_bytes(),
        "image/png",
    )
    req, income_doc = _seed_credit_request(db_session, income_path)

    tool_turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "run_image_forensics", "args": {}, "id": "c1"},
            {
                "name": "verify_dates_and_freshness",
                "args": {
                    "document_subtype": "hr_salary_letter",
                    "issue_date": "2026-11-20",
                    "hire_date": "2021-03-01",
                },
                "id": "c2",
            },
            {
                "name": "verify_math_and_policy",
                "args": {
                    "document_subtype": "hr_salary_letter",
                    "basic_salary": 25000,
                    "allowances": 10000,
                    "gross_salary": 35000,
                    "deductions": 5600,
                    "net_salary": 29400,
                    "written_net_amount_numeric": 29400,
                },
                "id": "c3",
            },
            {
                "name": "cross_check_customer_identity",
                "args": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "job_title": "مهندس برمجيات أول",
                    "employer_name": "شركة النيل للحلول البرمجية المتطورة",
                    "document_subtype": "hr_salary_letter",
                },
                "id": "c4",
            },
        ],
    )
    final_turn = AIMessage(
        content=json.dumps(
            {
                "visual_assessment": {
                    "is_expected_document_type": True,
                    "detected_subtype": "hr_salary_letter",
                    "has_letterhead": True,
                    "has_official_stamp": True,
                    "has_signature": True,
                    "is_legible": True,
                    "is_complete_frame": True,
                    "tampering_suspected": False,
                    "visual_notes": "ترويسة واضحة وختم حي وتوقيع مدير الموارد البشرية",
                },
                "extracted_fields": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "employer_name": "شركة النيل للحلول البرمجية المتطورة",
                    "net_salary": 29400,
                    "issue_date": "2026-11-20",
                },
                "verdict": "accepted",
                "summary_ar": "تم قبول شهادة مفردات المرتب الصادرة باسم محمد محمد أحمد حسنين بصافي دخل شهري 29,400 ج.م، بعد التأكد من وضوح الختم والتوقيع وسلامة الحسابات وتطابق الرقم القومي.",
                "out_of_band_checklist": ["الاتصال بإدارة الموارد البشرية بشركة النيل عبر رقم أرضي رسمي."],
            },
            ensure_ascii=False,
        )
    )
    fake_vlm = ScriptedFakeVLM([tool_turn, final_turn])

    result = run_document_verification_agent(
        db=db_session,
        request=req,
        document=income_doc,
        llm=fake_vlm,
        today=date(2026, 12, 15),
    )

    assert result.verdict == "accepted"
    assert result.detected_subtype == "hr_salary_letter"
    assert "29,400" in result.summary_ar
    assert set(result.tools_used) == {
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
    }
    # Confirm image was passed directly in initial HumanMessage without any OCR wrapper tool
    human_msg = fake_vlm.invocations[0][1]
    assert isinstance(human_msg.content, list)
    assert human_msg.content[1]["type"] == "image_url"
    assert human_msg.content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert len(result.out_of_band_checklist) >= 2


def test_agent_failsafe_overrides_optimistic_vlm_on_math_or_nid_failure(db_session, fake_s3_storage):
    income_path = fake_s3_storage.save_bytes(
        "sample",
        "proof_of_income.png",
        _sample_doc("card_issuance/credit/proof_of_income.png").read_bytes(),
        "image/png",
    )
    req, income_doc = _seed_credit_request(db_session, income_path)

    tool_turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "run_image_forensics", "args": {}, "id": "c1"},
            {
                "name": "verify_dates_and_freshness",
                "args": {"document_subtype": "hr_salary_letter", "issue_date": "2026-12-01"},
                "id": "c2",
            },
            {
                "name": "verify_math_and_policy",
                "args": {
                    "document_subtype": "hr_salary_letter",
                    "basic_salary": 25000,
                    "allowances": 10000,
                    "gross_salary": 35000,
                    "deductions": 5600,
                    "net_salary": 55000,
                },
                "id": "c3",
            },
            {
                "name": "cross_check_customer_identity",
                "args": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29901010109999",
                    "document_subtype": "hr_salary_letter",
                },
                "id": "c4",
            },
        ],
    )
    optimistic_final = AIMessage(
        content=json.dumps(
            {
                "visual_assessment": {
                    "is_expected_document_type": True,
                    "detected_subtype": "hr_salary_letter",
                    "has_letterhead": True,
                    "has_official_stamp": True,
                    "has_signature": True,
                    "is_legible": True,
                    "is_complete_frame": True,
                    "tampering_suspected": False,
                },
                "extracted_fields": {"holder_name": "محمد محمد أحمد حسنين", "net_salary": 55000},
                "verdict": "accepted",
                "summary_ar": "المستند مقبول ظاهرياً.",
            },
            ensure_ascii=False,
        )
    )

    result = run_document_verification_agent(
        db=db_session,
        request=req,
        document=income_doc,
        llm=ScriptedFakeVLM([tool_turn, optimistic_final]),
        today=date(2026, 12, 15),
    )

    assert result.verdict == "rejected"
    assert "تم رفض" in result.summary_ar
    assert "مقبول" not in result.summary_ar


def test_agent_guardrail_executes_skipped_tools_and_catches_photoshop_exif(db_session, fake_s3_storage):
    ps_buf = io.BytesIO()
    img = Image.new("RGB", (500, 500), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    for x in range(20, 480, 40):
        draw.rectangle([x, 40, x + 20, 460], fill=(20, 40, 80))
    exif = img.getexif()
    exif[305] = "Adobe Photoshop CC"
    img.save(ps_buf, format="JPEG", exif=exif)
    ps_key = fake_s3_storage.save_bytes("agent-test", "forged_income.jpg", ps_buf.getvalue(), "image/jpeg")

    req, income_doc = _seed_credit_request(db_session, ps_key)

    # VLM tries to skip ALL tools and directly return accepted!
    skipped_final = AIMessage(
        content=json.dumps(
            {
                "visual_assessment": {
                    "is_expected_document_type": True,
                    "detected_subtype": "hr_salary_letter",
                    "has_letterhead": True,
                    "has_official_stamp": True,
                    "has_signature": True,
                    "is_legible": True,
                    "is_complete_frame": True,
                    "tampering_suspected": False,
                },
                "extracted_fields": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "issue_date": "2026-12-01",
                    "net_salary": 29400,
                },
                "verdict": "accepted",
                "summary_ar": "مستند سليم.",
            },
            ensure_ascii=False,
        )
    )

    result = run_document_verification_agent(
        db=db_session,
        request=req,
        document=income_doc,
        llm=ScriptedFakeVLM([skipped_final]),
        today=date(2026, 12, 15),
    )

    assert result.verdict == "rejected"
    assert set(result.tools_used) == {
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
    }
    assert any(c["name"] == "metadata_tampering" and c["status"] == "fail" for c in result.checks)
    assert "تم رفض" in result.summary_ar


def test_agent_handles_unparseable_output_and_kb_offline_fallback(db_session, fake_s3_storage):
    income_path = fake_s3_storage.save_bytes(
        "sample",
        "proof_of_income.png",
        _sample_doc("card_issuance/credit/proof_of_income.png").read_bytes(),
        "image/png",
    )
    req, income_doc = _seed_credit_request(db_session, income_path)

    kb_call = AIMessage(
        content="",
        tool_calls=[{"name": "search_bank_policy_kb", "args": {"query": "إثبات الدخل"}, "id": "kb1"}],
    )
    bad_text_1 = AIMessage(content="I could not format JSON.")
    bad_text_2 = AIMessage(content="Still not JSON.")

    with patch("app.services.verification.tools.retrieve_knowledge", side_effect=RuntimeError("no pgvector")):
        result = run_document_verification_agent(
            db=db_session,
            request=req,
            document=income_doc,
            llm=ScriptedFakeVLM([kb_call, bad_text_1, bad_text_2]),
            today=date(2026, 12, 15),
        )

    assert result.verdict == "rejected"
    assert "search_bank_policy_kb" in result.tools_used
    assert "تم رفض" in result.summary_ar
