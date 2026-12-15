import json
import uuid

import pytest
import redis

from app.main import app as fastapi_app
from app.models.enums import RequestStatus
from app.models.request import Request
from app.services.locks import REVIEW_LOCK_PREFIX, VERIFY_LOCK_PREFIX
from app.services.redis_client import get_redis_client
from seed_employee import seed_employee


def _create_employee_token(client, db_session, name: str, email: str) -> str:
    seed_employee(
        name=name,
        email=email,
        password="emppassword123",
        db=db_session,
    )
    resp = client.post(
        "/api/auth/login",
        json={"email": email, "password": "emppassword123"},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


def _create_pending_review_request(client, db_session, customer_email: str) -> uuid.UUID:
    reg = client.post(
        "/api/auth/register",
        json={
            "name": "Customer Lock Test",
            "email": customer_email,
            "password": "password123",
        },
    )
    assert reg.status_code == 201
    cust_token = reg.json()["access_token"]

    req_resp = client.post(
        "/api/requests/",
        json={"request_type": "account_opening", "sub_type": "individual"},
        headers={"Authorization": f"Bearer {cust_token}"},
    )
    assert req_resp.status_code == 201
    req_id = uuid.UUID(req_resp.json()["id"])

    req = db_session.query(Request).filter(Request.id == req_id).first()
    req.status = RequestStatus.PENDING_REVIEW
    db_session.commit()
    return req_id


def test_review_lock_acquire_refresh_and_visibility(client, db_session, fake_redis):
    emp_a_token = _create_employee_token(client, db_session, "Emp Alpha", "alpha1@bank.com")
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", "beta1@bank.com")
    req_id = _create_pending_review_request(client, db_session, "cust_lock1@example.com")

    headers_a = {"Authorization": f"Bearer {emp_a_token}"}
    headers_b = {"Authorization": f"Bearer {emp_b_token}"}

    # Employee A acquires lock
    lock_resp = client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a)
    assert lock_resp.status_code == 200
    lock_data = lock_resp.json()
    assert lock_data["employee_name"] == "Emp Alpha"
    assert lock_data["is_mine"] is True
    assert lock_data["expires_in_seconds"] > 0

    # Same employee refreshing heartbeat succeeds
    refresh_resp = client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a)
    assert refresh_resp.status_code == 200
    assert refresh_resp.json()["is_mine"] is True

    # Visible on list and detail for both A (is_mine=True) and B (is_mine=False)
    list_a = client.get("/api/employee/requests", headers=headers_a)
    assert list_a.status_code == 200
    assert list_a.json()[0]["review_lock"]["is_mine"] is True

    list_b = client.get("/api/employee/requests", headers=headers_b)
    assert list_b.status_code == 200
    assert list_b.json()[0]["review_lock"]["is_mine"] is False
    assert list_b.json()[0]["review_lock"]["employee_name"] == "Emp Alpha"

    detail_b = client.get(f"/api/employee/requests/{req_id}", headers=headers_b)
    assert detail_b.status_code == 200
    assert detail_b.json()["review_lock"]["is_mine"] is False
    assert detail_b.json()["review_lock"]["employee_name"] == "Emp Alpha"


def test_second_employee_blocked_by_review_lock(client, db_session):
    emp_a_token = _create_employee_token(client, db_session, "Emp Alpha", "alpha2@bank.com")
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", "beta2@bank.com")
    req_id = _create_pending_review_request(client, db_session, "cust_lock2@example.com")

    headers_a = {"Authorization": f"Bearer {emp_a_token}"}
    headers_b = {"Authorization": f"Bearer {emp_b_token}"}

    assert client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a).status_code == 200

    # Employee B cannot acquire lock
    lock_b = client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_b)
    assert lock_b.status_code == 409
    assert "Emp Alpha" in lock_b.json()["detail"]

    # Employee B cannot verify while Employee A holds the review lock
    verify_b = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "approved"},
        headers=headers_b,
    )
    assert verify_b.status_code == 409
    assert "Emp Alpha" in verify_b.json()["detail"]

    # Employee B cannot release Employee A's lock
    unlock_b = client.delete(f"/api/employee/requests/{req_id}/lock", headers=headers_b)
    assert unlock_b.status_code == 204
    detail_b = client.get(f"/api/employee/requests/{req_id}", headers=headers_b)
    assert detail_b.json()["review_lock"]["employee_name"] == "Emp Alpha"


def test_release_and_ttl_expiry_allow_second_employee(client, db_session, fake_redis):
    emp_a_token = _create_employee_token(client, db_session, "Emp Alpha", "alpha3@bank.com")
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", "beta3@bank.com")
    req_id = _create_pending_review_request(client, db_session, "cust_lock3@example.com")

    headers_a = {"Authorization": f"Bearer {emp_a_token}"}
    headers_b = {"Authorization": f"Bearer {emp_b_token}"}

    assert client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a).status_code == 200
    assert client.delete(f"/api/employee/requests/{req_id}/lock", headers=headers_a).status_code == 204

    # Now Employee B can lock, simulate TTL expiry, and re-acquire & approve
    assert client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_b).status_code == 200
    fake_redis.delete(f"{REVIEW_LOCK_PREFIX}{req_id}")

    lock_a_again = client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a)
    assert lock_a_again.status_code == 200

    approve_a = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "approved"},
        headers=headers_a,
    )
    assert approve_a.status_code == 200
    assert approve_a.json()["review_lock"] is None
    assert fake_redis.get(f"{REVIEW_LOCK_PREFIX}{req_id}") is None


@pytest.mark.parametrize(
    ("decision_payload", "expected_phrase"),
    [
        ({"decision": "approved"}, "approved by Emp Alpha"),
        ({"decision": "rejected", "reason": "Blurry document"}, "rejected by Emp Alpha"),
    ],
)
def test_after_decision_other_employee_gets_named_conflict(
    client, db_session, decision_payload, expected_phrase
):
    emp_a_token = _create_employee_token(client, db_session, "Emp Alpha", f"alpha_{decision_payload['decision']}@bank.com")
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", f"beta_{decision_payload['decision']}@bank.com")
    req_id = _create_pending_review_request(
        client, db_session, f"cust_{decision_payload['decision']}@example.com"
    )

    headers_a = {"Authorization": f"Bearer {emp_a_token}"}
    headers_b = {"Authorization": f"Bearer {emp_b_token}"}

    assert client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_a).status_code == 200
    assert (
        client.post(
            f"/api/employee/requests/{req_id}/verify",
            json=decision_payload,
            headers=headers_a,
        ).status_code
        == 200
    )

    # Employee B trying to lock or verify gets 409 naming Emp Alpha & decision
    lock_b = client.post(f"/api/employee/requests/{req_id}/lock", headers=headers_b)
    assert lock_b.status_code == 409
    assert expected_phrase in lock_b.json()["detail"]

    verify_b = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "approved"},
        headers=headers_b,
    )
    assert verify_b.status_code == 409
    assert expected_phrase in verify_b.json()["detail"]


def test_active_verify_mutex_returns_409(client, db_session, fake_redis):
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", "beta_mutex@bank.com")
    req_id = _create_pending_review_request(client, db_session, "cust_mutex@example.com")

    fake_redis.set(
        f"{VERIFY_LOCK_PREFIX}{req_id}",
        json.dumps({"token": "in-flight", "employee_id": str(uuid.uuid4()), "employee_name": "Emp Alpha"}),
        ex=15,
    )

    verify_b = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "approved"},
        headers={"Authorization": f"Bearer {emp_b_token}"},
    )
    assert verify_b.status_code == 409
    assert "Emp Alpha" in verify_b.json()["detail"]


def test_graceful_fallback_when_redis_unavailable(client, db_session):
    class BrokenRedis:
        def set(self, *args, **kwargs):
            raise redis.ConnectionError("Redis down")

        def get(self, *args, **kwargs):
            raise redis.ConnectionError("Redis down")

        def mget(self, *args, **kwargs):
            raise redis.ConnectionError("Redis down")

        def delete(self, *args, **kwargs):
            raise redis.ConnectionError("Redis down")

        def pipeline(self, *args, **kwargs):
            raise redis.ConnectionError("Redis down")

    emp_a_token = _create_employee_token(client, db_session, "Emp Alpha", "alpha_broken@bank.com")
    emp_b_token = _create_employee_token(client, db_session, "Emp Beta", "beta_broken@bank.com")
    req_id = _create_pending_review_request(client, db_session, "cust_broken@example.com")

    fastapi_app.dependency_overrides[get_redis_client] = lambda: BrokenRedis()

    list_resp = client.get(
        "/api/employee/requests",
        headers={"Authorization": f"Bearer {emp_a_token}"},
    )
    assert list_resp.status_code == 200
    assert list_resp.json()[0]["review_lock"] is None

    verify_a = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "approved"},
        headers={"Authorization": f"Bearer {emp_a_token}"},
    )
    assert verify_a.status_code == 200

    verify_b = client.post(
        f"/api/employee/requests/{req_id}/verify",
        json={"decision": "rejected", "reason": "Too late"},
        headers={"Authorization": f"Bearer {emp_b_token}"},
    )
    assert verify_b.status_code == 409
    assert "approved by Emp Alpha" in verify_b.json()["detail"]
