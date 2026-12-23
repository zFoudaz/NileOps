import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
import uuid

import httpx
import pytest
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.models.document import Document
from app.models.enums import DocumentType, RequestStatus, RequestType, UserRole
from app.models.request import Request
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.config import settings
from app.temporal.activities import (
    extract_document_raw_text,
    fetch_pending_ocr_documents,
    finalize_ocr_request,
    parse_and_save_document,
    reset_ocr_request_status,
)
from app.temporal import client as temporal_client
from app.temporal import worker as temporal_worker
from app.temporal.workflows import OcrProcessingWorkflow
from tests.conftest import TestingSessionLocal


def _seed_youth_request(db_session, tmp_path, status: RequestStatus = RequestStatus.PROCESSING):
    user = User(
        name="اختبار تيمبورال",
        email=f"temp_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="fakehash",
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    db_session.flush()

    req = Request(
        customer_id=user.id,
        request_type=RequestType.ACCOUNT_OPENING,
        sub_type="youth",
        status=status,
    )
    db_session.add(req)
    db_session.flush()

    front_img = tmp_path / "front.jpg"
    front_img.write_bytes(b"front-bytes")
    back_img = tmp_path / "back.jpg"
    back_img.write_bytes(b"back-bytes")

    doc_front = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_FRONT,
        file_path=str(front_img),
        ocr_required=True,
        ocr_completed=False,
    )
    doc_back = Document(
        request_id=req.id,
        document_type=DocumentType.NATIONAL_ID_BACK,
        file_path=str(back_img),
        ocr_required=True,
        ocr_completed=False,
    )
    db_session.add_all([doc_front, doc_back])
    db_session.commit()
    db_session.refresh(req)
    db_session.refresh(doc_front)
    db_session.refresh(doc_back)
    return req, doc_front, doc_back


# ---------------------------------------------------------------------------
# Activity Unit Tests
# ---------------------------------------------------------------------------

def test_fetch_pending_ocr_documents_filters_completed_and_non_ocr(db_session, tmp_path):
    req, doc_front, doc_back = _seed_youth_request(db_session, tmp_path)
    doc_front.ocr_completed = True

    doc_income = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path=str(tmp_path / "income.jpg"),
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add(doc_income)
    db_session.commit()

    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal):
        pending = fetch_pending_ocr_documents(str(req.id))

    assert len(pending) == 1
    assert pending[0]["document_id"] == str(doc_back.id)
    assert pending[0]["document_type"] == DocumentType.NATIONAL_ID_BACK.value


def test_extract_document_raw_text_missing_file_is_non_retryable():
    with pytest.raises(ApplicationError) as exc_info:
        extract_document_raw_text("non_existent_file_xyz.jpg", DocumentType.NATIONAL_ID_FRONT.value)
    assert exc_info.value.non_retryable is True


def test_parse_and_save_document_persists_data_and_touches_request(db_session, tmp_path):
    req, doc_front, _ = _seed_youth_request(db_session, tmp_path)
    old_ts = datetime.now(timezone.utc) - timedelta(minutes=10)
    req.updated_at = old_ts
    db_session.commit()

    expected = {"name": "أحمد محمد", "national_id": "30501011234567", "address": "القاهرة"}
    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.activities.parse_document_text", return_value=expected) as mock_parse:
        saved = parse_and_save_document(str(doc_front.id), "raw text", DocumentType.NATIONAL_ID_FRONT.value)

    assert saved is True
    mock_parse.assert_called_once_with("raw text", DocumentType.NATIONAL_ID_FRONT.value)

    db_session.expire_all()
    refreshed_doc = db_session.query(Document).filter(Document.id == doc_front.id).first()
    refreshed_req = db_session.query(Request).filter(Request.id == req.id).first()
    assert refreshed_doc.ocr_completed is True
    assert refreshed_doc.extracted_data == expected
    ref_updated = refreshed_req.updated_at
    if ref_updated.tzinfo is None:
        ref_updated = ref_updated.replace(tzinfo=timezone.utc)
    assert ref_updated > old_ts


def test_finalize_and_reset_activities(db_session, tmp_path):
    req, doc_front, doc_back = _seed_youth_request(db_session, tmp_path)
    doc_front.ocr_completed = True
    doc_front.extracted_data = {"name": "أحمد محمد", "national_id": "30801011234567"}
    doc_back.ocr_completed = True
    doc_back.extracted_data = {"expiry_date": "2032-01-01"}
    db_session.commit()

    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal):
        final_status = finalize_ocr_request(str(req.id))

    assert final_status == RequestStatus.PENDING_CORRECTION.value
    db_session.expire_all()
    refreshed_req = db_session.query(Request).filter(Request.id == req.id).first()
    assert refreshed_req.status == RequestStatus.PENDING_CORRECTION
    assert len(db_session.query(ValidationResult).filter(ValidationResult.request_id == req.id).all()) >= 1

    # Verify reset only resets PROCESSING requests
    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal):
        reset_ocr_request_status(str(req.id))
    db_session.expire_all()
    assert db_session.query(Request).filter(Request.id == req.id).first().status == RequestStatus.PENDING_CORRECTION

    refreshed_req.status = RequestStatus.PROCESSING
    db_session.commit()
    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal):
        reset_ocr_request_status(str(req.id))
    db_session.expire_all()
    assert db_session.query(Request).filter(Request.id == req.id).first().status == RequestStatus.PENDING_UPLOAD


# ---------------------------------------------------------------------------
# Temporal Workflow Integration Tests
# ---------------------------------------------------------------------------

def _all_activities():
    return [
        fetch_pending_ocr_documents,
        extract_document_raw_text,
        parse_and_save_document,
        finalize_ocr_request,
        reset_ocr_request_status,
    ]


def test_ocr_workflow_happy_path_processes_each_doc_once(db_session, tmp_path):
    req, doc_front, doc_back = _seed_youth_request(db_session, tmp_path)
    doc_income = Document(
        request_id=req.id,
        document_type=DocumentType.PROOF_OF_INCOME,
        file_path=str(tmp_path / "income.jpg"),
        ocr_required=False,
        ocr_completed=False,
    )
    db_session.add(doc_income)
    db_session.commit()

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(
                    env.client,
                    task_queue="test-ocr-queue",
                    workflows=[OcrProcessingWorkflow],
                    activities=_all_activities(),
                    activity_executor=executor,
                ):
                    handle = await env.client.start_workflow(
                        OcrProcessingWorkflow.run,
                        str(req.id),
                        id=f"test-ocr-{req.id}",
                        task_queue="test-ocr-queue",
                    )
                    result = await handle.result()
                    progress = await handle.query(OcrProcessingWorkflow.get_progress)
                    return result, progress

    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.activities.extract_raw_text", side_effect=["raw front", "raw back"]) as mock_raw, \
         patch(
             "app.temporal.activities.parse_document_text",
             side_effect=[
                 {"name": "أحمد", "national_id": "30801011234567"},
                 {"expiry_date": "2032-01-01"},
             ],
         ) as mock_parse:
        result, progress = asyncio.run(_run())

    assert mock_raw.call_count == 2
    assert mock_parse.call_count == 2
    assert result["status"] == RequestStatus.PENDING_CORRECTION.value
    assert result["processed_documents"] == 2
    assert progress["stage"] == "completed"

    db_session.expire_all()
    assert db_session.query(Request).filter(Request.id == req.id).first().status == RequestStatus.PENDING_CORRECTION
    assert db_session.query(Document).filter(Document.id == doc_front.id).first().ocr_completed is True
    assert db_session.query(Document).filter(Document.id == doc_back.id).first().ocr_completed is True
    assert db_session.query(Document).filter(Document.id == doc_income.id).first().ocr_completed is False


def test_ocr_workflow_stage2_retry_does_not_rerun_stage1(db_session, tmp_path):
    req, doc_front, doc_back = _seed_youth_request(db_session, tmp_path)
    # Mark doc_back already done so only doc_front runs
    doc_back.ocr_completed = True
    doc_back.extracted_data = {"expiry_date": "2032-01-01"}
    db_session.commit()

    parse_attempts = {"count": 0}

    def flaky_parser(raw_text: str, document_type: str):
        parse_attempts["count"] += 1
        if parse_attempts["count"] == 1:
            raise ConnectionError("Temporary parser failure")
        return {"name": "أحمد", "national_id": "30801011234567"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(
                    env.client,
                    task_queue="test-ocr-retry-queue",
                    workflows=[OcrProcessingWorkflow],
                    activities=_all_activities(),
                    activity_executor=executor,
                ):
                    return await env.client.execute_workflow(
                        OcrProcessingWorkflow.run,
                        str(req.id),
                        id=f"test-ocr-retry-{req.id}",
                        task_queue="test-ocr-retry-queue",
                    )

    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.activities.extract_raw_text", return_value="raw front text") as mock_raw, \
         patch("app.temporal.activities.parse_document_text", side_effect=flaky_parser):
        result = asyncio.run(_run())

    # Stage 1 executed once; Stage 2 retried once cleanly
    assert mock_raw.call_count == 1
    assert parse_attempts["count"] == 2
    assert result["processed_documents"] == 1


def test_ocr_workflow_resets_status_on_fatal_error(db_session, tmp_path):
    req, _, _ = _seed_youth_request(db_session, tmp_path)

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with ThreadPoolExecutor(max_workers=2) as executor:
                async with Worker(
                    env.client,
                    task_queue="test-ocr-fail-queue",
                    workflows=[OcrProcessingWorkflow],
                    activities=_all_activities(),
                    activity_executor=executor,
                ):
                    return await env.client.execute_workflow(
                        OcrProcessingWorkflow.run,
                        str(req.id),
                        id=f"test-ocr-fail-{req.id}",
                        task_queue="test-ocr-fail-queue",
                    )

    with patch("app.temporal.activities.SessionLocal", TestingSessionLocal), \
         patch("app.temporal.activities.extract_raw_text", return_value="raw"), \
         patch("app.temporal.activities.parse_document_text", return_value={"name": "أحمد"}), \
         patch(
             "app.temporal.activities.validate_request",
             side_effect=ApplicationError("Fatal validation DB error", non_retryable=True),
         ):
        with pytest.raises(WorkflowFailureError):
            asyncio.run(_run())

    db_session.expire_all()
    assert db_session.query(Request).filter(Request.id == req.id).first().status == RequestStatus.PENDING_UPLOAD


# ---------------------------------------------------------------------------
# Temporal Client / Worker Connection Tests
# ---------------------------------------------------------------------------

def test_connect_temporal_client_local_defaults(monkeypatch):
    monkeypatch.setattr(settings, "TEMPORAL_ADDRESS", "localhost:7233")
    monkeypatch.setattr(settings, "TEMPORAL_NAMESPACE", "default")
    monkeypatch.setattr(settings, "TEMPORAL_API_KEY", "")
    monkeypatch.setattr(settings, "TEMPORAL_TLS", False)

    mock_connect = AsyncMock(return_value=object())
    with patch("app.temporal.client.Client.connect", mock_connect):
        asyncio.run(temporal_client.connect_temporal_client())

    mock_connect.assert_awaited_once_with("localhost:7233", namespace="default")


def test_connect_temporal_client_with_api_key_enables_tls_and_metadata(monkeypatch):
    monkeypatch.setattr(settings, "TEMPORAL_ADDRESS", " cloud.temporal.io:7233 ")
    monkeypatch.setattr(settings, "TEMPORAL_NAMESPACE", " my-ns.abc12 ")
    monkeypatch.setattr(settings, "TEMPORAL_API_KEY", "  secret-key  ")
    monkeypatch.setattr(settings, "TEMPORAL_TLS", False)

    mock_connect = AsyncMock(return_value=object())
    with patch("app.temporal.client.Client.connect", mock_connect):
        asyncio.run(temporal_client.connect_temporal_client())

    mock_connect.assert_awaited_once_with(
        "cloud.temporal.io:7233",
        namespace="my-ns.abc12",
        api_key="secret-key",
        tls=True,
        rpc_metadata={"temporal-namespace": "my-ns.abc12"},
    )


def test_connect_temporal_client_tls_without_api_key(monkeypatch):
    monkeypatch.setattr(settings, "TEMPORAL_ADDRESS", "tls.temporal.local:7233")
    monkeypatch.setattr(settings, "TEMPORAL_NAMESPACE", "prod-ns")
    monkeypatch.setattr(settings, "TEMPORAL_API_KEY", "   ")
    monkeypatch.setattr(settings, "TEMPORAL_TLS", True)

    mock_connect = AsyncMock(return_value=object())
    with patch("app.temporal.client.Client.connect", mock_connect):
        asyncio.run(temporal_client.connect_temporal_client())

    mock_connect.assert_awaited_once_with(
        "tls.temporal.local:7233",
        namespace="prod-ns",
        tls=True,
    )


def test_connect_temporal_client_and_worker_use_cloud_kwargs(monkeypatch):
    monkeypatch.setattr(settings, "TEMPORAL_ADDRESS", " us-east-1.aws.api.temporal.io:7233 ")
    monkeypatch.setattr(settings, "TEMPORAL_NAMESPACE", "nileops.xyz99")
    monkeypatch.setattr(settings, "TEMPORAL_API_KEY", "cloud-api-key")
    monkeypatch.setattr(settings, "TEMPORAL_TLS", False)

    mock_client = object()
    mock_connect = AsyncMock(return_value=mock_client)

    with patch("app.temporal.client.Client.connect", mock_connect):
        connected = asyncio.run(temporal_client.connect_temporal_client())
        worker_connected = asyncio.run(temporal_worker._connect_with_retry())

    assert connected is mock_client
    assert worker_connected is mock_client
    assert mock_connect.await_count == 2
    expected_kwargs = {
        "namespace": "nileops.xyz99",
        "api_key": "cloud-api-key",
        "tls": True,
        "rpc_metadata": {"temporal-namespace": "nileops.xyz99"},
    }
    for call in mock_connect.await_args_list:
        assert call.args == ("us-east-1.aws.api.temporal.io:7233",)
        assert call.kwargs == expected_kwargs


def test_resolve_health_port_precedence(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_HEALTH_PORT", "")
    monkeypatch.delenv("PORT", raising=False)
    assert temporal_worker._resolve_health_port() is None

    monkeypatch.setenv("PORT", "8080")
    assert temporal_worker._resolve_health_port() == 8080

    monkeypatch.setattr(settings, "WORKER_HEALTH_PORT", "9090")
    assert temporal_worker._resolve_health_port() == 9090

    monkeypatch.setattr(settings, "WORKER_HEALTH_PORT", "0")
    assert temporal_worker._resolve_health_port() is None


def test_worker_health_server_responses():
    async def _run():
        health_state = {"ready": False}
        server = await temporal_worker.start_health_server(0, health_state, host="127.0.0.1")
        try:
            port = server.sockets[0].getsockname()[1]
            base_url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
                starting = await client.get("/health")
                assert starting.status_code == 503
                assert starting.json() == {"status": "starting"}

                health_state["ready"] = True
                ok = await client.get("/health")
                assert ok.status_code == 200
                assert ok.json() == {"status": "ok"}

                head_ok = await client.head("/health")
                assert head_ok.status_code == 200
                assert head_ok.content == b""

                missing = await client.get("/other")
                assert missing.status_code == 404
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_run())
