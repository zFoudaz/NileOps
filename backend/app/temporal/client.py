import asyncio
from datetime import timedelta
import logging
from typing import Any, Dict, Optional
from uuid import UUID

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from app.config import settings
from app.temporal.workflows import OcrProcessingWorkflow

logger = logging.getLogger(__name__)

_client: Optional[Client] = None
_loop: Optional[asyncio.AbstractEventLoop] = None
_connect_lock: Optional[asyncio.Lock] = None


def ocr_workflow_id(request_id: UUID | str) -> str:
    """Return deterministic Temporal workflow ID for a request's OCR run."""
    return f"ocr-process-{request_id}"


def build_temporal_connect_kwargs() -> Dict[str, Any]:
    """Build keyword arguments for Client.connect() from current settings."""
    api_key = (settings.TEMPORAL_API_KEY or "").strip()
    namespace = settings.TEMPORAL_NAMESPACE.strip()
    kwargs: Dict[str, Any] = {"namespace": namespace}

    if api_key:
        kwargs["api_key"] = api_key
        kwargs["tls"] = True
        kwargs["rpc_metadata"] = {"temporal-namespace": namespace}
    elif settings.TEMPORAL_TLS:
        kwargs["tls"] = True

    return kwargs


async def connect_temporal_client() -> Client:
    """Connect to the configured Temporal server or Temporal Cloud endpoint."""
    return await Client.connect(
        settings.TEMPORAL_ADDRESS.strip(),
        **build_temporal_connect_kwargs(),
    )


async def _connect_new_client() -> Client:
    return await connect_temporal_client()


async def _get_or_connect_client() -> Client:
    global _client, _loop, _connect_lock
    running_loop = asyncio.get_running_loop()

    # Only reuse cached client when invoked on the same active lifespan event loop.
    if _client is not None and _loop is running_loop:
        return _client

    if _loop is running_loop:
        if _connect_lock is None:
            _connect_lock = asyncio.Lock()
        async with _connect_lock:
            if _client is None:
                _client = await _connect_new_client()
            return _client

    return await _connect_new_client()


async def init_temporal_client() -> Optional[Client]:
    """Initialize and cache the Temporal client on FastAPI's lifespan event loop."""
    global _loop
    _loop = asyncio.get_running_loop()
    try:
        return await _get_or_connect_client()
    except Exception as exc:
        logger.warning("Skipped eager Temporal client connection at startup: %s", exc)
        return None


async def close_temporal_client() -> None:
    """Reset cached Temporal client state on FastAPI shutdown."""
    global _client, _loop, _connect_lock
    _client = None
    _loop = None
    _connect_lock = None


def _run_async(coro: Any, timeout: float = 10.0) -> Any:
    if _loop is not None and _loop.is_running():
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is _loop:
            raise RuntimeError("Synchronous Temporal helper cannot block the active event loop")
        return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout=timeout)
    return asyncio.run(coro)


async def _start_ocr_workflow_async(request_id: UUID, terminate_existing: bool = False) -> str:
    client = await _get_or_connect_client()
    workflow_id = ocr_workflow_id(request_id)
    conflict_policy = (
        WorkflowIDConflictPolicy.TERMINATE_EXISTING
        if terminate_existing
        else WorkflowIDConflictPolicy.FAIL
    )
    handle = await client.start_workflow(
        OcrProcessingWorkflow.run,
        str(request_id),
        id=workflow_id,
        task_queue=settings.TEMPORAL_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=conflict_policy,
    )
    return handle.id


def start_ocr_workflow(request_id: UUID, terminate_existing: bool = False) -> str:
    """Start the Temporal OCR workflow for a request (safe from sync FastAPI routes)."""
    return _run_async(_start_ocr_workflow_async(request_id, terminate_existing=terminate_existing))


async def _get_ocr_workflow_status_async(request_id: UUID) -> Optional[Dict[str, Any]]:
    workflow_id = ocr_workflow_id(request_id)
    try:
        client = await asyncio.wait_for(_get_or_connect_client(), timeout=3.0)
    except Exception as exc:
        logger.warning("Temporal client unavailable while inspecting %s: %s", workflow_id, exc)
        return {"workflow_id": workflow_id, "workflow_status": "unknown"}

    handle = client.get_workflow_handle(workflow_id)
    try:
        desc = await handle.describe(rpc_timeout=timedelta(seconds=2))
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        logger.warning("Temporal describe failed for %s: %s", workflow_id, exc)
        return {"workflow_id": workflow_id, "workflow_status": "unknown"}
    except Exception as exc:
        logger.warning("Unexpected error describing workflow %s: %s", workflow_id, exc)
        return {"workflow_id": workflow_id, "workflow_status": "unknown"}

    status_name = desc.status.name.lower() if desc.status is not None else "unknown"
    result: Dict[str, Any] = {
        "workflow_id": desc.id,
        "run_id": desc.run_id,
        "workflow_status": status_name,
        "started_at": desc.start_time,
        "closed_at": desc.close_time,
    }

    if desc.status in (
        WorkflowExecutionStatus.RUNNING,
        WorkflowExecutionStatus.COMPLETED,
        WorkflowExecutionStatus.FAILED,
    ):
        try:
            progress = await handle.query(
                OcrProcessingWorkflow.get_progress,
                rpc_timeout=timedelta(seconds=1.5),
            )
            if isinstance(progress, dict):
                result.update(progress)
        except Exception as exc:
            logger.debug("Skipping Temporal progress query for %s: %s", workflow_id, exc)

    return result


def get_ocr_workflow_status(request_id: UUID) -> Optional[Dict[str, Any]]:
    """Return live Temporal workflow description + progress query, or None if never started."""
    return _run_async(_get_ocr_workflow_status_async(request_id))
