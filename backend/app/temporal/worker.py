import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging

from temporalio.client import Client
from temporalio.worker import Worker

from app.config import settings
from app.temporal.activities import (
    extract_document_raw_text,
    fetch_pending_ocr_documents,
    finalize_ocr_request,
    parse_and_save_document,
    reset_ocr_request_status,
)
from app.temporal.client import connect_temporal_client
from app.temporal.workflows import OcrProcessingWorkflow

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _connect_with_retry() -> Client:
    attempt = 0
    while True:
        attempt += 1
        try:
            return await connect_temporal_client()
        except Exception as exc:
            delay = min(2 * attempt, 15)
            logger.warning(
                "Temporal server (%s) not ready (attempt %d): %s; retrying in %ds...",
                settings.TEMPORAL_ADDRESS,
                attempt,
                exc,
                delay,
            )
            await asyncio.sleep(delay)


async def run_worker() -> None:
    client = await _connect_with_retry()
    max_workers = max(1, settings.TEMPORAL_MAX_CONCURRENT_ACTIVITIES)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        worker = Worker(
            client,
            task_queue=settings.TEMPORAL_TASK_QUEUE,
            workflows=[OcrProcessingWorkflow],
            activities=[
                fetch_pending_ocr_documents,
                extract_document_raw_text,
                parse_and_save_document,
                finalize_ocr_request,
                reset_ocr_request_status,
            ],
            activity_executor=executor,
            max_concurrent_activities=max_workers,
        )
        logger.info(
            "NileOps Temporal OCR worker started (address=%s, namespace=%s, queue=%s, tls=%s, workers=%d)",
            settings.TEMPORAL_ADDRESS,
            settings.TEMPORAL_NAMESPACE,
            settings.TEMPORAL_TASK_QUEUE,
            bool(settings.TEMPORAL_TLS or (settings.TEMPORAL_API_KEY or "").strip()),
            max_workers,
        )
        await worker.run()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
