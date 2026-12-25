import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from typing import Dict, Optional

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
from app.temporal.verification_activities import ALL_VERIFICATION_ACTIVITIES
from app.temporal.verification_workflows import DocumentVerificationWorkflow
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


def _resolve_health_port() -> Optional[int]:
    """Return the TCP port for the worker health check server, or None if disabled."""
    raw = (settings.WORKER_HEALTH_PORT or "").strip()
    if not raw:
        raw = (os.environ.get("PORT") or "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        logger.warning("Invalid health check port value %r; disabling health server", raw)
        return None
    if port <= 0:
        return None
    return port


async def start_health_server(
    port: int,
    health_state: Dict[str, bool],
    host: str = "0.0.0.0",
) -> asyncio.AbstractServer:
    """Start a minimal HTTP/1.1 health check server exposing GET/HEAD /health."""

    async def _handle_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            except asyncio.TimeoutError:
                return
            if not request_line:
                return

            parts = request_line.decode("latin-1").strip().split()
            method = parts[0].upper() if len(parts) >= 1 else ""
            target = parts[1] if len(parts) >= 2 else ""

            for _ in range(64):
                try:
                    header_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                except asyncio.TimeoutError:
                    break
                if not header_line or header_line in (b"\r\n", b"\n"):
                    break

            path = target.split("?", 1)[0]
            if method not in ("GET", "HEAD"):
                status_line = "405 Method Not Allowed"
                body = b'{"status":"method_not_allowed"}'
            elif path in ("/health", "/healthz"):
                if health_state.get("ready"):
                    status_line = "200 OK"
                    body = b'{"status":"ok"}'
                else:
                    status_line = "503 Service Unavailable"
                    body = b'{"status":"starting"}'
            else:
                status_line = "404 Not Found"
                body = b'{"status":"not_found"}'

            response = (
                f"HTTP/1.1 {status_line}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n"
                f"\r\n"
            ).encode("latin-1")
            if method != "HEAD":
                response += body

            writer.write(response)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass

    return await asyncio.start_server(_handle_client, host=host, port=port)


async def run_worker() -> None:
    health_state: Dict[str, bool] = {"ready": False}
    health_server: Optional[asyncio.AbstractServer] = None
    health_port = _resolve_health_port()

    if health_port is not None:
        health_server = await start_health_server(health_port, health_state)
        logger.info("Temporal worker health server listening on http://0.0.0.0:%d/health", health_port)

    try:
        client = await _connect_with_retry()
        ocr_max_workers = max(1, settings.TEMPORAL_MAX_CONCURRENT_ACTIVITIES)
        verification_max_workers = max(
            1, settings.TEMPORAL_VERIFICATION_MAX_CONCURRENT_ACTIVITIES
        )

        with (
            ThreadPoolExecutor(max_workers=ocr_max_workers) as ocr_executor,
            ThreadPoolExecutor(
                max_workers=verification_max_workers
            ) as verification_executor,
        ):
            ocr_worker = Worker(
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
                activity_executor=ocr_executor,
                max_concurrent_activities=ocr_max_workers,
            )
            verification_worker = Worker(
                client,
                task_queue=settings.TEMPORAL_VERIFICATION_TASK_QUEUE,
                workflows=[DocumentVerificationWorkflow],
                activities=list(ALL_VERIFICATION_ACTIVITIES),
                activity_executor=verification_executor,
                max_concurrent_activities=verification_max_workers,
            )
            health_state["ready"] = True
            logger.info(
                "NileOps Temporal workers started (address=%s, namespace=%s, ocr_queue=%s, ocr_workers=%d, verification_queue=%s, verification_workers=%d, tls=%s)",
                settings.TEMPORAL_ADDRESS,
                settings.TEMPORAL_NAMESPACE,
                settings.TEMPORAL_TASK_QUEUE,
                ocr_max_workers,
                settings.TEMPORAL_VERIFICATION_TASK_QUEUE,
                verification_max_workers,
                bool(settings.TEMPORAL_TLS or (settings.TEMPORAL_API_KEY or "").strip()),
            )
            await asyncio.gather(ocr_worker.run(), verification_worker.run())
    finally:
        health_state["ready"] = False
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
