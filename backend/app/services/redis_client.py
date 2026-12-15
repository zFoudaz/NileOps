import logging
from typing import Optional

import redis

from app.config import settings

logger = logging.getLogger(__name__)

_redis_client: Optional[redis.Redis] = None


def get_redis_client() -> Optional[redis.Redis]:
    """Return a shared Redis client instance (usable directly or via FastAPI Depends)."""
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=False,
        )
    return _redis_client


def ping_redis() -> bool:
    """Check Redis connectivity without raising on startup."""
    try:
        client = get_redis_client()
        if client is None:
            return False
        ok = bool(client.ping())
        if ok:
            logger.info("Connected to Redis at %s", settings.REDIS_URL)
        return ok
    except Exception as exc:
        logger.warning("Redis unavailable at startup (%s): %s", settings.REDIS_URL, exc)
        return False


def close_redis_client() -> None:
    """Close and reset the shared Redis client."""
    global _redis_client
    if _redis_client is not None:
        try:
            _redis_client.close()
        except Exception as exc:
            logger.warning("Error closing Redis client: %s", exc)
        finally:
            _redis_client = None
