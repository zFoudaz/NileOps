from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.api.deps import get_password_hash
from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.services.verification.agent import (
    NUDGE_MISSING_TOOLS_AR,
    VerificationAgentResult,
    build_verification_context,
    deserialize_messages,
    extract_json_dict,
    finalize_document_verification,
    run_document_verification_agent,
    run_verifier_llm_turn,
    serialize_ai_message,
)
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


def test_deserialize_messages_attaches_image_only_to_first_user_message():
    raw = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "first prompt"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "run_image_forensics", "args": {}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "run_image_forensics", "content": '{"passed": true}'},
        {"role": "user", "content": "nudge prompt"},
    ]
    lc = deserialize_messages(raw, "data:image/png;base64,AAA")
    assert isinstance(lc[0], SystemMessage)
    assert isinstance(lc[1], HumanMessage)
    assert lc[1].content == [
        {"type": "text", "text": "first prompt"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
    ]
    assert isinstance(lc[2], AIMessage)
    assert lc[2].tool_calls[0]["name"] == "run_image_forensics"
    assert isinstance(lc[3], ToolMessage)
    assert lc[3].tool_call_id == "c1"
    # Second user message (nudge) must remain text-only with NO duplicated base64 image
    assert isinstance(lc[4], HumanMessage)
    assert lc[4].content == "nudge prompt"


def test_run_verifier_llm_turn_returns_file_missing_without_invoking_llm():
    class FailLLM:
        def bind_tools(self, tools):
            raise AssertionError("LLM should not be called when file is missing")

    res = run_verifier_llm_turn("nonexistent/file.png", "image/png", [], llm=FailLLM())
    assert res == {"file_missing": True, "content": "", "tool_calls": []}


def test_run_verifier_llm_turn_binds_tools_optionally_and_encodes_image(fake_s3_storage):
    file_path = fake_s3_storage.save_bytes("step-test", "doc.png", b"\x89PNG\r\n\x1a\n", "image/png")

    class RecordingLLM:
        def __init__(self):
            self.bound = False
            self.last_messages = None

        def bind_tools(self, tools):
            self.bound = True
            self.tools = tools
            return self

        def invoke(self, messages):
            self.last_messages = messages
            return AIMessage(content='{"verdict": "accepted"}')

    raw_messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "inspect"},
        {"role": "user", "content": NUDGE_MISSING_TOOLS_AR},
    ]

    llm_bound = RecordingLLM()
    res_bound = run_verifier_llm_turn(file_path, "image/png", raw_messages, bind_tools=True, llm=llm_bound)
    assert llm_bound.bound is True
    assert len(llm_bound.tools) == 5
    assert res_bound == {"file_missing": False, "content": '{"verdict": "accepted"}', "tool_calls": []}
    assert llm_bound.last_messages[1].content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert llm_bound.last_messages[2].content == NUDGE_MISSING_TOOLS_AR

    llm_unbound = RecordingLLM()
    res_unbound = run_verifier_llm_turn(file_path, "image/png", raw_messages, bind_tools=False, llm=llm_unbound)
    assert llm_unbound.bound is False
    assert res_unbound["file_missing"] is False


def test_serialize_ai_message_normalizes_content_and_tool_calls():
    ai_msg = AIMessage(
        content=[{"type": "text", "text": "hi"}],
        tool_calls=[{"name": "run_image_forensics", "args": {}, "id": "call-1"}],
    )
    assert serialize_ai_message(ai_msg) == {
        "content": "hi",
        "tool_calls": [{"id": "call-1", "name": "run_image_forensics", "args": {}}],
    }

    ai_no_id = AIMessage(
        content="ok",
        tool_calls=[{"name": "verify_dates_and_freshness", "args": {"document_subtype": "payslip"}, "id": None}],
    )
    assert serialize_ai_message(ai_no_id) == {
        "content": "ok",
        "tool_calls": [{"id": "verify_dates_and_freshness", "name": "verify_dates_and_freshness", "args": {"document_subtype": "payslip"}}],
    }


def test_build_verification_context_is_json_serializable(db_session):
    import json

    user = User(
        name="سارة علي",
        email="ctx_test@example.com",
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

    ctx = build_verification_context(
        db=db_session,
        request=req,
        document=doc,
        income_extracted_fields={"employer_name": "شركة النيل"},
        today_iso="2026-12-15",
    )
    assert set(ctx.keys()) == {
        "request_id",
        "document_id",
        "document_type",
        "file_path",
        "mime_type",
        "request_type",
        "sub_type",
        "today_iso",
        "reference_identity",
        "income_employer_name",
        "model_name",
        "initial_messages",
    }
    assert ctx["today_iso"] == "2026-12-15"
    assert ctx["mime_type"] == "image/png"
    assert ctx["document_type"] == DocumentType.PROOF_OF_INCOME.value
    assert ctx["request_type"] == RequestType.CARD_ISSUANCE.value
    assert ctx["income_employer_name"] == "شركة النيل"
    assert [m["role"] for m in ctx["initial_messages"]] == ["system", "user"]
    # Must survive JSON round-trip with no base64 image
    assert json.loads(json.dumps(ctx)) == ctx


def test_finalize_document_verification_and_to_dict_and_extract_json():
    assert extract_json_dict('<think>x</think>```json\n{"verdict": "accepted"}\n```') == {"verdict": "accepted"}
    state = VerificationState(
        tools_used=["run_image_forensics"],
        forensics_checks=[{"layer": "forensics", "name": "metadata_tampering", "status": "fail", "reason": "Photoshop"}],
        tool_extracted_fields={"holder_name": "أحمد", "net_salary": 20000},
        detected_subtype="hr_salary_letter",
        forensics_ran=True,
    ).to_dict()
    result = finalize_document_verification(
        document_type=DocumentType.PROOF_OF_INCOME.value,
        state_dict=state,
        parsed_final={
            "visual_assessment": {"is_expected_document_type": True, "detected_subtype": "hr_salary_letter"},
            "extracted_fields": {"net_salary": 25000, "issue_date": "2026-12-01"},
            "verdict": "accepted",
            "summary_ar": "مقبول ظاهرياً",
        },
        model_name="test-model",
    )
    assert isinstance(result, VerificationAgentResult)
    assert result.verdict == "rejected"
    assert "تم رفض" in result.summary_ar
    assert result.extracted_fields["net_salary"] == 25000
    assert result.extracted_fields["holder_name"] == "أحمد"
    assert result.model_name == "test-model"
    assert result.to_dict()["verdict"] == "rejected"


def test_run_document_verification_agent_ignores_extra_and_internal_tool_args(
    db_session, fake_s3_storage
):
    from datetime import date
    import io
    import json
    from PIL import Image, ImageDraw

    buf = io.BytesIO()
    img = Image.new("RGB", (500, 500), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    for x in range(20, 480, 40):
        draw.rectangle([x, 40, x + 20, 460], fill=(20, 40, 80))
    img.save(buf, format="PNG")
    income_path = fake_s3_storage.save_bytes(
        "step-test", "clean_income.png", buf.getvalue(), "image/png"
    )

    user = User(
        name="محمد محمد أحمد حسنين",
        email="extra_args_test@example.com",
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
                    "national_id": "29810150101235",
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
    income_doc = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path=income_path,
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add(income_doc)
    db_session.commit()
    db_session.refresh(req)
    db_session.refresh(income_doc)

    tool_turn = AIMessage(
        content="",
        tool_calls=[
            {"id": "c1", "name": "run_image_forensics", "args": {"file_path": "evil.png"}},
            {
                "id": "c2",
                "name": "verify_dates_and_freshness",
                "args": {
                    "document_subtype": "hr_salary_letter",
                    "issue_date": "2026-12-01",
                    "today_iso": "1999-01-01",
                    "request_type": "other",
                },
            },
            {
                "id": "c3",
                "name": "verify_math_and_policy",
                "args": {
                    "document_subtype": "hr_salary_letter",
                    "basic_salary": 20000,
                    "allowances": 5000,
                    "gross_salary": 25000,
                    "deductions": 2000,
                    "net_salary": 23000,
                    "currency": "EGP",
                    "document_type": "guarantee_proof",
                },
            },
            {
                "id": "c4",
                "name": "cross_check_customer_identity",
                "args": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "document_subtype": "hr_salary_letter",
                    "reference_identity": {"ref_name": "attacker"},
                    "extra_flag": True,
                },
            },
            {
                "id": "c5",
                "name": "search_bank_policy_kb",
                "args": {"query": "credit", "db": "bad", "embeddings": "bad", "top_k": 5},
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
                },
                "extracted_fields": {
                    "holder_name": "محمد محمد أحمد حسنين",
                    "national_id": "29810150101235",
                    "issue_date": "2026-12-01",
                    "net_salary": 23000,
                },
                "verdict": "accepted",
                "summary_ar": "تم قبول المستند.",
            },
            ensure_ascii=False,
        )
    )

    class TwoTurnLLM:
        def __init__(self):
            self.responses = [tool_turn, final_turn]
            self.invocations = []

        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            self.invocations.append(messages)
            return self.responses.pop(0)

    llm = TwoTurnLLM()
    with patch("app.services.verification.tools.retrieve_knowledge", return_value=[]):
        result = run_document_verification_agent(
            db=db_session,
            request=req,
            document=income_doc,
            llm=llm,
            today=date(2026, 12, 15),
        )

    assert result.verdict == "accepted"
    assert set(result.tools_used) == {
        "run_image_forensics",
        "verify_dates_and_freshness",
        "verify_math_and_policy",
        "cross_check_customer_identity",
        "search_bank_policy_kb",
    }
    tool_msgs = [m for m in llm.invocations[1] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 5
    assert all("Tool execution error" not in m.content for m in tool_msgs)


def test_verification_package_has_zero_temporal_imports():
    verif_dir = Path(__file__).resolve().parent.parent / "app" / "services" / "verification"
    for py_file in verif_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "temporalio" not in text, f"Found temporalio import in {py_file.name}"
        assert "app.temporal" not in text, f"Found app.temporal import in {py_file.name}"


def test_verification_service_removed_obsolete_stale_helpers():
    import app.services.verification as verification_pkg
    from app.services.verification import service as verification_service

    removed_names = (
        "_ACTIVE_VERIFICATION_IDS",
        "STALE_VERIFICATION_MSG",
        "INTERRUPTED_VERIFICATION_MSG",
        "is_verification_stale",
        "recover_stuck_verifications",
        "mark_stale_verifications_failed",
    )
    for name in removed_names:
        assert not hasattr(verification_service, name), f"{name} should be removed from service.py"
        assert not hasattr(verification_pkg, name), f"{name} should be removed from verification/__init__.py"
