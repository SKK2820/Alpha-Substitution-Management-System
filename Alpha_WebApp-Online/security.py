"""Shared authentication rate limiting for Alpha Staff Portal.

Primary counters live in TiDB so web/mobile requests share limits across
Gunicorn workers and service restarts. If the rate-limit store is temporarily
unavailable, a bounded per-worker in-memory limiter provides degraded-mode
protection instead of making the rate-limit table a login availability SPOF.

Only SHA-256 bucket keys are stored in TiDB or memory; raw IP addresses and
usernames are never persisted by this module.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import threading
import time
from flask import request

from database import connect_db

logger = logging.getLogger(__name__)

DEFAULT_IP_LIMIT = 120
WINDOW_SECONDS = 15 * 60

# The in-memory fallback is deliberately bounded. It shadows attempts while
# TiDB is healthy, so an outage does not start every worker's local counters
# from zero. Each worker has its own fallback state; TiDB remains authoritative
# whenever it is available.
_FALLBACK_MAX_KEYS_PER_KIND = 2500
_FALLBACK_WINDOW_SECONDS = float(WINDOW_SECONDS)
_FALLBACK_PRUNE_INTERVAL_SECONDS = 60.0
_FALLBACK_OVERFLOW_MULTIPLIER = 10
_FALLBACK_OVERFLOW_MINIMUM = 1000
_FALLBACK_MAX_OVERFLOW_COUNTERS = 16
_RATE_LIMIT_STORE_RETRY_SECONDS = 30.0

_fallback_lock = threading.RLock()
_fallback_buckets = {"ip": {}, "subject": {}}
_fallback_overflow = {}
_fallback_last_prune = 0.0

_store_lock = threading.RLock()
_table_initialized = False
_store_retry_after = 0.0
_store_degraded = False


class RateLimitStoreUnavailable(RuntimeError):
    """Retained for compatibility with existing route-level exception guards.

    Normal TiDB failures are handled by the bounded local fallback and do not
    raise this exception. It is reserved for truly unexpected failures outside
    the ordinary store/fallback paths.
    """


def _mark_store_degraded(error: Exception | None = None) -> None:
    global _store_degraded, _store_retry_after
    now = time.monotonic()
    with _store_lock:
        _store_retry_after = max(_store_retry_after, now + _RATE_LIMIT_STORE_RETRY_SECONDS)
        if not _store_degraded:
            logger.warning(
                "Shared authentication rate-limit store unavailable; using bounded per-worker fallback. "
                "Rate limiting remains active but is no longer shared across workers until TiDB recovers.",
                exc_info=error is not None,
            )
            _store_degraded = True


def _mark_store_available() -> None:
    global _store_degraded, _table_initialized, _store_retry_after
    with _store_lock:
        was_degraded = _store_degraded
        _table_initialized = True
        _store_retry_after = 0.0
        _store_degraded = False
        if was_degraded:
            logger.info("Shared authentication rate-limit store recovered; returning to TiDB-backed limits.")


def initialize_auth_rate_limits() -> bool:
    """Create the shared counter table without preventing app startup.

    Returns True when the table is available. On a temporary database error it
    logs degraded mode and returns False; login routes can still use the local
    fallback. A later request retries initialization after a short cooldown.
    """
    global _table_initialized, _store_retry_after
    now = time.monotonic()
    with _store_lock:
        if now < _store_retry_after:
            return False
        if _table_initialized:
            return True
        _store_retry_after = now + _RATE_LIMIT_STORE_RETRY_SECONDS

    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS auth_rate_limits (
                bucket_hash CHAR(64) NOT NULL,
                attempt_count INT UNSIGNED NOT NULL DEFAULT 0,
                window_started_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (bucket_hash),
                KEY idx_auth_rate_limits_updated_at (updated_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        conn.commit()
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        _mark_store_degraded(exc)
        return False
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.debug("Could not close rate-limit initialization cursor", exc_info=True)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("Could not return rate-limit initialization connection", exc_info=True)

    _mark_store_available()
    return True


def _client_ip() -> str:
    """Return the platform-provided client address for rate-limit bucketing.

    Render routes public web-service traffic through Cloudflare. Prefer its
    single-address CF-Connecting-IP header there; do not parse a potentially
    client-prepended X-Forwarded-For chain ourselves. If the header is absent
    or malformed, fall back to the socket/proxy address.
    """
    if os.environ.get("RENDER", "").strip().lower() == "true":
        candidate = request.headers.get("CF-Connecting-IP", "").strip()
        if candidate:
            try:
                return ipaddress.ip_address(candidate).compressed
            except ValueError:
                pass
    return request.remote_addr or "unknown"


def _bucket_hash(scope: str, kind: str, subject: str) -> str:
    material = "\0".join(("alpha-auth-v1", scope, kind, _client_ip(), subject))
    return hashlib.sha256(material.encode("utf-8", errors="replace")).hexdigest()


def _overflow_key(scope: str, kind: str) -> str:
    return f"{scope[:64]}:{kind}"


def _prune_fallback_locked(now: float) -> None:
    global _fallback_last_prune
    if now - _fallback_last_prune < _FALLBACK_PRUNE_INTERVAL_SECONDS:
        return
    cutoff = now - _FALLBACK_WINDOW_SECONDS
    for bucket_map in _fallback_buckets.values():
        expired = [key for key, item in bucket_map.items() if item[0] <= cutoff]
        for key in expired:
            bucket_map.pop(key, None)
    expired_overflow = [
        key for key, item in _fallback_overflow.items() if item[0] <= cutoff
    ]
    for key in expired_overflow:
        _fallback_overflow.pop(key, None)
    _fallback_last_prune = now


def _fallback_increment(kind: str, scope: str, bucket_hash: str, limit: int, now: float) -> int:
    """Increment one bounded local bucket and return its attempt count.

    When the keyed map reaches capacity, new keys share a bounded per-scope
    overflow counter. For a subject overflow, the normal IP bucket still
    independently enforces the per-IP ceiling.
    """
    bucket_map = _fallback_buckets[kind]
    entry = bucket_map.get(bucket_hash)
    if entry is not None:
        if now - entry[0] >= _FALLBACK_WINDOW_SECONDS:
            entry = [now, 1]
        else:
            entry[1] += 1
        bucket_map[bucket_hash] = entry
        return entry[1]

    if len(bucket_map) < _FALLBACK_MAX_KEYS_PER_KIND:
        bucket_map[bucket_hash] = [now, 1]
        return 1

    # Capacity overflow is intentionally conservative but not as tight as a
    # per-subject limit: new subjects still share their IP bucket, while new
    # IPs share a higher aggregate ceiling for this process and scope.
    exact_overflow_id = (scope[:64], kind)
    if exact_overflow_id in _fallback_overflow:
        overflow_id = exact_overflow_id
    elif len(_fallback_overflow) < _FALLBACK_MAX_OVERFLOW_COUNTERS:
        overflow_id = exact_overflow_id
    else:
        overflow_id = ("__other_scopes__", kind)
    overflow_entry = _fallback_overflow.get(overflow_id)
    if overflow_entry is None or now - overflow_entry[0] >= _FALLBACK_WINDOW_SECONDS:
        overflow_entry = [now, 1]
    else:
        overflow_entry[1] += 1
    _fallback_overflow[overflow_id] = overflow_entry
    overflow_limit = max(_FALLBACK_OVERFLOW_MINIMUM, limit * _FALLBACK_OVERFLOW_MULTIPLIER)
    return overflow_entry[1] if overflow_entry[1] <= overflow_limit else overflow_limit + 1


def _record_fallback_attempt(
    scope: str,
    ip_bucket: str,
    subject_bucket: str,
    subject_limit: int,
    ip_limit: int,
) -> bool:
    """Shadow every attempt locally; use the result only during DB outages."""
    now = time.monotonic()
    with _fallback_lock:
        _prune_fallback_locked(now)
        ip_attempts = _fallback_increment("ip", scope, ip_bucket, ip_limit, now)
        subject_attempts = _fallback_increment(
            "subject", scope, subject_bucket, subject_limit, now
        )
    return ip_attempts <= ip_limit and subject_attempts <= subject_limit


def _clear_fallback_attempt(scope: str, subject_bucket: str, ip_bucket: str | None) -> None:
    with _fallback_lock:
        _fallback_buckets["subject"].pop(subject_bucket, None)
        if ip_bucket is not None:
            _fallback_buckets["ip"].pop(ip_bucket, None)
        # Overflow counters are aggregate across unknown keys. Do not clear
        # those on one user's successful authentication.


def _increment_bucket(cursor, bucket_hash: str) -> int:
    cursor.execute("""
        INSERT INTO auth_rate_limits
            (bucket_hash, attempt_count, window_started_at, updated_at)
        VALUES (%s, 1, UTC_TIMESTAMP(), UTC_TIMESTAMP())
        ON DUPLICATE KEY UPDATE
            attempt_count = IF(
                window_started_at <= UTC_TIMESTAMP() - INTERVAL 15 MINUTE,
                1,
                attempt_count + 1
            ),
            window_started_at = IF(
                window_started_at <= UTC_TIMESTAMP() - INTERVAL 15 MINUTE,
                UTC_TIMESTAMP(),
                window_started_at
            ),
            updated_at = UTC_TIMESTAMP()
    """, (bucket_hash,))
    cursor.execute(
        "SELECT attempt_count FROM auth_rate_limits WHERE bucket_hash=%s",
        (bucket_hash,),
    )
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("Rate-limit counter was not available after update.")
    return int(row[0])


def check_auth_rate_limit(
    scope: str,
    subject: str,
    *,
    subject_limit: int = 10,
    ip_limit: int = DEFAULT_IP_LIMIT,
) -> bool:
    """Consume IP and subject attempts using TiDB or bounded local fallback.

    TiDB is authoritative when available. Every request also updates a bounded
    per-worker shadow counter. If TiDB or the rate-limit table is unavailable,
    the shadow counter enforces the same subject/IP limits locally. This is a
    degraded-mode fallback, not unrestricted fail-open authentication.
    """
    if not isinstance(scope, str) or not scope or len(scope) > 64:
        raise ValueError("Invalid rate-limit scope.")
    subject_text = str(subject).strip().casefold()[:256]
    if subject_limit < 1 or ip_limit < 1:
        raise ValueError("Rate-limit thresholds must be positive.")

    ip_bucket = _bucket_hash(scope, "ip", "all")
    subject_bucket = _bucket_hash(scope, "subject", subject_text)
    fallback_allowed = _record_fallback_attempt(
        scope, ip_bucket, subject_bucket, int(subject_limit), int(ip_limit)
    )

    if not initialize_auth_rate_limits():
        return fallback_allowed

    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        ip_attempts = _increment_bucket(cursor, ip_bucket)
        if ip_attempts > ip_limit:
            conn.commit()
            _mark_store_available()
            return False
        subject_attempts = _increment_bucket(cursor, subject_bucket)
        conn.commit()
        _mark_store_available()
        return subject_attempts <= subject_limit
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        _mark_store_degraded(exc)
        return fallback_allowed
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.debug("Could not close rate-limit cursor", exc_info=True)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("Could not return rate-limit connection", exc_info=True)


def clear_auth_rate_limit(scope: str, subject: str, *, clear_ip: bool = False) -> None:
    """Clear a subject bucket after success, best-effort in both stores."""
    if not isinstance(scope, str) or not scope or len(scope) > 64:
        return
    subject_text = str(subject).strip().casefold()[:256]
    subject_hash = _bucket_hash(scope, "subject", subject_text)
    ip_hash = _bucket_hash(scope, "ip", "all") if clear_ip else None
    _clear_fallback_attempt(scope, subject_hash, ip_hash)

    if not initialize_auth_rate_limits():
        return

    hashes = [subject_hash]
    if ip_hash is not None:
        hashes.append(ip_hash)
    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        cursor.executemany(
            "DELETE FROM auth_rate_limits WHERE bucket_hash=%s",
            [(value,) for value in hashes],
        )
        conn.commit()
        _mark_store_available()
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        _mark_store_degraded(exc)
        # Local counters were already cleared. The successful authentication
        # or password change must not be turned into an application failure.
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.debug("Could not close rate-limit reset cursor", exc_info=True)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("Could not return rate-limit reset connection", exc_info=True)
