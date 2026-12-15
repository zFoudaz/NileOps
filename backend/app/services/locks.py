from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from typing import Any, Optional, Sequence
import uuid

import redis

from app.config import settings

logger = logging.getLogger(__name__)

REVIEW_LOCK_PREFIX = "nileops:lock:review:"
VERIFY_LOCK_PREFIX = "nileops:lock:verify:"
_MAX_WATCH_RETRIES = 3


@dataclass
class ReviewLockInfo:
    """Metadata describing an active employee review claim on a request."""

    employee_id: str
    employee_name: str
    locked_at: datetime
    expires_in_seconds: int


def _review_key(request_id: uuid.UUID) -> str:
    return f"{REVIEW_LOCK_PREFIX}{request_id}"


def _verify_key(request_id: uuid.UUID) -> str:
    return f"{VERIFY_LOCK_PREFIX}{request_id}"


def _parse_lock_payload(raw: Optional[str], ttl: Optional[int]) -> Optional[ReviewLockInfo]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        locked_at_raw = data.get("locked_at")
        locked_at = (
            datetime.fromisoformat(locked_at_raw)
            if isinstance(locked_at_raw, str)
            else datetime.now(timezone.utc)
        )
        if locked_at.tzinfo is None:
            locked_at = locked_at.replace(tzinfo=timezone.utc)
        ttl_val = int(ttl) if ttl is not None and ttl > 0 else settings.REVIEW_LOCK_TTL_SECONDS
        return ReviewLockInfo(
            employee_id=str(data["employee_id"]),
            employee_name=str(data.get("employee_name") or "Employee"),
            locked_at=locked_at,
            expires_in_seconds=ttl_val,
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Failed to parse review lock payload: %s", exc)
        return None


def acquire_or_refresh_review_lock(
    redis_client: Optional[redis.Redis],
    request_id: uuid.UUID,
    employee_id: uuid.UUID,
    employee_name: str,
    ttl: Optional[int] = None,
) -> tuple[bool, Optional[ReviewLockInfo]]:
    """Acquire a review lock or refresh its TTL if already held by the same employee."""
    if redis_client is None:
        return True, None

    ttl_sec = ttl if ttl is not None else settings.REVIEW_LOCK_TTL_SECONDS
    key = _review_key(request_id)
    emp_id_str = str(employee_id)

    try:
        for _ in range(_MAX_WATCH_RETRIES):
            now = datetime.now(timezone.utc)
            payload = json.dumps(
                {
                    "employee_id": emp_id_str,
                    "employee_name": employee_name,
                    "locked_at": now.isoformat(),
                }
            )
            if redis_client.set(key, payload, nx=True, ex=ttl_sec):
                return True, ReviewLockInfo(
                    employee_id=emp_id_str,
                    employee_name=employee_name,
                    locked_at=now,
                    expires_in_seconds=ttl_sec,
                )

            with redis_client.pipeline(transaction=True) as pipe:
                try:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    existing_ttl = pipe.ttl(key)
                    if raw is None:
                        pipe.unwatch()
                        continue

                    existing = _parse_lock_payload(raw, existing_ttl)
                    if existing is None:
                        pipe.unwatch()
                        continue

                    if existing.employee_id != emp_id_str:
                        pipe.unwatch()
                        return False, existing

                    refreshed_payload = json.dumps(
                        {
                            "employee_id": emp_id_str,
                            "employee_name": employee_name,
                            "locked_at": existing.locked_at.isoformat(),
                        }
                    )
                    pipe.multi()
                    pipe.set(key, refreshed_payload, ex=ttl_sec)
                    pipe.execute()
                    return True, ReviewLockInfo(
                        employee_id=emp_id_str,
                        employee_name=employee_name,
                        locked_at=existing.locked_at,
                        expires_in_seconds=ttl_sec,
                    )
                except redis.WatchError:
                    continue

        existing = get_review_lock(redis_client, request_id)
        if existing and existing.employee_id != emp_id_str:
            return False, existing
        return True, existing
    except redis.RedisError as exc:
        logger.warning("Redis error acquiring review lock for %s: %s", request_id, exc)
        return True, None


def release_review_lock(
    redis_client: Optional[redis.Redis],
    request_id: uuid.UUID,
    employee_id: uuid.UUID,
    force: bool = False,
) -> bool:
    """Release a review lock if owned by employee_id (or unconditionally when force=True)."""
    if redis_client is None:
        return False

    key = _review_key(request_id)
    emp_id_str = str(employee_id)

    try:
        if force:
            return bool(redis_client.delete(key))

        for _ in range(_MAX_WATCH_RETRIES):
            with redis_client.pipeline(transaction=True) as pipe:
                try:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    if raw is None:
                        pipe.unwatch()
                        return False
                    existing = _parse_lock_payload(raw, None)
                    if existing is None or existing.employee_id != emp_id_str:
                        pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
                    return True
                except redis.WatchError:
                    continue
        return False
    except redis.RedisError as exc:
        logger.warning("Redis error releasing review lock for %s: %s", request_id, exc)
        return False


def get_review_lock(
    redis_client: Optional[redis.Redis],
    request_id: uuid.UUID,
) -> Optional[ReviewLockInfo]:
    """Fetch active review lock info for a single request."""
    if redis_client is None:
        return None

    key = _review_key(request_id)
    try:
        with redis_client.pipeline(transaction=False) as pipe:
            pipe.get(key)
            pipe.ttl(key)
            raw, ttl = pipe.execute()
        return _parse_lock_payload(raw, ttl)
    except redis.RedisError as exc:
        logger.warning("Redis error reading review lock for %s: %s", request_id, exc)
        return None


def get_review_locks_bulk(
    redis_client: Optional[redis.Redis],
    request_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, ReviewLockInfo]:
    """Fetch active review locks for multiple requests in a single round-trip batch."""
    if redis_client is None or not request_ids:
        return {}

    keys = [_review_key(rid) for rid in request_ids]
    try:
        raw_values = redis_client.mget(keys)
        present = [
            (rid, key, raw)
            for rid, key, raw in zip(request_ids, keys, raw_values)
            if raw is not None
        ]
        if not present:
            return {}

        with redis_client.pipeline(transaction=False) as pipe:
            for _, key, _ in present:
                pipe.ttl(key)
            ttls = pipe.execute()

        result: dict[uuid.UUID, ReviewLockInfo] = {}
        for (rid, _, raw), ttl in zip(present, ttls):
            info = _parse_lock_payload(raw, ttl)
            if info is not None:
                result[rid] = info
        return result
    except redis.RedisError as exc:
        logger.warning("Redis error reading bulk review locks: %s", exc)
        return {}


def acquire_verify_mutex(
    redis_client: Optional[redis.Redis],
    request_id: uuid.UUID,
    employee_id: uuid.UUID,
    employee_name: str,
    ttl: Optional[int] = None,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """Acquire a short-lived decision mutex; returns (token, None) or (None, holder_dict)."""
    if redis_client is None:
        return "noop", None

    ttl_sec = ttl if ttl is not None else settings.VERIFY_LOCK_TTL_SECONDS
    key = _verify_key(request_id)
    token = str(uuid.uuid4())
    payload = json.dumps(
        {
            "token": token,
            "employee_id": str(employee_id),
            "employee_name": employee_name,
        }
    )

    try:
        if redis_client.set(key, payload, nx=True, ex=ttl_sec):
            return token, None

        raw = redis_client.get(key)
        holder: dict[str, Any] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    holder = parsed
            except json.JSONDecodeError:
                holder = {}
        return None, holder
    except redis.RedisError as exc:
        logger.warning("Redis error acquiring verify mutex for %s: %s", request_id, exc)
        return "noop", None


def release_verify_mutex(
    redis_client: Optional[redis.Redis],
    request_id: uuid.UUID,
    token: Optional[str],
) -> None:
    """Release the verify mutex only if its stored token matches."""
    if redis_client is None or not token or token == "noop":
        return

    key = _verify_key(request_id)
    try:
        for _ in range(_MAX_WATCH_RETRIES):
            with redis_client.pipeline(transaction=True) as pipe:
                try:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    if not raw:
                        pipe.unwatch()
                        return
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError:
                        pipe.unwatch()
                        return
                    if not isinstance(parsed, dict) or parsed.get("token") != token:
                        pipe.unwatch()
                        return
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
                    return
                except redis.WatchError:
                    continue
    except redis.RedisError as exc:
        logger.warning("Redis error releasing verify mutex for %s: %s", request_id, exc)
