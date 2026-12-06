import json
import uuid

from app.api.deps import get_password_hash
from app.models.bank_account import BankAccount
from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.services.agent.tools import build_customer_tools


def _create_user(db_session, email: str, name: str = "عميل") -> User:
    user = User(
        name=name,
        email=email,
        password_hash=get_password_hash("Password123!"),
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def test_customer_tools_scope_and_isolation(db_session):
    alice = _create_user(db_session, "alice@nileops.test", "أليس")
    bob = _create_user(db_session, "bob@nileops.test", "بوب")

    alice_req = Request(
        customer_id=alice.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="individual",
        status=RequestStatus.REJECTED,
        rejection_reason="بطاقة الرقم القومي منتهية الصلاحية",
    )
    bob_req = Request(
        customer_id=bob.id,
        request_type=RequestType.CARD_ISSUANCE,
        sub_type="debit",
        status=RequestStatus.PENDING_UPLOAD,
    )
    db_session.add_all([alice_req, bob_req])
    db_session.flush()

    db_session.add(
        Document(
            request_id=alice_req.id,
            document_type=DocumentType.NATIONAL_ID_FRONT,
            file_path="uploads/alice_front.jpg",
            ocr_completed=True,
        )
    )
    db_session.add(
        ValidationResult(
            request_id=alice_req.id,
            rule_name="id_expiry",
            passed=False,
            details={"reason": "ID is expired"},
        )
    )
    db_session.add(
        BankAccount(
            user_id=alice.id,
            request_id=None,
            account_type="individual",
            holder_name="أليس",
            status="active",
        )
    )
    db_session.commit()

    tracker = {"tools_used": [], "sources": []}
    tools = {t.name: t for t in build_customer_tools(db_session, alice, tracker=tracker)}

    # 1. list_my_requests only returns Alice's requests
    listed = json.loads(tools["list_my_requests"].invoke({}))
    assert listed["count"] == 1
    assert listed["requests"][0]["id"] == str(alice_req.id)

    # 2. get_request_details returns missing docs & validation failure for Alice's request
    details = json.loads(tools["get_request_details"].invoke({"request_id": str(alice_req.id)}))
    assert details["rejection_reason"] == "بطاقة الرقم القومي منتهية الصلاحية"
    assert "national_id_back" in details["missing_documents"]
    assert details["validation_results"][0]["rule_name"] == "id_expiry"
    assert details["validation_results"][0]["passed"] is False

    # 3. Cross-customer access to Bob's request MUST be denied
    cross_access = json.loads(tools["get_request_details"].invoke({"request_id": str(bob_req.id)}))
    assert "error" in cross_access
    assert str(bob_req.id) not in json.dumps(cross_access)

    # 4. Invalid UUID handled gracefully
    bad_uuid = json.loads(tools["get_request_details"].invoke({"request_id": str(uuid.uuid4())[:-4] + "zzzz"}))
    assert "error" in bad_uuid

    # 5. get_my_bank_accounts returns Alice's active account
    accounts = json.loads(tools["get_my_bank_accounts"].invoke({}))
    assert accounts["count"] == 1
    assert accounts["accounts"][0]["account_number"].startswith("1001")
    assert set(tracker["tools_used"]) == {"list_my_requests", "get_request_details", "get_my_bank_accounts"}
