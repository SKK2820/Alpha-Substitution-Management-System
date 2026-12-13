"""Shared authentication rate limiting for Alpha Staff Portal.

Rate-limit counters are stored in TiDB so web and mobile login attempts share
limits across Gunicorn workers and service restarts. Only SHA-256 bucket keys
are stored; raw IP addresses and usernames are never persisted here.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
from flask import request

from database import connect_db

DEFAULT_IP_LIMIT = 120


class RateLimitStoreUnavailable(RuntimeError):
    """Raised when the shared rate-limit store cannot be checked safely."""


def initialize_auth_rate_limits() -> None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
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
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cursor.close()
        finally:
            conn.close()


def _client_ip() -> str:
    """Return the platform-provided client address for rate-limit bucketing.

    Render routes public web-service traffic through Cloudflare. Prefer its
    single-address CF-Connecting-IP header there; do not parse a potentially
    client-prepended X-Forwarded-For chain ourselves. If the header is absent
    or malformed, fall back to the socket/proxy address (which is safer than
    trusting an unverified forwarded value, though less granular).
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
    """Consume one attempt from both IP and IP+subject buckets.

    Returns True when the attempt is within both limits. Fails closed by
    raising RateLimitStoreUnavailable if TiDB cannot safely track attempts.
    """
    ip_bucket = _bucket_hash(scope, "ip", "all")
    subject_bucket = _bucket_hash(scope, "subject", str(subject).strip().casefold())
    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        ip_attempts = _increment_bucket(cursor, ip_bucket)
        if ip_attempts > ip_limit:
            conn.commit()
            return False
        subject_attempts = _increment_bucket(cursor, subject_bucket)
        conn.commit()
        return subject_attempts <= subject_limit
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        raise RateLimitStoreUnavailable("Shared authentication rate limiting is unavailable.") from exc
    finally:
        if cursor is not None:
            try:
                cursor.close()
            finally:
                if conn is not None:
                    conn.close()
        elif conn is not None:
            conn.close()


def clear_auth_rate_limit(scope: str, subject: str, *, clear_ip: bool = False) -> None:
    """Clear a subject bucket after successful authentication/change."""
    hashes = [_bucket_hash(scope, "subject", str(subject).strip().casefold())]
    if clear_ip:
        hashes.append(_bucket_hash(scope, "ip", "all"))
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
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        raise RateLimitStoreUnavailable("Could not reset authentication rate limit.") from exc
    finally:
        if cursor is not None:
            try:
                cursor.close()
            finally:
                if conn is not None:
                    conn.close()
        elif conn is not None:
            conn.close()
