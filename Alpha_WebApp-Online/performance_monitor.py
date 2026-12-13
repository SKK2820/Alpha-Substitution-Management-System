"""Low-overhead request and database telemetry for Alpha Staff Portal.

The monitor deliberately logs endpoint names, timings and counters only. It
never logs SQL text, request bodies, credentials, teacher names or user IDs.
Counters are process-local (one dashboard window per Gunicorn worker).
"""
from __future__ import annotations

import os
import threading
import time
from flask import g, request

from database import (
    begin_database_request_tracking,
    end_database_request_tracking,
    get_database_pool_metrics,
    release_unclosed_request_connections,
)

_WINDOW_LOCK = threading.Lock()
_WINDOW_STARTED = time.monotonic()
_WINDOW = {
    "requests": 0,
    "api_requests": 0,
    "web_requests": 0,
    "status_2xx": 0,
    "status_3xx": 0,
    "status_4xx": 0,
    "status_5xx": 0,
    "slow_requests": 0,
    "request_seconds_total": 0.0,
    "request_seconds_max": 0.0,
    "db_connections": 0,
    "db_connection_seconds": 0.0,
    "sql_calls": 0,
    "sql_execute_seconds": 0.0,
    "sql_fetch_seconds": 0.0,
    "db_cursor_closes": 0,
    "db_cursor_close_seconds": 0.0,
    "db_commits": 0,
    "db_commit_seconds": 0.0,
    "db_rollbacks": 0,
    "db_rollback_seconds": 0.0,
    "db_closes": 0,
    "db_close_seconds": 0.0,
    "db_checkout_failures": 0,
}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _format_ms(seconds: float) -> float:
    return round(float(seconds or 0.0) * 1000.0, 2)


def _emit_request_log(status_code: int, response_bytes: int | None = None) -> None:
    started = getattr(g, "_alpha_perf_started", None)
    if started is None:
        return

    duration = max(0.0, time.perf_counter() - started)
    stats = getattr(g, "_alpha_perf_db_stats", {}) or {}
    api_request = request.path.startswith("/api/")
    endpoint = request.endpoint or "unmatched"
    slow_limit_ms = _env_int("ALPHA_PERF_SLOW_REQUEST_MS", 1000, 100, 60000)
    is_slow = duration * 1000.0 >= slow_limit_ms

    # Static asset requests are excluded to keep Render logs useful. All API
    # requests and all other routed requests are recorded.
    should_log = endpoint != "static"
    if should_log:
        print(
            "[ALPHA_PERF] REQUEST"
            " | pid=%d | id=%s | method=%s | route=%s | status=%d | api=%s"
            " | duration_ms=%.2f | db_checkouts=%d | db_acquire_ms=%.2f"
            " | sql_calls=%d | sql_execute_ms=%.2f | sql_fetch_ms=%.2f"
            " | commits=%d | commit_ms=%.2f | rollbacks=%d | rollback_ms=%.2f"
            " | db_closes=%d | close_ms=%.2f | cursor_closes=%d | cursor_close_ms=%.2f"
            " | response_bytes=%s | slow=%s"
            % (
                os.getpid(),
                getattr(g, "_alpha_perf_request_id", "-"),
                request.method,
                endpoint,
                int(status_code or 0),
                "yes" if api_request else "no",
                duration * 1000.0,
                int(stats.get("connection_count", 0)),
                _format_ms(stats.get("connection_seconds", 0.0)),
                int(stats.get("query_count", 0)),
                _format_ms(stats.get("execute_seconds", 0.0)),
                _format_ms(stats.get("fetch_seconds", 0.0)),
                int(stats.get("commit_count", 0)),
                _format_ms(stats.get("commit_seconds", 0.0)),
                int(stats.get("rollback_count", 0)),
                _format_ms(stats.get("rollback_seconds", 0.0)),
                int(stats.get("close_count", 0)),
                _format_ms(stats.get("close_seconds", 0.0)),
                int(stats.get("cursor_close_count", 0)),
                _format_ms(stats.get("cursor_close_seconds", 0.0)),
                response_bytes if response_bytes is not None else "-",
                "yes" if is_slow else "no",
            ),
            flush=True,
        )

    _update_dashboard_window(
        duration=duration,
        api_request=api_request,
        endpoint=endpoint,
        status_code=int(status_code or 0),
        is_slow=is_slow,
        stats=stats,
        included=should_log,
    )


def _update_dashboard_window(duration, api_request, endpoint, status_code,
                             is_slow, stats, included):
    global _WINDOW_STARTED

    if not included:
        return

    with _WINDOW_LOCK:
        _WINDOW["requests"] += 1
        _WINDOW["api_requests"] += int(api_request)
        _WINDOW["web_requests"] += int(not api_request)
        if 200 <= status_code < 300:
            _WINDOW["status_2xx"] += 1
        elif 300 <= status_code < 400:
            _WINDOW["status_3xx"] += 1
        elif 400 <= status_code < 500:
            _WINDOW["status_4xx"] += 1
        elif status_code >= 500:
            _WINDOW["status_5xx"] += 1

        _WINDOW["slow_requests"] += int(is_slow)
        _WINDOW["request_seconds_total"] += duration
        _WINDOW["request_seconds_max"] = max(
            _WINDOW["request_seconds_max"], duration
        )

        for key in (
            "connection_count", "query_count", "commit_count",
            "rollback_count", "close_count", "cursor_close_count",
            "pool_checkout_failures",
        ):
            target = {
                "connection_count": "db_connections",
                "query_count": "sql_calls",
                "commit_count": "db_commits",
                "rollback_count": "db_rollbacks",
                "close_count": "db_closes",
                "cursor_close_count": "db_cursor_closes",
                "pool_checkout_failures": "db_checkout_failures",
            }[key]
            _WINDOW[target] += int(stats.get(key, 0))

        for source, target in (
            ("connection_seconds", "db_connection_seconds"),
            ("execute_seconds", "sql_execute_seconds"),
            ("fetch_seconds", "sql_fetch_seconds"),
            ("commit_seconds", "db_commit_seconds"),
            ("rollback_seconds", "db_rollback_seconds"),
            ("close_seconds", "db_close_seconds"),
            ("cursor_close_seconds", "db_cursor_close_seconds"),
        ):
            _WINDOW[target] += float(stats.get(source, 0.0))

        every = _env_int("ALPHA_PERF_SUMMARY_EVERY", 25, 1, 10000)
        seconds = _env_int("ALPHA_PERF_SUMMARY_SECONDS", 60, 5, 3600)
        elapsed = max(0.001, time.monotonic() - _WINDOW_STARTED)
        if _WINDOW["requests"] < every and elapsed < seconds:
            return

        snapshot = dict(_WINDOW)
        window_seconds = elapsed
        for key in _WINDOW:
            _WINDOW[key] = 0
        _WINDOW_STARTED = time.monotonic()

    try:
        pool = get_database_pool_metrics()
    except Exception:
        pool = {}

    request_count = max(1, snapshot["requests"])
    print(
        "[ALPHA_PERF] DASHBOARD"
        " | pid=%d | window_s=%.1f | requests=%d | api_requests=%d"
        " | web_requests=%d | 2xx=%d | 3xx=%d | 4xx=%d | 5xx=%d"
        " | avg_request_ms=%.2f | max_request_ms=%.2f | slow_requests=%d"
        " | db_pool_size=%s | db_pool_active=%s | db_pool_peak=%s"
        " | pool_total_checkouts=%s | pool_returns=%s | pool_checkout_failures=%s"
        " | db_checkouts=%d | db_acquire_total_ms=%.2f | db_acquire_avg_ms=%.2f"
        " | sql_calls=%d | sql_execute_total_ms=%.2f | sql_avg_ms=%.2f | sql_fetch_total_ms=%.2f"
        " | commits=%d | commit_total_ms=%.2f | rollbacks=%d"
        " | rollback_total_ms=%.2f | db_closes=%d | db_close_total_ms=%.2f"
        " | cursor_closes=%d | cursor_close_total_ms=%.2f"
        % (
            os.getpid(), window_seconds, snapshot["requests"],
            snapshot["api_requests"], snapshot["web_requests"],
            snapshot["status_2xx"], snapshot["status_3xx"],
            snapshot["status_4xx"], snapshot["status_5xx"],
            _format_ms(snapshot["request_seconds_total"] / request_count / 1.0),
            _format_ms(snapshot["request_seconds_max"]),
            snapshot["slow_requests"],
            pool.get("pool_size", "-"),
            pool.get("active_leases", "-"),
            pool.get("peak_active_leases", "-"),
            pool.get("total_checkouts", "-"),
            pool.get("returns", "-"),
            pool.get("checkout_failures", "-"),
            snapshot["db_connections"],
            _format_ms(snapshot["db_connection_seconds"]),
            _format_ms(
                snapshot["db_connection_seconds"] / max(1, snapshot["db_connections"])
            ),
            snapshot["sql_calls"],
            _format_ms(snapshot["sql_execute_seconds"]),
            _format_ms(
                snapshot["sql_execute_seconds"] / max(1, snapshot["sql_calls"])
            ),
            _format_ms(snapshot["sql_fetch_seconds"]),
            snapshot["db_commits"],
            _format_ms(snapshot["db_commit_seconds"]),
            snapshot["db_rollbacks"],
            _format_ms(snapshot["db_rollback_seconds"]),
            snapshot["db_closes"],
            _format_ms(snapshot["db_close_seconds"]),
            snapshot["db_cursor_closes"],
            _format_ms(snapshot["db_cursor_close_seconds"]),
        ),
        flush=True,
    )


def install_performance_monitor(app) -> None:
    """Install lightweight request + DB telemetry on a Flask application."""

    @app.before_request
    def _alpha_performance_start():
        token, stats = begin_database_request_tracking()
        g._alpha_perf_db_token = token
        g._alpha_perf_db_stats = stats
        g._alpha_perf_started = time.perf_counter()
        # Generated locally; never echo client-provided IDs into the log.
        g._alpha_perf_request_id = "%x-%x" % (
            os.getpid(), time.time_ns() & 0xFFFFFFFF
        )
        g._alpha_perf_finished = False

    @app.after_request
    def _alpha_performance_finish(response):
        if not getattr(g, "_alpha_perf_finished", False):
            try:
                recovered = release_unclosed_request_connections()
                if recovered:
                    print(
                        "[ALPHA_PERF] DB_LEASES_RECOVERED | pid=%d | count=%d"
                        % (os.getpid(), recovered),
                        flush=True,
                    )
                response_bytes = response.calculate_content_length()
            except Exception:
                response_bytes = None
            try:
                _emit_request_log(response.status_code, response_bytes)
            except Exception as monitor_error:
                print(
                    "[ALPHA_PERF] MONITOR_ERROR | type=%s"
                    % type(monitor_error).__name__,
                    flush=True,
                )
            finally:
                end_database_request_tracking(
                    getattr(g, "_alpha_perf_db_token", None)
                )
                g._alpha_perf_finished = True
        return response

    @app.teardown_request
    def _alpha_performance_teardown(error):
        # Ensure the ContextVar is always restored even on an unhandled
        # exception where after_request did not complete.
        if getattr(g, "_alpha_perf_finished", False):
            return
        try:
            recovered = release_unclosed_request_connections()
            if recovered:
                print(
                    "[ALPHA_PERF] DB_LEASES_RECOVERED | pid=%d | count=%d"
                    % (os.getpid(), recovered),
                    flush=True,
                )
            _emit_request_log(500 if error else 0, None)
        except Exception as monitor_error:
            print(
                "[ALPHA_PERF] MONITOR_ERROR | type=%s"
                % type(monitor_error).__name__,
                flush=True,
            )
        finally:
            end_database_request_tracking(
                getattr(g, "_alpha_perf_db_token", None)
            )
            g._alpha_perf_finished = True
