import json

from langchain_core.messages import AIMessage, AIMessageChunk

from app.api.deps import create_access_token, get_db, get_password_hash
from app.main import app as fastapi_app
from app.models.chat import ChatMessage, ChatSession
from app.models.enums import RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.services.agent.runner import _ThinkFilter
from tests.conftest import TestingSessionLocal


class FakeToolCallingLLM:
    """Minimal mock LLM implementing bind_tools() and invoke() for agent loop testing."""

    def __init__(self, tool_name: str, tool_args: dict, final_answer: str):
        self.tool_name = tool_name
        self.tool_args = tool_args
        self.final_answer = final_answer
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": self.tool_name,
                        "args": self.tool_args,
                        "id": "call_1",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content=self.final_answer)


class FakeStreamingToolCallingLLM:
    """Mock LLM implementing bind_tools() and stream() for SSE streaming tests."""

    def __init__(self, tool_name: str, tool_args: dict, chunks: list[str]):
        self.tool_name = tool_name
        self.tool_args = tool_args
        self.chunks = chunks
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def stream(self, messages):
        self.calls += 1
        if self.calls == 1:
            yield AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": self.tool_name,
                        "args": json.dumps(self.tool_args),
                        "id": "call_stream_1",
                        "index": 0,
                    }
                ],
            )
            return

        for part in self.chunks:
            yield AIMessageChunk(content=part)


def _register_and_token(client, db_session, email: str, role: UserRole = UserRole.CUSTOMER) -> tuple[User, str]:
    user = User(
        name="مستخدم اختبار",
        email=email,
        password_hash=get_password_hash("Pass1234!"),
        role=role,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    token = create_access_token(data={"sub": str(user.id), "role": role.value})
    return user, token


def test_chat_api_lifecycle_and_agent_turn(client, db_session, monkeypatch):
    customer, token = _register_and_token(client, db_session, "cust1@nileops.test", UserRole.CUSTOMER)
    other_customer, other_token = _register_and_token(client, db_session, "cust2@nileops.test", UserRole.CUSTOMER)
    _, emp_token = _register_and_token(client, db_session, "emp@nileops.test", UserRole.EMPLOYEE)

    req = Request(
        customer_id=customer.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="youth",
        status=RequestStatus.PENDING_REVIEW,
    )
    db_session.add(req)
    db_session.commit()

    fake_llm = FakeToolCallingLLM(
        tool_name="list_my_requests",
        tool_args={},
        final_answer="طلب فتح حساب الشباب الخاص بك حالته الحالية قيد المراجعة البنكية (pending_review).",
    )
    monkeypatch.setattr("app.services.agent.runner.get_chat_llm", lambda **kwargs: fake_llm)

    headers = {"Authorization": f"Bearer {token}"}

    # Employee is forbidden from customer chat endpoints
    emp_resp = client.post(
        "/api/chat/sessions",
        json={},
        headers={"Authorization": f"Bearer {emp_token}"},
    )
    assert emp_resp.status_code == 403

    # Create session (empty session should not appear in history list until a message is sent)
    create_resp = client.post("/api/chat/sessions", json={}, headers=headers)
    assert create_resp.status_code == 201
    session_id = create_resp.json()["id"]
    assert client.get("/api/chat/sessions", headers=headers).json() == []

    # Send message
    msg_resp = client.post(
        f"/api/chat/sessions/{session_id}/messages",
        json={"content": "إيه حالة طلبي الأخير؟"},
        headers=headers,
    )
    assert msg_resp.status_code == 200
    data = msg_resp.json()
    assert data["session"]["title"] == "إيه حالة طلبي الأخير؟"
    assert data["user_message"]["role"] == "user"
    assert data["assistant_message"]["role"] == "assistant"
    assert "pending_review" in data["assistant_message"]["content"]
    assert "list_my_requests" in data["assistant_message"]["tools_used"]
    assert "db:requests" in data["assistant_message"]["sources"]
    assert len(client.get("/api/chat/sessions", headers=headers).json()) == 1

    # List messages
    hist_resp = client.get(f"/api/chat/sessions/{session_id}/messages", headers=headers)
    assert hist_resp.status_code == 200
    assert len(hist_resp.json()) == 2

    # Other customer cannot read or delete this session
    other_headers = {"Authorization": f"Bearer {other_token}"}
    assert client.get(f"/api/chat/sessions/{session_id}/messages", headers=other_headers).status_code == 404
    assert client.delete(f"/api/chat/sessions/{session_id}", headers=other_headers).status_code == 404

    # Owner deletes session
    del_resp = client.delete(f"/api/chat/sessions/{session_id}", headers=headers)
    assert del_resp.status_code == 204
    assert client.get("/api/chat/sessions", headers=headers).json() == []


def test_think_filter_strips_split_tags():
    tf = _ThinkFilter()
    pieces = ["<thi", "nk>internal", " reasoning</thi", "nk>\nمرحباً", " بك في ", "بنك NileOps"]
    emitted = "".join(tf.feed(p) for p in pieces) + tf.flush()
    assert emitted.strip() == "مرحباً بك في بنك NileOps"


def test_chat_api_streaming_sse(client, db_session, monkeypatch):
    customer, token = _register_and_token(client, db_session, "stream_cust@nileops.test", UserRole.CUSTOMER)
    db_session.add(
        Request(
            customer_id=customer.id,
            request_type=RequestType.ACCOUNT_OPENING,
            sub_type="individual",
            status=RequestStatus.PENDING_REVIEW,
        )
    )
    db_session.commit()

    fake_stream_llm = FakeStreamingToolCallingLLM(
        tool_name="list_my_requests",
        tool_args={},
        chunks=["<th", "ink>checking</think>", "حالة ", "طلبك هي ", "pending_review."],
    )
    monkeypatch.setattr("app.services.agent.runner.get_chat_llm", lambda **kwargs: fake_stream_llm)

    headers = {"Authorization": f"Bearer {token}"}
    session_id = client.post("/api/chat/sessions", json={}, headers=headers).json()["id"]

    with client.stream(
        "POST",
        f"/api/chat/sessions/{session_id}/messages/stream",
        json={"content": "تابع طلبي"},
        headers=headers,
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        body = "".join(resp.iter_text())

    events = []
    for raw_frame in body.strip().split("\n\n"):
        lines = [ln[5:].strip() for ln in raw_frame.splitlines() if ln.startswith("data:")]
        if lines:
            events.append(json.loads("\n".join(lines)))

    event_types = [e["type"] for e in events]
    assert "status" in event_types
    assert "delta" in event_types
    assert event_types[-1] == "done"

    deltas = "".join(e["content"] for e in events if e["type"] == "delta")
    assert deltas == "حالة طلبك هي pending_review."
    assert "<think>" not in deltas

    done_event = events[-1]
    assert done_event["session"]["title"] == "تابع طلبي"
    assert done_event["assistant_message"]["content"] == "حالة طلبك هي pending_review."
    assert "list_my_requests" in done_event["assistant_message"]["tools_used"]
    assert "db:requests" in done_event["assistant_message"]["sources"]

    persisted = client.get(f"/api/chat/sessions/{session_id}/messages", headers=headers).json()
    assert len(persisted) == 2
    assert persisted[1]["content"] == "حالة طلبك هي pending_review."


def test_chat_api_streaming_persists_user_and_assistant_when_route_db_closes(client, db_session, monkeypatch):
    """Regression test: closing route DB (like production get_db) must not lose user_msg or emit error."""

    def closing_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    fastapi_app.dependency_overrides[get_db] = closing_get_db

    customer, token = _register_and_token(client, db_session, "followup@nileops.test", UserRole.CUSTOMER)
    existing_session = ChatSession(user_id=customer.id, title="محادثة قديمة")
    db_session.add(existing_session)
    db_session.flush()
    db_session.add_all(
        [
            ChatMessage(session_id=existing_session.id, role="user", content="مرحباً"),
            ChatMessage(session_id=existing_session.id, role="assistant", content="أهلاً بك في بنك NileOps!"),
        ]
    )
    db_session.commit()

    class DirectStreamLLM:
        def bind_tools(self, tools):
            return self

        def stream(self, messages):
            yield AIMessageChunk(content="أهلاً بك ")
            yield AIMessageChunk(content="مرة أخرى!")

    monkeypatch.setattr("app.services.agent.runner.get_chat_llm", lambda **kwargs: DirectStreamLLM())

    headers = {"Authorization": f"Bearer {token}"}
    with client.stream(
        "POST",
        f"/api/chat/sessions/{existing_session.id}/messages/stream",
        json={"content": "سؤال متابعة"},
        headers=headers,
    ) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())

    events = []
    for raw_frame in body.strip().split("\n\n"):
        lines = [ln[5:].strip() for ln in raw_frame.splitlines() if ln.startswith("data:")]
        if lines:
            events.append(json.loads("\n".join(lines)))

    assert all(e.get("type") != "error" for e in events), f"Unexpected error event: {events}"
    assert events[-1]["type"] == "done"

    persisted = client.get(f"/api/chat/sessions/{existing_session.id}/messages", headers=headers).json()
    assert [(m["role"], m["content"]) for m in persisted] == [
        ("user", "مرحباً"),
        ("assistant", "أهلاً بك في بنك NileOps!"),
        ("user", "سؤال متابعة"),
        ("assistant", "أهلاً بك مرة أخرى!"),
    ]
