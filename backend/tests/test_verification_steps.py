from unittest.mock import patch

from app.api.deps import get_password_hash
from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.services.verification.tools import (
    VerificationState,
    apply_tool_state_update,
    execute_dates_tool,
    execute_forensics_tool,
    execute_identity_tool,
    execute_kb_search_tool,
    execute_math_tool,
    get_reference_identity,
    get_verification_tool_definitions,
)


def test_verification_state_round_trip_dict():
    original = VerificationState(
        tools_used=["run_image_forensics", "verify_dates_and_freshness"],
        forensics_checks=[{"layer": "forensics", "name": "image_integrity", "status": "pass", "reason": "ok"}],
        dates_warnings=["soft warn"],
        tool_extracted_fields={"issue_date": "2026-12-01", "net_salary": 25000},
        detected_subtype="hr_salary_letter",
        forensics_ran=True,
        dates_ran=True,
        kb_sources=["kyc_policy.md"],
    )
    serialized = original.to_dict()
    restored = VerificationState.from_dict(serialized)
    assert restored.to_dict() == original.to_dict()

    # Mutating serialized dict must not affect original or restored state
    serialized["tools_used"].append("mutated")
    serialized["tool_extracted_fields"]["net_salary"] = 0
    assert original.tools_used == ["run_image_forensics", "verify_dates_and_freshness"]
    assert restored.tool_extracted_fields["net_salary"] == 25000


def test_tool_definitions_expose_all_five_tool_names():
    names = [t.name for t in get_verification_tool_definitions()]
    assert names == [
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
        "search_bank_policy_kb",
    ]


def test_get_reference_identity_returns_expected_keys(db_session):
    user = User(
        name="محمد محمد أحمد حسنين",
        email="ref_identity_test@example.com",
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

    db_session.add_all(
        [
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_FRONT,
                file_path="uploads/id_front.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={
                    "name": "محمد محمد أحمد حسنين",
                    "national_id": "٢٩٨١٠١٥٠١٠١٢٣٥",
                },
            ),
            Document(
                request_id=req.id,
                document_type=DocumentType.NATIONAL_ID_BACK,
                file_path="uploads/id_back.png",
                ocr_required=True,
                ocr_completed=True,
                extracted_data={"job": "مهندس برمجيات"},
            ),
        ]
    )
    db_session.commit()
    db_session.refresh(req)

    ref = get_reference_identity(db_session, req)
    assert ref == {
        "ref_name": "محمد محمد أحمد حسنين",
        "ref_nid": "29810150101235",
        "ref_job": "مهندس برمجيات",
        "account_nid": None,
    }


def test_stateless_tools_and_apply_state_update(db_session):
    state = VerificationState().to_dict()

    f_res = execute_forensics_tool("missing_file_xyz.png")
    state_after_f = apply_tool_state_update(state, "run_image_forensics", f_res["state_update"])
    assert state["forensics_ran"] is False
    assert state_after_f["forensics_ran"] is True
    assert state_after_f["forensics_checks"][0]["status"] == "fail"
    state = state_after_f

    d_res = execute_dates_tool(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        request_type="card_issuance",
        sub_type="credit",
        today_iso="2026-12-15",
        document_subtype="hr_salary_letter",
        issue_date="2026-12-01",
    )
    state = apply_tool_state_update(state, "verify_dates_and_freshness", d_res["state_update"])
    assert state["dates_ran"] is True
    assert state["detected_subtype"] == "hr_salary_letter"
    assert state["tool_extracted_fields"]["issue_date"] == "2026-12-01"

    m_res = execute_math_tool(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        document_subtype="hr_salary_letter",
        basic_salary=20000,
        allowances=5000,
        gross_salary=25000,
        deductions=2000,
        net_salary=23000,
    )
    state = apply_tool_state_update(state, "verify_math_and_policy", m_res["state_update"])
    assert state["math_ran"] is True
    assert state["tool_extracted_fields"]["net_salary"] == 23000

    i_res = execute_identity_tool(
        reference_identity={
            "ref_name": "محمد محمد أحمد حسنين",
            "ref_nid": "29810150101235",
            "ref_job": "مهندس برمجيات",
            "account_nid": None,
        },
        holder_name="محمد محمد أحمد حسنين",
        national_id="29810150101235",
        document_subtype="hr_salary_letter",
    )
    state = apply_tool_state_update(state, "cross_check_customer_identity", i_res["state_update"])
    assert state["identity_ran"] is True

    with patch("app.services.verification.tools.retrieve_knowledge", side_effect=RuntimeError("offline")):
        kb_res = execute_kb_search_tool(db_session, "إثبات الدخل")
    state = apply_tool_state_update(state, "search_bank_policy_kb", kb_res["state_update"])
    assert kb_res["output"] == {"results": []}
    assert state["tools_used"] == [
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
        "search_bank_policy_kb",
    ]


def test_kb_search_deduplicates_sources_and_preserves_order(db_session):
    fake_results = [
        {"content": "a", "source_file": "kyc.md"},
        {"content": "b", "source_file": "kyc.md"},
        {"content": "c", "source_file": "cards.md"},
        {"content": "d", "source_file": None},
    ]
    state = VerificationState(kb_sources=["kyc.md"]).to_dict()
    with patch("app.services.verification.tools.retrieve_knowledge", return_value=fake_results):
        kb_res = execute_kb_search_tool(db_session, "credit card")
    assert kb_res["output"] == {"results": fake_results}
    updated = apply_tool_state_update(state, "search_bank_policy_kb", kb_res["state_update"])
    assert updated["kb_sources"] == ["kyc.md", "cards.md"]
