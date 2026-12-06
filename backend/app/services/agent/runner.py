import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from sqlalchemy.orm import Session

from app.config import settings
from app.models.chat import ChatMessage
from app.models.user import User
from app.services.agent.prompts import SYSTEM_PROMPT
from app.services.agent.tools import build_customer_tools
from app.services.llm.factory import get_chat_llm

logger = logging.getLogger(__name__)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
MAX_HISTORY_MESSAGES = 12
_OPEN_THINK = "<think>"
_CLOSE_THINK = "</think>"

TOOL_STATUS_MESSAGES: dict[str, str] = {
    "search_knowledge_base": "جاري البحث في سياسات ومعلومات البنك...",
    "list_my_requests": "جاري مراجعة طلباتك...",
    "get_request_details": "جاري فحص تفاصيل الطلب...",
    "get_my_bank_accounts": "جاري مراجعة حساباتك البنكية...",
}


@dataclass
class AgentResponse:
    """Result returned by a single customer agent turn."""

    content: str
    sources: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)


class _ThinkFilter:
    """Stateful stream filter that strips <think>...</think> blocks across chunk boundaries."""

    def __init__(self) -> None:
        self._buffer = ""
        self._in_think = False

    def feed(self, text: str) -> str:
        if not text:
            return ""
        self._buffer += text
        out: list[str] = []

        while self._buffer:
            lower = self._buffer.lower()
            if self._in_think:
                close_idx = lower.find(_CLOSE_THINK)
                if close_idx != -1:
                    self._buffer = self._buffer[close_idx + len(_CLOSE_THINK) :]
                    self._in_think = False
                    continue
                keep = len(_CLOSE_THINK) - 1
                if len(self._buffer) > keep:
                    self._buffer = self._buffer[-keep:]
                break

            open_idx = lower.find(_OPEN_THINK)
            if open_idx != -1:
                if open_idx > 0:
                    out.append(self._buffer[:open_idx])
                self._buffer = self._buffer[open_idx + len(_OPEN_THINK) :]
                self._in_think = True
                continue

            # Hold back any trailing prefix that could be the start of "<think>"
            hold = 0
            max_check = min(len(self._buffer), len(_OPEN_THINK) - 1)
            for size in range(max_check, 0, -1):
                if _OPEN_THINK.startswith(lower[-size:]):
                    hold = size
                    break
            if hold:
                emit = self._buffer[:-hold]
                self._buffer = self._buffer[-hold:]
            else:
                emit = self._buffer
                self._buffer = ""
            if emit:
                out.append(emit)
            break

        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._buffer = ""
            return ""
        rest = self._buffer
        self._buffer = ""
        return rest


def _raw_text(content: Any) -> str:
    """Extract raw text from string or structured content blocks without stripping tags."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return str(content)


def _extract_text(content: Any) -> str:
    """Extract clean text from string or structured message content blocks."""
    cleaned = _THINK_TAG_RE.sub("", _raw_text(content)).strip()
    return cleaned


def _build_message_history(history: Sequence[ChatMessage], user_message: str) -> list[BaseMessage]:
    messages: list[BaseMessage] = [SystemMessage(content=SYSTEM_PROMPT)]
    recent = list(history)[-MAX_HISTORY_MESSAGES:]
    for msg in recent:
        role = (msg.role or "").lower()
        if role == "user":
            messages.append(HumanMessage(content=msg.content))
        elif role == "assistant":
            messages.append(AIMessage(content=msg.content))
    messages.append(HumanMessage(content=user_message))
    return messages


def _execute_tool_call(tool_map: dict[str, Any], call: dict[str, Any]) -> ToolMessage:
    tool_name = call.get("name", "")
    tool_args = call.get("args") or {}
    tool_call_id = call.get("id") or tool_name

    selected_tool = tool_map.get(tool_name)
    if selected_tool is None:
        tool_output = json.dumps(
            {"error": f"Unknown tool: {tool_name}"},
            ensure_ascii=False,
        )
    else:
        try:
            tool_output = selected_tool.invoke(tool_args)
        except Exception as exc:
            logger.exception("Agent tool '%s' failed: %s", tool_name, exc)
            tool_output = json.dumps(
                {"error": f"Tool execution error: {exc}"},
                ensure_ascii=False,
            )

    return ToolMessage(
        content=str(tool_output),
        tool_call_id=str(tool_call_id),
    )


def run_customer_agent(
    db: Session,
    current_user: User,
    user_message: str,
    history: Sequence[ChatMessage] = (),
    llm: Optional[Any] = None,
    embeddings: Optional[Any] = None,
    max_iterations: Optional[int] = None,
) -> AgentResponse:
    """Execute the Agentic RAG tool-calling loop for an authenticated customer turn."""
    tracker: dict[str, list[str]] = {"tools_used": [], "sources": []}
    tools = build_customer_tools(
        db=db,
        current_user=current_user,
        embeddings=embeddings,
        tracker=tracker,
    )
    tool_map = {t.name: t for t in tools}

    active_llm = llm or get_chat_llm()
    llm_with_tools = active_llm.bind_tools(tools)
    messages = _build_message_history(history, user_message)
    iterations = max_iterations or settings.AGENT_MAX_ITERATIONS

    for _ in range(iterations):
        ai_msg = llm_with_tools.invoke(messages)
        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        if not tool_calls:
            final_text = _extract_text(getattr(ai_msg, "content", ""))
            return AgentResponse(
                content=final_text or "عذراً، لم أتمكن من صياغة إجابة مناسبة حالياً. يرجى المحاولة مرة أخرى.",
                sources=tracker["sources"],
                tools_used=tracker["tools_used"],
            )

        messages.append(ai_msg)
        for call in tool_calls:
            messages.append(_execute_tool_call(tool_map, call))

    final_msg = active_llm.invoke(messages)
    final_text = _extract_text(getattr(final_msg, "content", ""))
    return AgentResponse(
        content=final_text or "عذراً، استغرق الطلب خطوات أكثر من المعتاد. يرجى إعادة صياغة سؤالك.",
        sources=tracker["sources"],
        tools_used=tracker["tools_used"],
    )


def _stream_model_turn(
    model: Any,
    messages: list[BaseMessage],
) -> Iterator[tuple[str, Any]]:
    """Stream a single model turn, yielding ('delta', str) and finally ('message', accumulated)."""
    accumulated: Any = None
    think_filter = _ThinkFilter()
    has_emitted_visible = False

    for chunk in model.stream(messages):
        accumulated = chunk if accumulated is None else accumulated + chunk
        if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
            continue
        raw = _raw_text(getattr(chunk, "content", ""))
        if not raw:
            continue
        filtered = think_filter.feed(raw)
        if not has_emitted_visible:
            filtered = filtered.lstrip()
        if filtered:
            has_emitted_visible = True
            yield ("delta", filtered)

    tail = think_filter.flush()
    if not has_emitted_visible:
        tail = tail.lstrip()
    if tail:
        yield ("delta", tail)

    yield ("message", accumulated)


def stream_customer_agent(
    db: Session,
    current_user: User,
    user_message: str,
    history: Sequence[ChatMessage] = (),
    llm: Optional[Any] = None,
    embeddings: Optional[Any] = None,
    max_iterations: Optional[int] = None,
) -> Iterator[dict[str, Any]]:
    """Stream status updates, final answer deltas, and final AgentResponse for one customer turn."""
    tracker: dict[str, list[str]] = {"tools_used": [], "sources": []}
    tools = build_customer_tools(
        db=db,
        current_user=current_user,
        embeddings=embeddings,
        tracker=tracker,
    )
    tool_map = {t.name: t for t in tools}

    active_llm = llm or get_chat_llm()
    llm_with_tools = active_llm.bind_tools(tools)
    messages = _build_message_history(history, user_message)
    iterations = max_iterations or settings.AGENT_MAX_ITERATIONS

    for _ in range(iterations):
        accumulated = None
        streamed_parts: list[str] = []

        for kind, payload in _stream_model_turn(llm_with_tools, messages):
            if kind == "delta":
                streamed_parts.append(payload)
                yield {"type": "delta", "content": payload}
            else:
                accumulated = payload

        tool_calls = getattr(accumulated, "tool_calls", None) or []
        if not tool_calls:
            final_text = "".join(streamed_parts).strip()
            if not final_text and accumulated is not None:
                final_text = _extract_text(getattr(accumulated, "content", ""))
            yield {
                "type": "final",
                "response": AgentResponse(
                    content=final_text or "عذراً، لم أتمكن من صياغة إجابة مناسبة حالياً. يرجى المحاولة مرة أخرى.",
                    sources=tracker["sources"],
                    tools_used=tracker["tools_used"],
                ),
            }
            return

        messages.append(accumulated)
        for call in tool_calls:
            tool_name = call.get("name", "")
            status_msg = TOOL_STATUS_MESSAGES.get(tool_name, "جاري المعالجة...")
            yield {"type": "status", "message": status_msg}
            messages.append(_execute_tool_call(tool_map, call))

    # Fallback final answer without tools if max_iterations was reached
    accumulated = None
    streamed_parts = []
    for kind, payload in _stream_model_turn(active_llm, messages):
        if kind == "delta":
            streamed_parts.append(payload)
            yield {"type": "delta", "content": payload}
        else:
            accumulated = payload

    final_text = "".join(streamed_parts).strip()
    if not final_text and accumulated is not None:
        final_text = _extract_text(getattr(accumulated, "content", ""))
    yield {
        "type": "final",
        "response": AgentResponse(
            content=final_text or "عذراً، استغرق الطلب خطوات أكثر من المعتاد. يرجى إعادة صياغة سؤالك.",
            sources=tracker["sources"],
            tools_used=tracker["tools_used"],
        ),
    }
