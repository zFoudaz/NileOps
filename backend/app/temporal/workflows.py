from datetime import timedelta
from typing import Any, Dict, Optional

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.config import settings
    from app.temporal.activities import (
        extract_document_raw_text,
        fetch_pending_ocr_documents,
        finalize_ocr_request,
        parse_and_save_document,
        reset_ocr_request_status,
    )

_LLM_TIMEOUT_SECONDS = max(getattr(settings, "LLM_TIMEOUT_SECONDS", 120) + 30, 150)

DB_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    maximum_attempts=3,
)

LLM_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
)


@workflow.defn
class OcrProcessingWorkflow:
    """Durable workflow orchestrating two-stage OCR and cross-validation for a request."""

    def __init__(self) -> None:
        self._stage: str = "initializing"
        self._total_documents: int = 0
        self._completed_documents: int = 0
        self._current_document_id: Optional[str] = None
        self._current_document_type: Optional[str] = None
        self._current_step: Optional[str] = None
        self._failed_documents: Dict[str, str] = {}

    @workflow.query
    def get_progress(self) -> Dict[str, Any]:
        """Expose live OCR progress for status polling endpoints."""
        return {
            "stage": self._stage,
            "total_documents": self._total_documents,
            "completed_documents": self._completed_documents,
            "current_document_id": self._current_document_id,
            "current_document_type": self._current_document_type,
            "current_step": self._current_step,
            "failed_documents": dict(self._failed_documents),
        }

    @workflow.run
    async def run(self, request_id: str) -> Dict[str, Any]:
        try:
            pending_docs = await workflow.execute_activity(
                fetch_pending_ocr_documents,
                args=[request_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )
            self._total_documents = len(pending_docs)
            self._stage = "processing_documents"

            for doc in pending_docs:
                doc_id = doc["document_id"]
                doc_type = doc["document_type"]
                file_path = doc["file_path"]
                self._current_document_id = doc_id
                self._current_document_type = doc_type

                try:
                    self._current_step = "extracting_raw_text"
                    raw_text = await workflow.execute_activity(
                        extract_document_raw_text,
                        args=[file_path, doc_type],
                        start_to_close_timeout=timedelta(seconds=_LLM_TIMEOUT_SECONDS),
                        retry_policy=LLM_RETRY_POLICY,
                    )

                    self._current_step = "parsing_fields"
                    await workflow.execute_activity(
                        parse_and_save_document,
                        args=[doc_id, raw_text, doc_type],
                        start_to_close_timeout=timedelta(seconds=_LLM_TIMEOUT_SECONDS),
                        retry_policy=LLM_RETRY_POLICY,
                    )
                    self._completed_documents += 1
                except ActivityError as exc:
                    err_cause = str(exc.cause) if exc.cause else str(exc)
                    self._failed_documents[doc_id] = err_cause
                    workflow.logger.error(
                        "OCR activity failed permanently for document %s (request %s): %s",
                        doc_id,
                        request_id,
                        err_cause,
                    )

            self._current_document_id = None
            self._current_document_type = None
            self._stage = "finalizing"
            self._current_step = "validating"

            final_status = await workflow.execute_activity(
                finalize_ocr_request,
                args=[request_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )

            self._stage = "completed"
            self._current_step = None
            return {
                "request_id": request_id,
                "status": final_status,
                "processed_documents": self._completed_documents,
                "failed_documents": dict(self._failed_documents),
            }
        except Exception:
            self._stage = "failed"
            self._current_document_id = None
            self._current_document_type = None
            self._current_step = None
            await workflow.execute_activity(
                reset_ocr_request_status,
                args=[request_id],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=DB_RETRY_POLICY,
            )
            raise
