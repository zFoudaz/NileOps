import json
import logging
import uuid
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_db, require_role
from app.models.chat import ChatMessage, ChatSession
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.chat import (
    ChatMessageCreate,
    ChatMessageResponse,
    ChatSessionCreate,
    ChatSessionResponse,
    ChatTurnResponse,
)
from app.services.agent.runner import AgentResponse, run_customer_agent, stream_customer_agent

router = APIRouter()
logger = logging.getLogger(__name__)

DEFAULT_SESSION_TITLE = "محادثة جديدة"


def _get_owned_session(db: Session, session_id: uuid.UUID, user_id: uuid.UUID) -> ChatSession:
    session = (
        db.query(ChatSession)
        .filter(ChatSession.id == session_id, ChatSession.user_id == user_id)
        .first()
    )
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chat session not found",
        )
    return session


@router.post(
    "/sessions",
    response_model=ChatSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new customer chat session",
)
@router.post(
    "/sessions/",
    response_model=ChatSessionResponse,
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
def create_chat_session(
    payload: ChatSessionCreate = ChatSessionCreate(),
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> ChatSession:
    title = (payload.title or "").strip() or DEFAULT_SESSION_TITLE
    session = ChatSession(user_id=current_user.id, title=title)
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


@router.get(
    "/sessions",
    response_model=List[ChatSessionResponse],
    summary="List chat sessions for the current customer",
)
@router.get(
    "/sessions/",
    response_model=List[ChatSessionResponse],
    include_in_schema=False,
)
def list_chat_sessions(
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> List[ChatSession]:
    return (
        db.query(ChatSession)
        .filter(
            ChatSession.user_id == current_user.id,
            ChatSession.messages.any(),
        )
        .order_by(ChatSession.updated_at.desc())
        .all()
    )


@router.get(
    "/sessions/{session_id}/messages",
    response_model=List[ChatMessageResponse],
    summary="List messages in a customer chat session",
)
def get_session_messages(
    session_id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> List[ChatMessage]:
    _get_owned_session(db, session_id, current_user.id)
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.asc())
        .all()
    )


def _prepare_user_turn(
    db: Session,
    session: ChatSession,
    raw_content: str,
) -> tuple[str, list[ChatMessage], ChatMessage]:
    user_text = raw_content.strip()
    if not user_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message content cannot be empty",
        )

    prior_messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session.id)
        .order_by(ChatMessage.created_at.asc())
        .all()
    )

    user_msg = ChatMessage(
        session_id=session.id,
        role="user",
        content=user_text,
    )
    db.add(user_msg)
    db.flush()

    if session.title == DEFAULT_SESSION_TITLE and not prior_messages:
        session.title = user_text[:60]

    return user_text, prior_messages, user_msg


def _finalize_assistant_turn(
    db: Session,
    session: ChatSession,
    user_msg: ChatMessage,
    agent_reply: AgentResponse,
) -> ChatTurnResponse:
    assistant_msg = ChatMessage(
        session_id=session.id,
        role="assistant",
        content=agent_reply.content,
        sources=agent_reply.sources,
        tools_used=agent_reply.tools_used,
    )
    db.add(assistant_msg)
    session.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(session)
    db.refresh(user_msg)
    db.refresh(assistant_msg)

    return ChatTurnResponse(
        session=ChatSessionResponse.model_validate(session),
        user_message=ChatMessageResponse.model_validate(user_msg),
        assistant_message=ChatMessageResponse.model_validate(assistant_msg),
    )


@router.post(
    "/sessions/{session_id}/messages",
    response_model=ChatTurnResponse,
    summary="Send a customer message and get an Agentic RAG response",
)
def send_chat_message(
    session_id: uuid.UUID,
    payload: ChatMessageCreate,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> ChatTurnResponse:
    session = _get_owned_session(db, session_id, current_user.id)
    user_text, prior_messages, user_msg = _prepare_user_turn(db, session, payload.content)

    try:
        agent_reply = run_customer_agent(
            db=db,
            current_user=current_user,
            user_message=user_text,
            history=prior_messages,
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Assistant service unavailable: {exc}",
        ) from exc

    return _finalize_assistant_turn(db, session, user_msg, agent_reply)


@router.post(
    "/sessions/{session_id}/messages/stream",
    summary="Stream an Agentic RAG response as Server-Sent Events (SSE)",
)
def stream_chat_message(
    session_id: uuid.UUID,
    payload: ChatMessageCreate,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    session = _get_owned_session(db, session_id, current_user.id)
    user_text = payload.content.strip()
    if not user_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message content cannot be empty",
        )

    session_uuid = session.id
    user_id = current_user.id
    bind = db.get_bind()
    stream_session_factory = sessionmaker(autocommit=False, autoflush=False, bind=bind)

    def event_generator():
        stream_db = stream_session_factory()
        try:
            stream_user = stream_db.query(User).filter(User.id == user_id).first()
            stream_session = (
                stream_db.query(ChatSession)
                .filter(ChatSession.id == session_uuid, ChatSession.user_id == user_id)
                .first()
            )
            if not stream_user or not stream_session:
                yield f"data: {json.dumps({'type': 'error', 'detail': 'Chat session not found'}, ensure_ascii=False)}\n\n"
                return

            _, prior_messages, user_msg = _prepare_user_turn(stream_db, stream_session, user_text)

            for event in stream_customer_agent(
                db=stream_db,
                current_user=stream_user,
                user_message=user_text,
                history=prior_messages,
            ):
                event_type = event.get("type")
                if event_type in ("status", "delta"):
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                elif event_type == "final":
                    turn = _finalize_assistant_turn(stream_db, stream_session, user_msg, event["response"])
                    done_payload = {"type": "done", **turn.model_dump(mode="json")}
                    yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.exception("Error while streaming chat response: %s", exc)
            stream_db.rollback()
            err_payload = {"type": "error", "detail": str(exc)}
            yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
        finally:
            stream_db.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a customer chat session",
)
def delete_chat_session(
    session_id: uuid.UUID,
    current_user: User = Depends(require_role(UserRole.CUSTOMER)),
    db: Session = Depends(get_db),
) -> Response:
    session = _get_owned_session(db, session_id, current_user.id)
    db.delete(session)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
