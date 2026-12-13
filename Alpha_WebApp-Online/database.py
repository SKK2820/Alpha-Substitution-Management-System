import hmac
import logging
import os
import re
import time
import threading
import secrets
from contextlib import contextmanager
from contextvars import ContextVar

import certifi
import mysql.connector
from mysql.connector.pooling import MySQLConnectionPool
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash

# Load .env during local development. Render supplies the same values
# through its Environment Variables dashboard, so no .env file is needed there.
load_dotenv()



MAX_SUBSTITUTIONS_PER_DAY = 4


# Maps each substitution to its related absence records. Legacy records
# that still use substitutions.absence_id are included until migrated.
_SUBSTITUTION_ABSENCE_MAP_SQL = r"""
SELECT
        s.id AS substitution_id,
        s.absence_id
    FROM substitutions s
    WHERE s.absence_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM substitution_absences sa
          WHERE sa.substitution_id = s.id
      )

    UNION ALL

    SELECT
        sa.substitution_id,
        sa.absence_id
    FROM substitution_absences sa
"""

_SUBSTITUTION_ABSENCE_SUMMARY_SQL = r"""
SELECT
        linked.substitution_id,
        MIN(a.date) AS absence_date,
        MIN(a.day) AS absence_day,
        GROUP_CONCAT(
            DISTINCT absent_teacher.name
            ORDER BY absent_teacher.name
            SEPARATOR ', '
        ) AS absent_teacher_names,
        GROUP_CONCAT(
            DISTINCT a.id
            ORDER BY a.id
            SEPARATOR ','
        ) AS absence_ids
    FROM (
        SELECT
        s.id AS substitution_id,
        s.absence_id
    FROM substitutions s
    WHERE s.absence_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM substitution_absences sa
          WHERE sa.substitution_id = s.id
      )

    UNION ALL

    SELECT
        sa.substitution_id,
        sa.absence_id
    FROM substitution_absences sa
    ) AS linked
    JOIN absences a
      ON a.id = linked.absence_id
    JOIN teachers absent_teacher
      ON absent_teacher.id = a.teacher_id
    GROUP BY linked.substitution_id
"""



def _database_config(include_database=True):
    """Build the TiDB connection settings from environment variables."""
    required = ("TIDB_HOST", "TIDB_USER", "TIDB_PASSWORD", "TIDB_DB_NAME")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing database environment variable(s): " + ", ".join(missing)
        )

    database_name = os.environ["TIDB_DB_NAME"].strip()
    # Database names are interpolated only in CREATE DATABASE. Restrict the
    # value to ordinary identifier characters to prevent SQL injection.
    if not re.fullmatch(r"[A-Za-z0-9_]+", database_name):
        raise RuntimeError("TIDB_DB_NAME contains unsupported characters.")

    host = os.environ["TIDB_HOST"].strip()
    config = {
        "host": os.environ["TIDB_HOST"].strip(),
        "port": int(os.getenv("TIDB_PORT", "3306")),
        "user": os.environ["TIDB_USER"].strip(),
        "password": os.environ["TIDB_PASSWORD"],
        "autocommit": False,
        "connection_timeout": 30,
    }

    # Keep local MySQL development simple, but automatically require verified
    # TLS for remote databases such as TiDB Cloud (including Render production).
    if host.casefold() in {"localhost", "127.0.0.1", "::1"}:
        config["ssl_disabled"] = True
    else:
        config.update({
            "ssl_ca": certifi.where(),
            "ssl_verify_cert": True,
            "ssl_verify_identity": True,
        })

    if include_database:
        config["database"] = database_name

    return config


# Request-scoped SQL instrumentation.
# A stack is used so the request-wide monitor also sees SQL executed inside
# narrower track_database_queries() profiling blocks.
_DATABASE_QUERY_STATS = ContextVar("database_query_stats", default=())

# Track pooled connections acquired during a Flask request. This catches
# legacy helpers that exit early before reaching their explicit conn.close().
_DATABASE_REQUEST_CONNECTIONS = ContextVar(
    "alpha_database_request_connections", default=None
)

# One pool per Gunicorn worker process. MySQL Connector's pooled connection
# close() returns the lease to the pool rather than closing the TCP/TLS session.
_DATABASE_POOL = None
_DATABASE_POOL_LOCK = threading.Lock()
_DATABASE_POOL_SIZE = None
_DATABASE_POOL_PID = None

_POOL_METRICS_LOCK = threading.Lock()
_POOL_METRICS = {
    "total_checkouts": 0,
    "active_leases": 0,
    "peak_active_leases": 0,
    "checkout_failures": 0,
    "returns": 0,
    "checkout_seconds_total": 0.0,
    "pool_init_seconds": 0.0,
}


def _reset_database_pool_after_fork():
    """Discard inherited pool state so each Gunicorn child owns its sockets."""
    global _DATABASE_POOL, _DATABASE_POOL_LOCK, _DATABASE_POOL_SIZE
    global _DATABASE_POOL_PID, _POOL_METRICS_LOCK, _POOL_METRICS

    _DATABASE_POOL = None
    _DATABASE_POOL_SIZE = None
    _DATABASE_POOL_PID = None
    _DATABASE_POOL_LOCK = threading.Lock()
    _POOL_METRICS_LOCK = threading.Lock()
    _POOL_METRICS = {
        "total_checkouts": 0,
        "active_leases": 0,
        "peak_active_leases": 0,
        "checkout_failures": 0,
        "returns": 0,
        "checkout_seconds_total": 0.0,
        "pool_init_seconds": 0.0,
    }


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_database_pool_after_fork)


def _new_database_stats():
    return {
        "query_count": 0,
        "execute_seconds": 0.0,
        "fetch_seconds": 0.0,
        "cursor_close_count": 0,
        "cursor_close_seconds": 0.0,
        "connection_count": 0,
        "connection_seconds": 0.0,
        "close_count": 0,
        "close_seconds": 0.0,
        "commit_count": 0,
        "commit_seconds": 0.0,
        "rollback_count": 0,
        "rollback_seconds": 0.0,
        "pool_checkout_failures": 0,
    }


def _active_stats_stack():
    value = _DATABASE_QUERY_STATS.get()
    if value is None:
        return ()
    # Backward compatibility if a context created by older code left a dict.
    return value if isinstance(value, tuple) else (value,)


def _record_database_stat(key, value=1):
    """Add a measurement to every active scope (request and nested profiler)."""
    for stats in _active_stats_stack():
        stats[key] = stats.get(key, 0) + value


def begin_database_request_tracking():
    """Begin request telemetry and pooled-connection lease tracking."""
    stats = _new_database_stats()
    stats_token = _DATABASE_QUERY_STATS.set(_active_stats_stack() + (stats,))
    leases_token = _DATABASE_REQUEST_CONNECTIONS.set([])
    return (stats_token, leases_token), stats


def release_unclosed_request_connections():
    """Return pooled connections still leased when a request is ending.

    Normal helpers continue to close their own connections. This request-level
    safety net catches exceptions/early returns in legacy helpers without
    rewriting their SQL, transaction boundaries, or return values.
    """
    connections = _DATABASE_REQUEST_CONNECTIONS.get()
    if not connections:
        return 0

    recovered = 0
    for connection in reversed(connections):
        if getattr(connection, "_released", True):
            continue
        try:
            # A leaked lease may still hold an uncommitted transaction after
            # an exception. Roll it back before returning the connection.
            try:
                connection.rollback()
            except Exception as rollback_error:
                print(
                    "[ALPHA_PERF] DB_LEASE_ROLLBACK_FAILED | pid=%s | error_type=%s"
                    % (os.getpid(), type(rollback_error).__name__),
                    flush=True,
                )
            connection.close()
            recovered += 1
        except Exception as close_error:
            # _TrackedConnection marks the lease released in its finally block.
            print(
                "[ALPHA_PERF] DB_LEASE_RECOVERY_FAILED | pid=%s | error_type=%s"
                % (os.getpid(), type(close_error).__name__),
                flush=True,
            )
    return recovered


def end_database_request_tracking(token):
    """Restore request contexts after releasing any remaining pooled leases."""
    if token is None:
        return
    if isinstance(token, tuple) and len(token) == 2:
        stats_token, leases_token = token
        try:
            release_unclosed_request_connections()
        finally:
            _DATABASE_REQUEST_CONNECTIONS.reset(leases_token)
            _DATABASE_QUERY_STATS.reset(stats_token)
    else:
        # Compatibility with any older caller retaining the original token.
        _DATABASE_QUERY_STATS.reset(token)


@contextmanager
def track_database_queries():
    """Collect SQL/connection timings for a local operation within a request."""
    stats = _new_database_stats()
    token = _DATABASE_QUERY_STATS.set(_active_stats_stack() + (stats,))
    try:
        yield stats
    finally:
        _DATABASE_QUERY_STATS.reset(token)


class _TrackedCursor:
    """Transparent cursor proxy that counts SQL calls without logging SQL data."""

    def __init__(self, cursor):
        self._cursor = cursor
        self._closed = False

    def execute(self, *args, **kwargs):
        _record_database_stat("query_count", 1)
        started = time.perf_counter()
        try:
            return self._cursor.execute(*args, **kwargs)
        finally:
            _record_database_stat("execute_seconds", time.perf_counter() - started)

    def executemany(self, *args, **kwargs):
        _record_database_stat("query_count", 1)
        started = time.perf_counter()
        try:
            return self._cursor.executemany(*args, **kwargs)
        finally:
            _record_database_stat("execute_seconds", time.perf_counter() - started)

    def fetchone(self, *args, **kwargs):
        started = time.perf_counter()
        try:
            return self._cursor.fetchone(*args, **kwargs)
        finally:
            _record_database_stat("fetch_seconds", time.perf_counter() - started)

    def fetchall(self, *args, **kwargs):
        started = time.perf_counter()
        try:
            return self._cursor.fetchall(*args, **kwargs)
        finally:
            _record_database_stat("fetch_seconds", time.perf_counter() - started)

    def fetchmany(self, *args, **kwargs):
        started = time.perf_counter()
        try:
            return self._cursor.fetchmany(*args, **kwargs)
        finally:
            _record_database_stat("fetch_seconds", time.perf_counter() - started)

    def close(self, *args, **kwargs):
        if self._closed:
            return None
        started = time.perf_counter()
        try:
            return self._cursor.close(*args, **kwargs)
        finally:
            self._closed = True
            _record_database_stat("cursor_close_count", 1)
            _record_database_stat(
                "cursor_close_seconds", time.perf_counter() - started
            )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _TrackedConnection:
    """Proxy that returns pooled connections and records active pool leases."""

    def __init__(self, connection):
        self._connection = connection
        self._released = False

    def cursor(self, *args, **kwargs):
        cursor = self._connection.cursor(*args, **kwargs)
        return _TrackedCursor(cursor) if _active_stats_stack() else cursor

    def commit(self, *args, **kwargs):
        started = time.perf_counter()
        try:
            return self._connection.commit(*args, **kwargs)
        finally:
            _record_database_stat("commit_count", 1)
            _record_database_stat(
                "commit_seconds", time.perf_counter() - started
            )

    def rollback(self, *args, **kwargs):
        started = time.perf_counter()
        try:
            return self._connection.rollback(*args, **kwargs)
        finally:
            _record_database_stat("rollback_count", 1)
            _record_database_stat(
                "rollback_seconds", time.perf_counter() - started
            )

    def close(self, *args, **kwargs):
        if self._released:
            return None
        started = time.perf_counter()
        try:
            return self._connection.close(*args, **kwargs)
        finally:
            self._released = True
            _record_database_stat("close_count", 1)
            _record_database_stat(
                "close_seconds", time.perf_counter() - started
            )
            _record_pool_return()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _configured_pool_size():
    raw_size = (os.getenv("DB_POOL_SIZE", "5").strip() or "5")
    try:
        pool_size = int(raw_size)
    except ValueError as exc:
        raise RuntimeError("DB_POOL_SIZE must be an integer between 1 and 32.") from exc
    if not 1 <= pool_size <= 32:
        raise RuntimeError("DB_POOL_SIZE must be between 1 and 32.")
    return pool_size


def _get_database_pool():
    """Create the per-worker pool lazily so imports do not open DB sockets."""
    global _DATABASE_POOL, _DATABASE_POOL_SIZE, _DATABASE_POOL_PID

    current_pid = os.getpid()
    if _DATABASE_POOL is not None and _DATABASE_POOL_PID == current_pid:
        return _DATABASE_POOL

    with _DATABASE_POOL_LOCK:
        if _DATABASE_POOL is not None and _DATABASE_POOL_PID == current_pid:
            return _DATABASE_POOL

        # A safety net in addition to register_at_fork(), for runtimes where
        # at-fork callbacks are unavailable.
        _DATABASE_POOL = None
        _DATABASE_POOL_SIZE = None
        _DATABASE_POOL_PID = None

        pool_size = _configured_pool_size()
        pool_name = "alpha_tidb_%s" % os.getpid()
        started = time.perf_counter()
        try:
            pool = MySQLConnectionPool(
                pool_name=pool_name,
                pool_size=pool_size,
                pool_reset_session=True,
                **_database_config(),
            )
        except Exception as pool_error:
            print(
                "[ALPHA_PERF] DB_POOL_INIT_FAILED | pid=%s | error_type=%s"
                % (os.getpid(), type(pool_error).__name__),
                flush=True,
            )
            raise
        initialization_seconds = time.perf_counter() - started

        _DATABASE_POOL = pool
        _DATABASE_POOL_SIZE = pool_size
        _DATABASE_POOL_PID = current_pid
        with _POOL_METRICS_LOCK:
            _POOL_METRICS["pool_init_seconds"] = initialization_seconds

        print(
            "[ALPHA_PERF] DB_POOL_READY | pid=%s | pool_size=%d | initialization_ms=%.2f"
            % (os.getpid(), pool_size, initialization_seconds * 1000.0),
            flush=True,
        )
        return _DATABASE_POOL


def _record_pool_checkout(elapsed_seconds):
    with _POOL_METRICS_LOCK:
        _POOL_METRICS["total_checkouts"] += 1
        _POOL_METRICS["active_leases"] += 1
        _POOL_METRICS["peak_active_leases"] = max(
            _POOL_METRICS["peak_active_leases"],
            _POOL_METRICS["active_leases"],
        )
        _POOL_METRICS["checkout_seconds_total"] += elapsed_seconds


def _record_pool_checkout_failure():
    with _POOL_METRICS_LOCK:
        _POOL_METRICS["checkout_failures"] += 1
    _record_database_stat("pool_checkout_failures", 1)


def _record_pool_return():
    with _POOL_METRICS_LOCK:
        _POOL_METRICS["returns"] += 1
        _POOL_METRICS["active_leases"] = max(
            0, _POOL_METRICS["active_leases"] - 1
        )


def get_database_pool_metrics():
    """Return process-local pool counters for Render performance logs."""
    with _POOL_METRICS_LOCK:
        metrics = dict(_POOL_METRICS)
    metrics["pool_size"] = _DATABASE_POOL_SIZE or _configured_pool_size()
    metrics["pool_initialized"] = (
        _DATABASE_POOL is not None and _DATABASE_POOL_PID == os.getpid()
    )
    if metrics["total_checkouts"]:
        metrics["average_checkout_seconds"] = (
            metrics["checkout_seconds_total"] / metrics["total_checkouts"]
        )
    else:
        metrics["average_checkout_seconds"] = 0.0
    return metrics


def _active_database_query_count():
    """SQL count in the innermost active profiling scope, or zero."""
    stack = _active_stats_stack()
    return stack[-1]["query_count"] if stack else 0


def connect_db():
    """Acquire a reusable TiDB connection from this worker's bounded pool."""
    started = time.perf_counter()
    try:
        connection = _get_database_pool().get_connection()
    except Exception as pool_error:
        _record_pool_checkout_failure()
        print(
            "[ALPHA_PERF] DB_POOL_CHECKOUT_FAILED | pid=%s | error_type=%s"
            % (os.getpid(), type(pool_error).__name__),
            flush=True,
        )
        raise

    elapsed = time.perf_counter() - started
    _record_pool_checkout(elapsed)
    _record_database_stat("connection_count", 1)
    _record_database_stat("connection_seconds", elapsed)
    tracked = _TrackedConnection(connection)
    request_connections = _DATABASE_REQUEST_CONNECTIONS.get()
    if request_connections is not None:
        request_connections.append(tracked)
    return tracked

def create_database():
    config = _database_config(include_database=False)
    database_name = os.environ["TIDB_DB_NAME"].strip()

    conn = mysql.connector.connect(**config)
    c = conn.cursor()
    try:
        c.execute(f"CREATE DATABASE IF NOT EXISTS `{database_name}`")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def initialize_database():
    """Verify the configured database is reachable; schema changes are migrated explicitly."""
    conn = connect_db()
    conn.close()

def load_substitution_cache(absence_date, day, conn=None):
    """Load the substitution cache, optionally on a caller-owned connection."""
    owns_connection = conn is None
    if owns_connection:
        conn = connect_db()
    c = conn.cursor()

    try:
        cache = {}

        c.execute("SELECT id, name, subject FROM teachers")
        teacher_rows = c.fetchall()
        cache["teacher_ids"] = [row[0] for row in teacher_rows]
        cache["teacher_names"] = {row[0]: row[1] for row in teacher_rows}
        cache["teacher_subjects"] = {row[0]: row[2] for row in teacher_rows}

        c.execute("""
            SELECT
                teacher_id,
                period1, period2, period3, period4, period5,
                period6, period7, period8, period9
            FROM timetable
            WHERE day=%s
        """, (day,))

        cache["timetables"] = {}
        cache["free_periods"] = {}
        cache["working_periods"] = {}

        for row in c.fetchall():
            teacher_id = row[0]
            periods = list(row[1:])
            cache["timetables"][teacher_id] = periods
            cache["free_periods"][teacher_id] = periods.count("Free")
            cache["working_periods"][teacher_id] = [p != "Free" for p in periods]

        c.execute("SELECT teacher_id, class_name FROM teacher_classes")
        cache["teacher_classes"] = {}
        for teacher_id, class_name in c.fetchall():
            cache["teacher_classes"].setdefault(teacher_id, set()).add(class_name)

        c.execute("SELECT teacher_id FROM absences WHERE date=%s", (absence_date,))
        cache["absent_teachers"] = {row[0] for row in c.fetchall()}

        c.execute(f"""
            SELECT s.substitute_teacher_id, s.period
            FROM substitutions s
            WHERE s.substitute_teacher_id IS NOT NULL
              AND EXISTS (
                  SELECT 1
                  FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
                  JOIN absences a ON a.id = linked.absence_id
                  WHERE linked.substitution_id = s.id
                    AND a.date = %s
              )
        """, (absence_date,))

        cache["assigned_periods"] = {}
        cache["substitution_count"] = {}
        for teacher_id, period in c.fetchall():
            cache["assigned_periods"].setdefault(teacher_id, set()).add(period)
            cache["substitution_count"][teacher_id] = (
                cache["substitution_count"].get(teacher_id, 0) + 1
            )

        return cache
    finally:
        c.close()
        if owns_connection:
            conn.close()


def is_teacher_unavailable_on_day(
        teacher_name,
        day):

    if (
        teacher_name.strip().casefold()
        == "mr. gowtham"
        and
        day.strip().casefold()
        == "tuesday"
    ):
        return True

    return False

def update_teacher_full(
        teacher_id,
        name,
        subject,
        contact,
        classes,
        timetable):

    conn = connect_db()
    c = conn.cursor()

    try:

        # Update teacher information
        c.execute(
            """
            UPDATE teachers

            SET
                name=%s,
                subject=%s,
                contact=%s

            WHERE id=%s
            """,

            (
                name,
                subject,
                contact,
                teacher_id
            )
        )


        # Delete old capable classes
        c.execute(
            """
            DELETE FROM teacher_classes

            WHERE teacher_id=%s
            """,

            (teacher_id,)
        )


        # Insert new capable classes
        if classes:

            class_values = [

                (
                    teacher_id,
                    class_name
                )

                for class_name in classes
            ]

            c.executemany(
                """
                INSERT INTO teacher_classes(
                    teacher_id,
                    class_name
                )

                VALUES(%s, %s)
                """,

                class_values
            )


        # Update timetable
        timetable_values = []

        for row in timetable:

            day = row[0]

            periods = row[1:]

            timetable_values.append(
                (
                    periods[0],
                    periods[1],
                    periods[2],
                    periods[3],
                    periods[4],
                    periods[5],
                    periods[6],
                    periods[7],
                    periods[8],
                    teacher_id,
                    day
                )
            )


        c.executemany(
            """
            UPDATE timetable

            SET
                period1=%s,
                period2=%s,
                period3=%s,
                period4=%s,
                period5=%s,
                period6=%s,
                period7=%s,
                period8=%s,
                period9=%s

            WHERE teacher_id=%s

            AND day=%s
            """,

            timetable_values
        )


        # Save everything together
        conn.commit()


    except Exception:

        conn.rollback()

        raise


    finally:

        c.close()
        conn.close()

def has_three_consecutive_periods_cached(
        cache,
        teacher_id,
        period):

    working = cache["working_periods"][teacher_id][:]

    for assigned in cache["assigned_periods"].get(
            teacher_id,
            set()):

        working[assigned-1] = True

    working[period-1] = True

    count = 0

    for status in working:

        if status:

            count += 1

            if count > 3:

                return True

        else:

            count = 0

    return False

def can_teacher_handle_class(
        teacher_id,
        class_name):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT *

        FROM teacher_classes

        WHERE

        teacher_id = %s

        AND

        class_name = %s
        """,

        (
            teacher_id,
            class_name
        )
    )

    result = c.fetchone()

    conn.close()

    return result is not None

def update_teacher_classes(
        teacher_id,
        classes):

    conn = connect_db()
    c = conn.cursor()

    c.execute(

        """
        DELETE FROM teacher_classes
        WHERE teacher_id=%s
        """,

        (teacher_id,)
    )

    for class_name in classes:

        c.execute(

            """
            INSERT INTO teacher_classes(

            teacher_id,
            class_name

            )

            VALUES(%s,%s)
            """,

            (

                teacher_id,

                class_name

            )
        )

    conn.commit()

    conn.close()

def get_teacher_classes(
        teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT class_name
        FROM teacher_classes
        WHERE teacher_id=%s
        """,

        (teacher_id,)
    )

    classes = [

        row[0]

        for row in c.fetchall()

    ]

    conn.close()

    return classes

def get_all_classes():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT class_name
        FROM classes
        ORDER BY class_name
        """
    )

    classes = c.fetchall()

    conn.close()

    return classes

# ----------------------------------------------------------------
# PASSWORD HASHING
# New and changed passwords are stored as salted PBKDF2 hashes.
# Passwords saved before hashing existed (plain text) still work and are
# upgraded to a hash automatically after the next successful login.
# ----------------------------------------------------------------
_HASH_PREFIXES = ("pbkdf2:", "scrypt:")
_log = logging.getLogger(__name__)


def hash_password(password):
    return generate_password_hash(password, method="pbkdf2:sha256")


def verify_password(stored, supplied):
    """Return (is_valid, needs_upgrade).

    needs_upgrade is True when `stored` is a legacy plain-text value that
    matched; the caller should then re-save it as a hash.
    """
    if not stored or supplied is None:
        return False, False

    if str(stored).startswith(_HASH_PREFIXES):
        return check_password_hash(stored, supplied), False

    # Legacy plaintext rows are still supported during the migration window.
    # Run the same PBKDF2 cost as an unknown username before comparing them so
    # timing does not reveal whether a username has a legacy-format password.
    check_password_hash(_DUMMY_PASSWORD_HASH, supplied)
    legacy_ok = hmac.compare_digest(
        str(stored).encode("utf-8"),
        str(supplied).encode("utf-8")
    )
    return legacy_ok, legacy_ok


def validate_new_password(password):
    """Enforce the backend password policy for newly selected passwords."""
    if not isinstance(password, str):
        raise ValueError("Password must be text.")
    if len(password) > 1024:
        raise ValueError("Password must be 1024 characters or fewer.")
    if sum(not character.isspace() for character in password) < 10:
        raise ValueError("Password must contain at least 10 non-whitespace characters.")
    if password.strip().casefold() in {"teacher@123", "password", "password123", "1234567890"}:
        raise ValueError("Choose a password that is not a common or default password.")
    return password


# A fixed-cost dummy hash makes unknown usernames take a password-hash
# verification path too, reducing username-enumeration timing differences.
_DUMMY_PASSWORD_HASH = generate_password_hash(
    "alpha-invalid-user-dummy-password",
    method="pbkdf2:sha256",
)


def update_user_password(user_id, new_password, keep_session_token_hash=None):
    """Update a user's password and revoke their other mobile sessions."""
    validate_new_password(new_password)
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(
            "UPDATE users SET password=%s, session_version=COALESCE(session_version, 0)+1 WHERE id=%s",
            (hash_password(new_password), user_id),
        )
        if c.rowcount != 1:
            raise ValueError("The user account could not be found.")

        if keep_session_token_hash:
            c.execute(
                """
                UPDATE mobile_api_sessions
                SET revoked_at=UTC_TIMESTAMP()
                WHERE user_id=%s AND revoked_at IS NULL AND token_hash<>%s
                """,
                (user_id, keep_session_token_hash),
            )
        else:
            c.execute(
                """
                UPDATE mobile_api_sessions
                SET revoked_at=UTC_TIMESTAMP()
                WHERE user_id=%s AND revoked_at IS NULL
                """,
                (user_id,),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()

def add_teacher_classes(
        teacher_id,
        classes):

    conn = connect_db()
    c = conn.cursor()

    for class_name in classes:

        c.execute(
            """
            INSERT INTO teacher_classes(
                teacher_id,
                class_name
            )

            VALUES(
                %s,
                %s
            )
            """,

            (
                teacher_id,
                class_name
            )
        )

    conn.commit()
    conn.close()

def get_absences_by_date(date):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
        a.id,
        t.name,
        a.date,
        a.day

        FROM absences a

        JOIN teachers t

        ON a.teacher_id = t.id

        WHERE a.date=%s

        ORDER BY t.name
        """,

        (date,)
    )

    absences = c.fetchall()

    conn.close()

    return absences

def get_all_substitutions_report():
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                absence_info.absence_date,
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class,
                t.name
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers t
              ON s.substitute_teacher_id = t.id
            ORDER BY absence_info.absence_date DESC, s.period
        """)
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def get_all_absences_report():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT

        t.name,
        a.date,
        a.day

        FROM absences a

        JOIN teachers t

        ON a.teacher_id = t.id

        ORDER BY a.date DESC
        """
    )

    records = c.fetchall()

    conn.close()

    return records

def get_absences_report_by_date_range(start_date, end_date):
    """Return absence report rows within an inclusive date range.

    This is a read-only companion to get_all_absences_report(). Keeping the
    existing all-record helper unchanged preserves the all-absences export
    path while allowing date-range exports to use the absences.date index.
    """
    conn = connect_db()
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                t.name,
                a.date,
                a.day
            FROM absences AS a
            JOIN teachers AS t
              ON a.teacher_id = t.id
            WHERE a.date BETWEEN %s AND %s
            ORDER BY a.date DESC
            """,
            (start_date, end_date),
        )
        return cursor.fetchall()
    finally:
        if cursor is not None:
            try:
                cursor.close()
            finally:
                conn.close()
        else:
            conn.close()


def update_admin_password(new_password):
    validate_new_password(new_password)
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT id FROM users WHERE username='admin' LIMIT 1")
        row = c.fetchone()
        if row is None:
            raise ValueError("The administrator account could not be found.")
        admin_id = row[0]
        c.execute(
            "UPDATE users SET password=%s, session_version=COALESCE(session_version, 0)+1 WHERE id=%s",
            (hash_password(new_password), admin_id),
        )
        c.execute(
            """
            UPDATE mobile_api_sessions
            SET revoked_at=UTC_TIMESTAMP()
            WHERE user_id=%s AND revoked_at IS NULL
            """,
            (admin_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def update_staff_password(new_password):
    validate_new_password(new_password)
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(
            "UPDATE settings SET staff_password=%s WHERE id=1",
            (hash_password(new_password),),
        )
        if c.rowcount == 0:
            raise ValueError("The shared staff password setting could not be found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def get_staff_password():
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT staff_password FROM settings WHERE id=1")
        row = c.fetchone()
        return row[0] if row else None
    finally:
        c.close()
        conn.close()


def verify_staff_password(supplied):
    """True if `supplied` is the staff password (hashed or legacy plain text)."""
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT staff_password
            FROM settings
            WHERE id=1
            """
        )
        row = c.fetchone()
        if row is None:
            return False

        valid, needs_upgrade = verify_password(row[0], supplied)

        if valid and needs_upgrade:
            try:
                c.execute(
                    """
                    UPDATE settings
                    SET staff_password=%s
                    WHERE id=1
                    """,
                    (hash_password(supplied),)
                )
                conn.commit()
            except Exception:
                conn.rollback()
                _log.exception("Could not upgrade the staff password to a hash")

        return valid
    finally:
        conn.close()


def get_user_session_version(user_id):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT session_version FROM users WHERE id=%s", (user_id,))
        row = c.fetchone()
        return int(row[0]) if row is not None else None
    finally:
        c.close()
        conn.close()


def login_user(
        username,
        password):
    # Keep this central guard even when callers already validate request data.
    if not isinstance(username, str) or not username or len(username) > 150:
        return None
    if not isinstance(password, str) or not password or len(password) > 1024:
        return None
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT
            id,
            username,
            role,
            teacher_id,
            password,
            session_version
            FROM users
            WHERE
            username=%s
            """,
            (
                username,
            )
        )
        row = c.fetchone()

        if row is None:
            # Match the expensive password-verification path for existing users.
            check_password_hash(_DUMMY_PASSWORD_HASH, password or "")
            return None

        valid, needs_upgrade = verify_password(row[4], password)

        if not valid:
            return None

        if needs_upgrade:
            # Never let a failed upgrade (e.g. column not widened yet)
            # block a correct login.
            try:
                c.execute(
                    """
                    UPDATE users
                    SET password=%s
                    WHERE id=%s
                    """,
                    (hash_password(password), row[0])
                )
                conn.commit()
            except Exception:
                conn.rollback()
                _log.exception("Could not upgrade password hash for user id %s", row[0])

        # Preserve the public login_user tuple contract while exposing the
        # session version as the fifth field (never return the password hash).
        return (row[0], row[1], row[2], row[3], int(row[5] or 0))
    finally:
        conn.close()

def get_teacher_details(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
        name,
        subject

        FROM teachers

        WHERE id=%s
        """,

        (teacher_id,)
    )

    teacher = c.fetchone()

    conn.close()

    return teacher

def count_absent_teachers(date):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT COUNT(*)
        FROM absences
        WHERE date=%s
        """,

        (date,)
    )

    count = c.fetchone()[0]

    conn.close()

    return count

def search_absences(name="", date=""):

    conn = connect_db()
    c = conn.cursor()

    query = """
    SELECT

    a.id,
    t.name,
    a.date,
    a.day

    FROM absences a

    JOIN teachers t

    ON a.teacher_id = t.id

    WHERE 1=1
    """

    values = []

    if name:

        query += """
        AND t.name LIKE %s
        """

        values.append(
            "%" + name.lower() + "%"
        )

    if date:

        query += """
        AND a.date = %s
        """

        values.append(
            date
        )

    query += """
    ORDER BY a.date DESC
    """

    c.execute(
        query,
        tuple(values)
    )

    absences = c.fetchall()

    conn.close()

    return absences

def count_substitutions(date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT COUNT(*)
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            WHERE absence_info.absence_date = %s
        """, (date,))
        return c.fetchone()[0]
    finally:
        c.close()
        conn.close()


def count_absences_today(date):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT COUNT(*)

        FROM absences

        WHERE date=%s
        """,

        (date,)
    )

    count = c.fetchone()[0]

    conn.close()

    return count

def count_substitutions_today_dashboard(date):
    return count_substitutions(date)


def fetch_only_today_substitutions(today_date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                s.period,
                absence_info.absent_teacher_names,
                COALESCE(s.group_label, s.class_name) AS display_class,
                substitute_teacher.name,
                s.manual_substitute_name
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers substitute_teacher
              ON s.substitute_teacher_id = substitute_teacher.id
            WHERE absence_info.absence_date = %s
            ORDER BY s.period, display_class
        """, (today_date,))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def count_unavailable_substitutions(date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT COUNT(*)
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            WHERE absence_info.absence_date = %s
              AND s.substitute_teacher_id IS NULL
              AND (s.manual_substitute_name IS NULL OR TRIM(s.manual_substitute_name) = '')
        """, (date,))
        return c.fetchone()[0]
    finally:
        c.close()
        conn.close()


def get_dashboard_stats(date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT COUNT(*) FROM teachers")
        total_teachers = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM absences WHERE date=%s", (date,))
        absences_today = c.fetchone()[0]

        c.execute(f"""
            SELECT COUNT(*)
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            WHERE absence_info.absence_date = %s
        """, (date,))
        substitutions_today = c.fetchone()[0]

        c.execute(f"""
            SELECT COUNT(*)
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            WHERE absence_info.absence_date = %s
              AND s.substitute_teacher_id IS NULL
              AND (s.manual_substitute_name IS NULL OR TRIM(s.manual_substitute_name) = '')
        """, (date,))
        unavailable_today = c.fetchone()[0]

        return {
            "total_teachers": total_teachers,
            "absences_today": absences_today,
            "substitutions_today": substitutions_today,
            "unavailable_today": unavailable_today,
        }
    finally:
        c.close()
        conn.close()


def search_teachers(name):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT *

        FROM teachers

        WHERE name LIKE %s
        """,

        (
            "%" + name + "%",
        )
    )

    teachers = c.fetchall()

    conn.close()

    return teachers

def fetch_substitutions_by_date(date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                absence_info.absence_date,
                absence_info.absence_day,
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class,
                t.name
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
            WHERE absence_info.absence_date = %s
            ORDER BY s.period
        """, (date,))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def count_teachers():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT COUNT(*)
        FROM teachers
        """
    )

    count = c.fetchone()[0]

    conn.close()

    return count

def get_today_substitutions(date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class,
                CASE
                    WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                        THEN s.manual_substitute_name
                    WHEN t.name IS NOT NULL THEN t.name
                    ELSE 'Substitute Not Available'
                END AS substitute_name
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
            WHERE absence_info.absence_date = %s
            ORDER BY s.period, display_class
        """, (date,))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def get_my_absences(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT

        date,
        day

        FROM absences

        WHERE teacher_id=%s

        ORDER BY date DESC
        """,

        (teacher_id,)
    )

    absences = c.fetchall()

    conn.close()

    return absences

def get_my_substitutions(teacher_id):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                absence_info.absence_date,
                absence_info.absence_day,
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            WHERE s.substitute_teacher_id = %s
            ORDER BY absence_info.absence_date DESC, s.period
        """, (teacher_id,))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def get_teacher_full_timetable(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT

        day,
        period1,
        period2,
        period3,
        period4,
        period5,
        period6,
        period7,
        period8,
        period9

        FROM timetable

        WHERE teacher_id=%s
        """,

        (teacher_id,)
    )

    timetable = c.fetchall()

    conn.close()

    return timetable

def count_free_periods(
        teacher_id,
        day):

    timetable = get_teacher_timetable_for_day(
        teacher_id,
        day
    )

    count = 0

    for period in timetable:

        if period == "Free":

            count += 1

    return count


def has_three_consecutive_periods(teacher_id, day, period, date):
    timetable = get_teacher_timetable_for_day(teacher_id, day)
    if not timetable:
        return False

    working = [value != "Free" for value in timetable]

    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT s.period
            FROM substitutions s
            WHERE s.substitute_teacher_id = %s
              AND EXISTS (
                  SELECT 1
                  FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
                  JOIN absences a ON a.id = linked.absence_id
                  WHERE linked.substitution_id = s.id
                    AND a.date = %s
              )
        """, (teacher_id, date))
        assigned_periods = c.fetchall()
    finally:
        c.close()
        conn.close()

    for (assigned_period,) in assigned_periods:
        working[assigned_period - 1] = True

    working[period - 1] = True
    consecutive = 0
    for status in working:
        consecutive = consecutive + 1 if status else 0
        if consecutive > 3:
            return True
    return False


def count_substitutions_today(teacher_id, absence_date):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT COUNT(*)
            FROM substitutions s
            WHERE s.substitute_teacher_id = %s
              AND EXISTS (
                  SELECT 1
                  FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
                  JOIN absences a ON a.id = linked.absence_id
                  WHERE linked.substitution_id = s.id
                    AND a.date = %s
              )
        """, (teacher_id, absence_date))
        return c.fetchone()[0]
    finally:
        c.close()
        conn.close()


def is_teacher_absent(
        teacher_id,
        absence_date):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT id

        FROM absences

        WHERE
        teacher_id=%s
        AND
        date=%s
        """,

        (
            teacher_id,
            absence_date
        )
    )

    absence = c.fetchone()

    conn.close()

    return absence is not None

def get_teacher_timetable_for_day(
        teacher_id,
        day):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
        period1,
        period2,
        period3,
        period4,
        period5,
        period6,
        period7,
        period8,
        period9

        FROM timetable

        WHERE teacher_id=%s
        AND day=%s
        """,

        (
            teacher_id,
            day
        )
    )

    timetable = c.fetchone()

    conn.close()

    return timetable

def insert_substitutions_batch(substitutions):
    """Insert each substitution once and associate all relevant absences."""
    if not substitutions:
        return

    conn = connect_db()
    c = conn.cursor()
    try:
        for item in substitutions:
            absence_ids = item.get("absence_ids") or []
            if not absence_ids and item.get("absence_id") is not None:
                absence_ids = [item["absence_id"]]

            # Keep IDs unique and reject empty associations.
            absence_ids = list(dict.fromkeys(int(value) for value in absence_ids))
            if not absence_ids:
                raise ValueError("Every substitution must be linked to at least one absence.")

            c.execute("""
                INSERT INTO substitutions (
                    absence_id,
                    substitute_teacher_id,
                    period,
                    class_name,
                    manual_substitute_name,
                    group_label
                )
                VALUES (NULL, %s, %s, %s, %s, %s)
            """, (
                item.get("teacher_id"),
                item["period"],
                item["class_name"],
                item.get("manual_substitute_name"),
                item.get("group_label") or None,
            ))

            substitution_id = c.lastrowid
            c.executemany("""
                INSERT INTO substitution_absences (substitution_id, absence_id)
                VALUES (%s, %s)
            """, [(substitution_id, absence_id) for absence_id in absence_ids])

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def insert_substitution(
        absence_id=None,
        substitute_teacher_id=None,
        period=None,
        class_name=None,
        manual_substitute_name=None,
        group_label=None,
        absence_ids=None):
    """Insert a single substitution with one or more associated absences."""
    related_absence_ids = absence_ids or ([] if absence_id is None else [absence_id])
    related_absence_ids = list(dict.fromkeys(int(value) for value in related_absence_ids))
    if not related_absence_ids:
        raise ValueError("A substitution must be linked to at least one absence.")

    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("""
            INSERT INTO substitutions (
                absence_id, substitute_teacher_id, period,
                class_name, manual_substitute_name, group_label
            )
            VALUES (NULL, %s, %s, %s, %s, %s)
        """, (
            substitute_teacher_id,
            period,
            class_name,
            manual_substitute_name,
            group_label or None,
        ))
        substitution_id = c.lastrowid
        c.executemany("""
            INSERT INTO substitution_absences (substitution_id, absence_id)
            VALUES (%s, %s)
        """, [(substitution_id, linked_id) for linked_id in related_absence_ids])
        conn.commit()
        return substitution_id
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def is_teacher_already_assigned(teacher_id, absence_date, period):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT s.id
            FROM substitutions s
            WHERE s.substitute_teacher_id = %s
              AND s.period = %s
              AND EXISTS (
                  SELECT 1
                  FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
                  JOIN absences a ON a.id = linked.absence_id
                  WHERE linked.substitution_id = s.id
                    AND a.date = %s
              )
            LIMIT 1
        """, (teacher_id, period, absence_date))
        return c.fetchone() is not None
    finally:
        c.close()
        conn.close()

def update_substitution_teacher(substitution_id, teacher_id):
    """Update one current/upcoming substitution after validating availability.

    The actual date/day are resolved from the row's linked absences. The
    substitution being edited is excluded from the already-assigned check.
    Returns a status string for the Flask route.
    """
    try:
        substitution_id = int(substitution_id)
        teacher_id = int(teacher_id)
    except (TypeError, ValueError):
        return "invalid_input"

    if substitution_id <= 0 or teacher_id <= 0:
        return "invalid_input"

    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("""
            SELECT id, substitute_teacher_id, period
            FROM substitutions
            WHERE id=%s
            FOR UPDATE
        """, (substitution_id,))
        substitution = c.fetchone()
        if substitution is None:
            conn.rollback()
            return "not_found"

        current_teacher_id = substitution[1]
        period = substitution[2]
        if period is None or not 1 <= int(period) <= 9:
            conn.rollback()
            return "invalid_period"

        c.execute(f"""
            SELECT MIN(a.date), MIN(a.day),
                   COUNT(DISTINCT a.date), COUNT(DISTINCT a.day)
            FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
            JOIN absences a ON a.id = linked.absence_id
            WHERE linked.substitution_id = %s
        """, (substitution_id,))
        date_row = c.fetchone()
        if not date_row or date_row[0] is None or date_row[1] is None:
            conn.rollback()
            return "no_linked_absence"

        absence_date, absence_day, date_count, day_count = date_row
        if date_count != 1 or day_count != 1:
            conn.rollback()
            return "inconsistent_absence_dates"

        # Do not allow the Today's page's date search to edit historical rows.
        c.execute("SELECT (%s < CURDATE())", (absence_date,))
        if c.fetchone()[0]:
            conn.rollback()
            return "past_substitution"

        c.execute("SELECT name FROM teachers WHERE id=%s FOR UPDATE", (teacher_id,))
        teacher_row = c.fetchone()
        if teacher_row is None:
            conn.rollback()
            return "teacher_not_found"
        teacher_name = teacher_row[0] or ""

        # A no-op should not fail because the currently assigned teacher is
        # already associated with this very substitution.
        if current_teacher_id is not None and int(current_teacher_id) == teacher_id:
            conn.rollback()
            return "unchanged"

        if is_teacher_unavailable_on_day(teacher_name, absence_day or ""):
            conn.rollback()
            return "special_unavailable"

        c.execute("""
            SELECT id
            FROM absences
            WHERE teacher_id=%s AND date=%s
            LIMIT 1
            FOR UPDATE
        """, (teacher_id, absence_date))
        if c.fetchone() is not None:
            conn.rollback()
            return "teacher_absent"

        # Dynamic identifier is safe because period was constrained to 1..9.
        period_column = f"period{int(period)}"
        c.execute(f"""
            SELECT {period_column}
            FROM timetable
            WHERE teacher_id=%s AND day=%s
            FOR UPDATE
        """, (teacher_id, absence_day))
        timetable_row = c.fetchone()
        if timetable_row is None or (timetable_row[0] or "").strip().casefold() != "free":
            conn.rollback()
            return "teacher_busy"

        # Exclude this row; another assignment for the same teacher/date/period
        # must block the save. FOR UPDATE makes this a current locking read.
        c.execute(f"""
            SELECT s.id
            FROM substitutions s
            WHERE s.period = %s
              AND s.id <> %s
              AND (
                  s.substitute_teacher_id = %s
                  OR (
                      s.substitute_teacher_id IS NULL
                      AND s.manual_substitute_name IS NOT NULL
                      AND LOWER(TRIM(s.manual_substitute_name)) = LOWER(TRIM(%s))
                  )
              )
              AND EXISTS (
                  SELECT 1
                  FROM ({_SUBSTITUTION_ABSENCE_MAP_SQL}) AS linked
                  JOIN absences a ON a.id = linked.absence_id
                  WHERE linked.substitution_id = s.id
                    AND a.date = %s
              )
            LIMIT 1
            FOR UPDATE
        """, (period, substitution_id, teacher_id, teacher_name, absence_date))
        if c.fetchone() is not None:
            conn.rollback()
            return "already_assigned"

        c.execute("""
            UPDATE substitutions
            SET substitute_teacher_id=%s,
                manual_substitute_name=NULL
            WHERE id=%s
        """, (teacher_id, substitution_id))
        conn.commit()
        return "updated"
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def is_teacher_free(
        teacher_id,
        day,
        period):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        f"""
        SELECT period{int(period)}
        FROM timetable

        WHERE teacher_id=%s
        AND day=%s
        """,

        (
            teacher_id,
            day
        )
    )

    value = c.fetchone()

    conn.close()

    return (
        value is not None
        and
        value[0] == "Free"
    )

def absence_exists(teacher_id, date, conn=None):
    """Return whether an absence exists, optionally using a caller-owned connection."""
    owns_connection = conn is None
    if owns_connection:
        conn = connect_db()

    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT id

            FROM absences

            WHERE teacher_id=%s
            AND date=%s
            """,
            (
                teacher_id,
                date
            )
        )

        absence = c.fetchone()
        return absence is not None
    finally:
        c.close()
        if owns_connection:
            conn.close()


def search_today_substitutions_with_absent_teacher(teacher_name="", date=""):
    conn = connect_db()
    c = conn.cursor()
    query = f"""
        SELECT
            absence_info.absence_date,
            absence_info.absence_day,
            absence_info.absent_teacher_names,
            s.period,
            COALESCE(s.group_label, s.class_name) AS display_class,
            CASE
                WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                    THEN s.manual_substitute_name
                WHEN substitute_teacher.name IS NOT NULL
                    THEN substitute_teacher.name
                ELSE 'Substitute Not Available'
            END AS substitute_name,
            s.id AS substitution_id,
            s.substitute_teacher_id,
            CASE WHEN absence_info.absence_date >= CURDATE() THEN 1 ELSE 0 END AS edit_allowed
        FROM substitutions s
        JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
          ON absence_info.substitution_id = s.id
        LEFT JOIN teachers AS substitute_teacher
          ON s.substitute_teacher_id = substitute_teacher.id
        WHERE 1=1
    """
    values = []
    if teacher_name:
        query += """
            AND LOWER(COALESCE(s.manual_substitute_name, substitute_teacher.name, '')) LIKE %s
        """
        values.append("%" + teacher_name.lower() + "%")
    if date:
        query += " AND absence_info.absence_date = %s"
        values.append(date)
    query += " ORDER BY absence_info.absence_date DESC, s.period ASC, display_class ASC"

    try:
        c.execute(query, tuple(values))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def get_teacher_id(name, conn=None):
    """Look up a teacher ID, optionally using a caller-owned connection."""
    owns_connection = conn is None
    if owns_connection:
        conn = connect_db()

    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT id
            FROM teachers
            WHERE name=%s
            """,
            (name,)
        )

        teacher = c.fetchone()
        if teacher is None:
            return None
        return teacher[0]
    finally:
        c.close()
        if owns_connection:
            conn.close()


def delete_absence(absence_id):
    conn = connect_db()
    c = conn.cursor()
    try:
        # Remove legacy one-to-one substitution records; new grouped records
        # have absence_id=NULL and are governed by substitution_absences.
        c.execute("DELETE FROM substitutions WHERE absence_id=%s", (absence_id,))

        # The FK cascades only the matching link row for grouped substitutions.
        c.execute("DELETE FROM absences WHERE id=%s", (absence_id,))

        # Remove grouped substitution parents that no longer have any absences.
        c.execute("""
            DELETE FROM substitutions
            WHERE absence_id IS NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM substitution_absences sa
                  WHERE sa.substitution_id = substitutions.id
              )
        """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def search_upcoming_absences(name="", date=""):

    conn = connect_db()
    c = conn.cursor()

    query = """
        SELECT
            a.id,
            t.name,
            a.date,
            a.day

        FROM absences a

        JOIN teachers t
        ON a.teacher_id = t.id

        WHERE a.date > CURDATE()
    """

    values = []

    if name:

        query += """
            AND LOWER(t.name) LIKE %s
        """

        values.append(
            "%" + name.lower() + "%"
        )

    if date:

        query += """
            AND a.date = %s
        """

        values.append(date)

    query += """
        ORDER BY
            a.date ASC,
            t.name ASC
    """

    c.execute(
        query,
        tuple(values)
    )

    absences = c.fetchall()

    c.close()
    conn.close()

    return absences

def fetch_upcoming_absences():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
            a.id,
            t.name,
            a.date,
            a.day

        FROM absences a

        JOIN teachers t
        ON a.teacher_id = t.id

        WHERE a.date > CURDATE()

        ORDER BY
            a.date ASC,
            t.name ASC
        """
    )

    absences = c.fetchall()

    c.close()
    conn.close()

    return absences

def search_previous_absences(
        name="",
        date=""):

    conn = connect_db()
    c = conn.cursor()

    query = """
        SELECT
            a.id,
            t.name,
            a.date,
            a.day

        FROM absences a

        JOIN teachers t
        ON a.teacher_id = t.id

        WHERE a.date < CURDATE()
    """

    values = []

    if name:

        query += """
            AND LOWER(t.name) LIKE %s
        """

        values.append(
            "%" + name.lower() + "%"
        )

    if date:

        query += """
            AND a.date = %s
        """

        values.append(date)

    query += """
        ORDER BY a.date DESC
    """

    c.execute(
        query,
        tuple(values)
    )

    absences = c.fetchall()

    c.close()
    conn.close()

    return absences

def fetch_absences():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
        a.id,
        t.name,
        a.date,
        a.day

        FROM absences a

        JOIN teachers t

        ON a.teacher_id=t.id

        WHERE a.date < CURDATE()

        ORDER BY a.date DESC
        """
    )

    absences = c.fetchall()

    conn.close()

    return absences


def update_timetable(
        teacher_id,
        timetable):

    conn = connect_db()
    c = conn.cursor()

    for row in timetable:

        day = row[0]
        periods = row[1:]

        c.execute(
            """
            UPDATE timetable
            SET
            period1=%s,
            period2=%s,
            period3=%s,
            period4=%s,
            period5=%s,
            period6=%s,
            period7=%s,
            period8=%s,
            period9=%s
            WHERE teacher_id=%s
            AND day=%s
            """,

            (
                periods[0],
                periods[1],
                periods[2],
                periods[3],
                periods[4],
                periods[5],
                periods[6],
                periods[7],
                periods[8],
                teacher_id,
                day
            )
        )

    conn.commit()
    conn.close()

def update_teacher(teacher_id, name, subject, contact):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        UPDATE teachers
        SET name=%s,
            subject=%s,
            contact=%s
        WHERE id=%s
        """,

        (name, subject, contact, teacher_id)
    )

    conn.commit()
    conn.close()

def get_teacher(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT id,name,subject,contact
        FROM teachers
        WHERE id=%s
        """,

        (teacher_id,)
    )

    teacher = c.fetchone()

    conn.close()

    return teacher

def update_timetable_day(
        teacher_id,
        day,
        periods):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        UPDATE timetable
        SET
        period1=%s,
        period2=%s,
        period3=%s,
        period4=%s,
        period5=%s,
        period6=%s,
        period7=%s,
        period8=%s,
        period9=%s
        WHERE teacher_id=%s
        AND day=%s
        """,

        (
            periods[0],
            periods[1],
            periods[2],
            periods[3],
            periods[4],
            periods[5],
            periods[6],
            periods[7],
            periods[8],
            teacher_id,
            day
        )
    )

    conn.commit()
    conn.close()

def get_full_timetable(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT
        day,
        period1,
        period2,
        period3,
        period4,
        period5,
        period6,
        period7,
        period8,
        period9

        FROM timetable

        WHERE teacher_id=%s

        ORDER BY FIELD(
        day,
        'Monday',
        'Tuesday',
        'Wednesday',
        'Thursday',
        'Friday')
        """,

        (teacher_id,)
    )

    timetable = c.fetchall()

    conn.close()

    return timetable

def get_teacher_timetable(teacher_id):

    conn = connect_db()
    c = conn.cursor()

    c.execute("""
        SELECT
        day,
        period1,
        period2,
        period3,
        period4,
        period5,
        period6,
        period7,
        period8,
        period9
        FROM timetable
        WHERE teacher_id=%s
    """,(teacher_id,))

    timetable = c.fetchall()

    conn.close()

    return timetable

def delete_teacher(teacher_id):
    """Delete a teacher and revoke every account/device credential linked to them.

    Historical mobile notifications are intentionally retained.
    """
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT id FROM users WHERE teacher_id=%s", (teacher_id,))
        user_ids = [int(row[0]) for row in c.fetchall()]

        if user_ids:
            placeholders = ",".join(["%s"] * len(user_ids))
            params = tuple(user_ids)
            c.execute(
                f"""UPDATE mobile_api_sessions
                    SET revoked_at=UTC_TIMESTAMP()
                    WHERE user_id IN ({placeholders}) AND revoked_at IS NULL""",
                params,
            )
            c.execute(
                f"DELETE FROM mobile_push_devices WHERE user_id IN ({placeholders})",
                params,
            )
            c.execute(
                f"DELETE FROM mobile_substitution_drafts WHERE user_id IN ({placeholders})",
                params,
            )
            # Keep mobile_notifications as historical records, per the portal's
            # notification-retention requirement.
            c.execute(
                f"DELETE FROM users WHERE id IN ({placeholders})",
                params,
            )

        c.execute("DELETE FROM timetable WHERE teacher_id=%s", (teacher_id,))
        c.execute("DELETE FROM absences WHERE teacher_id=%s", (teacher_id,))
        c.execute("DELETE FROM substitutions WHERE substitute_teacher_id=%s", (teacher_id,))
        c.execute("""
            DELETE FROM substitutions
            WHERE absence_id IS NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM substitution_absences sa
                  WHERE sa.substitution_id = substitutions.id
              )
        """)
        c.execute("DELETE FROM teachers WHERE id=%s", (teacher_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()


def fetch_all_teachers():
    conn = connect_db()
    c = conn.cursor()

    c.execute("""
        SELECT id, name, subject, contact
        FROM teachers
    """)

    rows = c.fetchall()

    conn.close()

    return rows

def get_teacher_names():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT name
        FROM teachers
        ORDER BY name
        """
    )

    teachers = c.fetchall()

    conn.close()

    return teachers

def get_all_teacher_ids():

    conn = connect_db()
    c = conn.cursor()

    c.execute(
        """
        SELECT id
        FROM teachers
        """
    )

    teachers = c.fetchall()

    conn.close()

    return [
        teacher[0]
        for teacher in teachers
    ]

def search_substitutions(teacher_name="", date=""):
    conn = connect_db()
    c = conn.cursor()
    query = f"""
        SELECT
            absence_info.absence_date,
            absence_info.absence_day,
            s.period,
            COALESCE(s.group_label, s.class_name) AS display_class,
            CASE
                WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                    THEN s.manual_substitute_name
                WHEN t.name IS NOT NULL THEN t.name
                ELSE 'Substitute Not Available'
            END AS substitute_name
        FROM substitutions s
        JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
          ON absence_info.substitution_id = s.id
        LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
        WHERE 1=1
    """
    values = []
    if teacher_name:
        query += " AND LOWER(COALESCE(s.manual_substitute_name, t.name, '')) LIKE %s"
        values.append("%" + teacher_name.lower() + "%")
    if date:
        query += " AND absence_info.absence_date = %s"
        values.append(date)
    query += " ORDER BY absence_info.absence_date DESC, s.period"
    try:
        c.execute(query, tuple(values))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def record_absence(teacher_id, date, day, conn=None):
    """Insert an absence and return its ID; caller-owned connections stay open."""
    owns_connection = conn is None
    if owns_connection:
        conn = connect_db()

    c = conn.cursor()
    try:
        c.execute(
            """
            INSERT INTO absences(
            teacher_id,
            date,
            day)

            VALUES(%s,%s,%s)
            """,
            (
                teacher_id,
                date,
                day
            )
        )

        absence_id = c.lastrowid
        # Keep one commit per inserted absence, as in the original implementation.
        conn.commit()
        return absence_id
    finally:
        c.close()
        if owns_connection:
            conn.close()


def get_teacher_name(teacher_id, conn=None):
    """Return a teacher's name, optionally using a caller-owned connection.

    When conn is supplied, this function closes only its cursor and leaves the
    connection open for the caller. Existing callers need no changes.
    """
    owns_connection = conn is None
    if owns_connection:
        conn = connect_db()

    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT name
            FROM teachers
            WHERE id=%s
            """,
            (teacher_id,)
        )
        result = c.fetchone()
    finally:
        c.close()
        if owns_connection:
            conn.close()

    if result:
        return result[0]

    return None

def search_upcoming_substitutions(teacher_name="", date=""):
    conn = connect_db()
    c = conn.cursor()
    query = f"""
        SELECT
            absence_info.absence_date,
            absence_info.absence_day,
            s.period,
            COALESCE(s.group_label, s.class_name) AS display_class,
            CASE
                WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                    THEN s.manual_substitute_name
                WHEN t.name IS NOT NULL THEN t.name
                ELSE 'Substitute Not Available'
            END AS substitute_name,
            s.id AS substitution_id,
            s.substitute_teacher_id,
            1 AS edit_allowed
        FROM substitutions s
        JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
          ON absence_info.substitution_id = s.id
        LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
        WHERE absence_info.absence_date > CURDATE()
    """
    values = []
    if teacher_name:
        query += " AND LOWER(COALESCE(s.manual_substitute_name, t.name, '')) LIKE %s"
        values.append("%" + teacher_name.lower() + "%")
    if date:
        query += " AND absence_info.absence_date = %s"
        values.append(date)
    query += " ORDER BY absence_info.absence_date ASC, s.period"
    try:
        c.execute(query, tuple(values))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def fetch_upcoming_substitutions():
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                absence_info.absence_date,
                absence_info.absence_day,
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class,
                CASE
                    WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                        THEN s.manual_substitute_name
                    WHEN t.name IS NOT NULL THEN t.name
                    ELSE 'Substitute Not Available'
                END AS substitute_name,
            s.id AS substitution_id,
            s.substitute_teacher_id,
            1 AS edit_allowed
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
            WHERE absence_info.absence_date > CURDATE()
            ORDER BY absence_info.absence_date ASC, s.period
        """)
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def search_previous_substitutions(teacher_name="", date=""):
    conn = connect_db()
    c = conn.cursor()
    query = f"""
        SELECT
            absence_info.absence_date,
            absence_info.absence_day,
            s.period,
            COALESCE(s.group_label, s.class_name) AS display_class,
            CASE
                WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                    THEN s.manual_substitute_name
                WHEN t.name IS NOT NULL THEN t.name
                ELSE 'Substitute Not Available'
            END AS substitute_name
        FROM substitutions s
        JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
          ON absence_info.substitution_id = s.id
        LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
        WHERE absence_info.absence_date < CURDATE()
    """
    values = []
    if teacher_name:
        query += " AND LOWER(COALESCE(s.manual_substitute_name, t.name, '')) LIKE %s"
        values.append("%" + teacher_name.lower() + "%")
    if date:
        query += " AND absence_info.absence_date = %s"
        values.append(date)
    query += " ORDER BY absence_info.absence_date DESC, s.period"
    try:
        c.execute(query, tuple(values))
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def fetch_substitutions():
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute(f"""
            SELECT
                absence_info.absence_date,
                absence_info.absence_day,
                s.period,
                COALESCE(s.group_label, s.class_name) AS display_class,
                CASE
                    WHEN s.manual_substitute_name IS NOT NULL AND TRIM(s.manual_substitute_name) <> ''
                        THEN s.manual_substitute_name
                    WHEN t.name IS NOT NULL THEN t.name
                    ELSE 'Substitute Not Available'
                END AS substitute_name
            FROM substitutions s
            JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
              ON absence_info.substitution_id = s.id
            LEFT JOIN teachers t ON s.substitute_teacher_id = t.id
            WHERE absence_info.absence_date < CURDATE()
            ORDER BY absence_info.absence_date DESC, s.period
        """)
        return c.fetchall()
    finally:
        c.close()
        conn.close()


def add_teacher(
        name,
        subject,
        contact,
        timetable,
        classes):

    conn = connect_db()
    c = conn.cursor()

    try:

        # Check for existing teacher
        c.execute(
            """
            SELECT id
            FROM teachers
            WHERE LOWER(name) = LOWER(%s)
            """,
            (name,)
        )

        if c.fetchone():
            raise ValueError(
                f"Teacher '{name}' already exists in the system."
            )

        # Insert teacher
        c.execute(
            """
            INSERT INTO teachers(
                name,
                subject,
                contact
            )
            VALUES(%s, %s, %s)
            """,
            (
                name,
                subject,
                contact
            )
        )

        teacher_id = c.lastrowid

        # Create username
        username = name.lower().strip()

        prefixes = [
            "mr. ", "mr ",
            "mrs. ", "mrs ",
            "ms. ", "ms ",
            "miss ",
            "dr. ", "dr "
        ]

        for prefix in prefixes:

            if username.startswith(prefix):

                username = username[len(prefix):]

                break

        username = username.strip()

        # Check for existing username
        c.execute(
            """
            SELECT id
            FROM users
            WHERE LOWER(username) = LOWER(%s)
            """,
            (username,)
        )

        if c.fetchone():
            raise ValueError(
                f"Teacher '{name}' already exists in the system."
            )

        initial_password = secrets.token_urlsafe(12)
        password = hash_password(initial_password)
        role = "teacher"

        # Create user account
        c.execute(
            """
            INSERT INTO users(
                username,
                password,
                role,
                teacher_id
            )
            VALUES(%s, %s, %s, %s)
            """,
            (
                username,
                password,
                role,
                teacher_id
            )
        )

        # Insert timetable
        for row in timetable:

            day = row[0]
            periods = row[1:]

            c.execute(
                """
                INSERT INTO timetable(
                    teacher_id,
                    day,
                    period1,
                    period2,
                    period3,
                    period4,
                    period5,
                    period6,
                    period7,
                    period8,
                    period9
                )
                VALUES(
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                )
                """,
                (
                    teacher_id,
                    day,
                    periods[0],
                    periods[1],
                    periods[2],
                    periods[3],
                    periods[4],
                    periods[5],
                    periods[6],
                    periods[7],
                    periods[8]
                )
            )

        # Insert teacher classes
        for class_name in classes:

            c.execute(
                """
                INSERT INTO teacher_classes(
                    teacher_id,
                    class_name
                )
                VALUES(%s, %s)
                """,
                (
                    teacher_id,
                    class_name
                )
            )

        conn.commit()
        return username, initial_password

    except Exception as e:

        conn.rollback()
        raise e

    finally:

        conn.close()

def get_manual_free_teachers(
        cache,
        period,
        absent_teacher_id,
        day):

    free_teachers = []

    teacher_ids = cache["teacher_ids"]

    for teacher_id in teacher_ids:

        # Don't show the teacher
        # who is absent
        if teacher_id == absent_teacher_id:
            continue

        # Don't show teachers
        # absent on this date
        if teacher_id in cache["absent_teachers"]:
            continue

        # Get teacher name
        teacher_name = cache[
            "teacher_names"
        ].get(
            teacher_id,
            "Unknown Teacher"
        )

        # Special availability rule:
        # Mr. Gowtham is unavailable
        # for substitutions on Tuesday
        if is_teacher_unavailable_on_day(
                teacher_name,
                day):

            continue

        # Get teacher timetable
        teacher_timetable = cache[
            "timetables"
        ].get(teacher_id)

        # Safety check
        if teacher_timetable is None:
            continue

        # Teacher must be free
        # during this period
        if teacher_timetable[
                period - 1
        ] != "Free":

            continue

        # Teacher must not already
        # have a substitution
        # during this period
        if period in cache[
                "assigned_periods"
        ].get(
                teacher_id,
                set()
        ):

            continue

        free_teachers.append(
            (
                teacher_id,
                teacher_name
            )
        )

    # Alphabetical order
    free_teachers.sort(
        key=lambda teacher:
        teacher[1].lower()
    )

    return free_teachers

def get_grade_from_class(class_name):

    if not class_name:
        return None

    class_name = class_name.strip()

    # Examples:
    # X       -> X
    # X-A     -> X
    # X-A+B   -> X
    # XII-C+D -> XII

    if "-" in class_name:

        return class_name.split(
            "-",
            1
        )[0].strip()

    return class_name

def get_all_sections_for_grade(
        grade,
        teacher_classes):

    sections = set()

    grade_prefix = grade + "-"

    # teacher_classes structure:
    #
    # {
    #     teacher_id: {"X-A", "X-B"},
    #     teacher_id: {"XI-C"}
    # }

    for classes in teacher_classes.values():

        for class_name in classes:

            if class_name.startswith(
                    grade_prefix):

                # Only collect actual
                # individual sections.
                #
                # X-A   -> Yes
                # X-A+B -> No

                section_part = class_name.split(
                    "-",
                    1
                )[1]

                if "+" not in section_part:

                    sections.add(
                        class_name
                    )

    return sorted(sections)

def get_substitution_classes(
        class_name,
        is_language_teacher,
        teacher_classes):

    grade = get_grade_from_class(
        class_name
    )


    # LANGUAGE TEACHER
    #
    # X
    # X-A+B
    #
    # Both remain ONE substitution

    if is_language_teacher:

        return [
            {
                "class_name": class_name,
                "grade": grade,
                "language_substitution": True
            }
        ]


    # NON-LANGUAGE TEACHER


    # Case 1:
    #
    # X-A+B
    #
    # Becomes:
    #
    # X-A
    # X-B

    if "-" in class_name:

        grade_part, section_part = (
            class_name.split(
                "-",
                1
            )
        )

        sections = section_part.split("+")

        substitution_classes = []

        for section in sections:

            substitution_classes.append(
                {
                    "class_name":
                        grade_part
                        + "-"
                        + section.strip(),

                    "grade":
                        grade,

                    "language_substitution":
                        False
                }
            )

        return substitution_classes


    # Case 2:
    #
    # Plain X
    #
    # Find every section:
    #
    # X-A
    # X-B
    # X-C
    # X-D

    all_sections = get_all_sections_for_grade(
        grade,
        teacher_classes
    )

    substitution_classes = []

    for section in all_sections:

        substitution_classes.append(
            {
                "class_name": section,
                "grade": grade,
                "language_substitution": False
            }
        )

    return substitution_classes

def is_teacher_eligible_for_class(
        teacher_id,
        substitution_class,
        teacher_classes):

    capable_classes = teacher_classes.get(
        teacher_id,
        set()
    )


    # NORMAL SUBSTITUTION
    #
    # Exact section matching

    if not substitution_class[
            "language_substitution"
    ]:

        return (
            substitution_class["class_name"]
            in
            capable_classes
        )


    # LANGUAGE SUBSTITUTION
    #
    # Candidate can teach ANY section
    # belonging to the same grade

    required_grade = substitution_class[
        "grade"
    ]


    for capable_class in capable_classes:

        capable_grade = get_grade_from_class(
            capable_class
        )

        if capable_grade == required_grade:

            return True


    return False

_TIMETABLE_CLASS_RE = re.compile(
    r"^(?P<grade>PRE\s*KG|LKG|UKG|XII|XI|IX|VIII|VII|VI|V|IV|III|II|X|I)"
    r"-(?P<section>[A-D](?:\+[A-D])?)(?:-(?P<label>.+))?$",
    re.IGNORECASE,
)


def _class_group_type(label):
    if not label:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "-", label.casefold()).strip("-")
    if normalized in {"math", "maths", "mathematics"}:
        return "MATHS"
    if normalized in {"bio", "biology"}:
        return "BIO"
    if "lab" in normalized and (normalized.startswith("phy") or "physics" in normalized):
        return "PHYSICS_LAB"
    if "lab" in normalized and (normalized.startswith("chem") or "chemistry" in normalized):
        return "CHEMISTRY_LAB"
    if "lab" in normalized and (normalized.startswith("cs") or "computer-science" in normalized):
        return "CS_LAB"
    if normalized in {"cs", "computer-science"}:
        return "CS"
    return None


def _expand_timetable_class_entry(original_class_name, is_language_teacher, teacher_classes):
    """Return class requirements with eligibility section separated from display label."""
    if is_language_teacher:
        return [{
            "class_name": original_class_name,
            "group_label": None,
            "group_type": None,
            "grade": get_grade_from_class(original_class_name),
            "language_substitution": True,
        }]

    match = _TIMETABLE_CLASS_RE.match(original_class_name.strip())
    if match:
        grade = match.group("grade").upper().replace("  ", " ")
        sections = match.group("section").upper().split("+")
        label = match.group("label")
        expanded = []
        for section in sections:
            base_class = f"{grade}-{section}"
            display_label = f"{base_class}-{label}" if label else None
            expanded.append({
                "class_name": base_class,
                "group_label": display_label,
                "group_type": _class_group_type(label),
                "grade": grade,
                "language_substitution": False,
            })
        return expanded

    # Preserve the existing split/grade expansion rules for all other entries.
    expanded = get_substitution_classes(
        original_class_name,
        False,
        teacher_classes,
    )
    return [{
        "class_name": item["class_name"],
        "group_label": None,
        "group_type": None,
        "grade": item["grade"],
        "language_substitution": item["language_substitution"],
    } for item in expanded]


def _merge_requirement_records(records, group_label):
    ordered_records = sorted(records, key=lambda record: record["input_order"])
    absence_ids = list(dict.fromkeys(
        absence_id
        for record in ordered_records
        for absence_id in record["absence_ids"]
    ))
    absent_teacher_names = list(dict.fromkeys(
        name
        for record in ordered_records
        for name in record["absent_teacher_names"]
    ))
    return {
        "absence_id": absence_ids[0],
        "absence_ids": absence_ids,
        "period": ordered_records[0]["period"],
        "class_name": ordered_records[0]["class_name"],
        "group_label": group_label,
        "absent_teacher_names": absent_teacher_names,
        "absent_teacher": " + ".join(absent_teacher_names),
        "language_substitution": False,
        "input_order": min(record["input_order"] for record in ordered_records),
    }


def _build_grouped_substitution_requirements(absence_rows, cache):
    """Build substitution requirements and merge only timetable-defined pairs.

    Grouping is based on the same base section and period, never on teacher
    names or teacher IDs:
      - XI-A / XII-A: Maths + Biology
      - XI-A / XII-A: CS + Biology
      - XI-B / XII-B: CS + Maths
      - Physics + Chemistry labs: existing same-section/same-period rule
      - Shared CS Lab entries: existing same-section/same-period rule
    """
    raw_requirements = []
    input_order = 0

    for absence_id, absent_teacher_id, _absence_date, day in absence_rows:
        timetable = cache["timetables"].get(absent_teacher_id)
        if timetable is None:
            continue

        absent_teacher_name = cache["teacher_names"].get(absent_teacher_id, "Unknown Teacher")
        subject = (cache["teacher_subjects"].get(absent_teacher_id) or "").strip().casefold()
        is_language_teacher = subject == "language"

        for period, original_class_name in enumerate(timetable, start=1):
            if not original_class_name or original_class_name.strip().casefold() == "free":
                continue

            expanded = _expand_timetable_class_entry(
                original_class_name,
                is_language_teacher,
                cache["teacher_classes"],
            )
            for item in expanded:
                raw_requirements.append({
                    "absence_id": absence_id,
                    "absence_ids": [absence_id],
                    "period": period,
                    "class_name": item["class_name"],
                    "group_label": item["group_label"],
                    "group_type": item["group_type"],
                    "grade": item["grade"],
                    "language_substitution": item["language_substitution"],
                    "absent_teacher_names": [absent_teacher_name],
                    "absent_teacher": absent_teacher_name,
                    "input_order": input_order,
                })
                input_order += 1

    maths_bio_sections = {"XI-A", "XII-A"}
    cs_bio_sections = {"XI-A", "XII-A"}
    cs_maths_sections = {"XI-B", "XII-B"}

    maths_bio_buckets = {}
    cs_bio_buckets = {}
    cs_maths_buckets = {}
    physics_chemistry_lab_buckets = {}
    cs_lab_buckets = {}
    independent = []

    for requirement in raw_requirements:
        group_type = requirement["group_type"]
        period = requirement["period"]
        base_class = requirement["class_name"]
        bucket_key = (base_class, period)

        if group_type == "MATHS" and base_class in maths_bio_sections:
            maths_bio_buckets.setdefault(bucket_key, []).append(requirement)
        elif group_type == "BIO" and base_class in maths_bio_sections:
            maths_bio_buckets.setdefault(bucket_key, []).append(requirement)
            cs_bio_buckets.setdefault(bucket_key, []).append(requirement)
        elif group_type == "CS" and base_class in cs_bio_sections:
            cs_bio_buckets.setdefault(bucket_key, []).append(requirement)
        elif group_type in {"CS", "MATHS"} and base_class in cs_maths_sections:
            cs_maths_buckets.setdefault(bucket_key, []).append(requirement)
        elif group_type in {"PHYSICS_LAB", "CHEMISTRY_LAB"}:
            physics_chemistry_lab_buckets.setdefault(bucket_key, []).append(requirement)
        elif group_type == "CS_LAB":
            cs_lab_buckets.setdefault(bucket_key, []).append(requirement)
        else:
            independent.append(requirement)

    consumed_record_ids = set()

    # XI-A and XII-A: preserve the existing Maths + Biology pairing first.
    # A Biology requirement is consumed only once, preventing it from being
    # assigned to two grouped requirements in the same section and period.
    for (base_class, period), records in maths_bio_buckets.items():
        categories = {record["group_type"] for record in records}
        if {"MATHS", "BIO"}.issubset(categories):
            independent.append(_merge_requirement_records(
                records,
                f"{base_class}-Maths+Bio",
            ))
            consumed_record_ids.update(id(record) for record in records)
        else:
            # Defer Biology so that it can still pair with CS when Maths is
            # not also an absent requirement at this section and period.
            independent.extend(
                record for record in records
                if record["group_type"] == "MATHS"
            )

    # XI-A and XII-A: keep the previously implemented CS + Biology rule.
    # This runs after Maths + Biology and uses only unconsumed records.
    for (base_class, period), records in cs_bio_buckets.items():
        remaining_records = [
            record for record in records
            if id(record) not in consumed_record_ids
        ]
        categories = {record["group_type"] for record in remaining_records}
        if {"CS", "BIO"}.issubset(categories):
            independent.append(_merge_requirement_records(
                remaining_records,
                f"{base_class}-CS+Bio",
            ))
            consumed_record_ids.update(id(record) for record in remaining_records)
        else:
            independent.extend(remaining_records)

    # XI-B and XII-B: add CS + Maths, grouped by section and period only.
    for (base_class, period), records in cs_maths_buckets.items():
        categories = {record["group_type"] for record in records}
        if {"CS", "MATHS"}.issubset(categories):
            independent.append(_merge_requirement_records(
                records,
                f"{base_class}-CS+Maths",
            ))
        else:
            independent.extend(records)

    # Physics + Chemistry Lab pairing is unchanged.
    for (base_class, period), records in physics_chemistry_lab_buckets.items():
        categories = {record["group_type"] for record in records}
        if {"PHYSICS_LAB", "CHEMISTRY_LAB"}.issubset(categories):
            independent.append(_merge_requirement_records(
                records,
                f"{base_class}-Physics+Chemistry Lab",
            ))
        else:
            independent.extend(records)

    # Shared CS Lab entries remain one requirement when one or both
    # jointly assigned teachers are absent.
    for (base_class, period), records in cs_lab_buckets.items():
        independent.append(_merge_requirement_records(records, f"{base_class}-CS Lab"))

    independent.sort(key=lambda item: (item["period"], item["input_order"], item["class_name"]))
    return independent


def generate_substitution_candidates(absence_ids, conn=None):
    total_start = time.perf_counter()

    normalization_start = time.perf_counter()
    normalized_absence_ids = list(dict.fromkeys(int(value) for value in (absence_ids or [])))
    normalization_seconds = time.perf_counter() - normalization_start
    if not normalized_absence_ids:
        print(
            "[SUBSTITUTION_ENGINE] input_normalization=%.4fs | no_absence_ids=True | total=%.4fs"
            % (normalization_seconds, time.perf_counter() - total_start),
            flush=True,
        )
        return []

    absence_fetch_start = time.perf_counter()
    absence_fetch_queries_before = _active_database_query_count()
    owns_absence_connection = conn is None
    absence_connection = connect_db() if owns_absence_connection else conn
    c = absence_connection.cursor()
    try:
        placeholders = ",".join(["%s"] * len(normalized_absence_ids))
        c.execute(f"""
            SELECT id, teacher_id, date, day
            FROM absences
            WHERE id IN ({placeholders})
        """, tuple(normalized_absence_ids))
        fetched_rows = c.fetchall()
    finally:
        c.close()
        if owns_absence_connection:
            absence_connection.close()

    absence_fetch_seconds = time.perf_counter() - absence_fetch_start
    absence_fetch_queries = _active_database_query_count() - absence_fetch_queries_before
    rows_by_id = {row[0]: row for row in fetched_rows}
    absence_rows = [rows_by_id[absence_id] for absence_id in normalized_absence_ids if absence_id in rows_by_id]
    if not absence_rows:
        print(
            "[SUBSTITUTION_ENGINE] input_normalization=%.4fs | absence_fetch=%.4fs (%d SQL) | no_matching_absences=True | total=%.4fs"
            % (normalization_seconds, absence_fetch_seconds, absence_fetch_queries, time.perf_counter() - total_start),
            flush=True,
        )
        return []

    # The recording form normally submits one date. Group by date/day as a
    # safeguard if the function is later reused with mixed-date IDs.
    date_groups = {}
    for row in absence_rows:
        date_groups.setdefault((row[2], row[3]), []).append(row)

    suggestions = []
    cache_loading_seconds = 0.0
    cache_loading_queries = 0
    requirement_build_seconds = 0.0
    candidate_evaluation_seconds = 0.0
    for (absence_date, day), grouped_rows in date_groups.items():
        cache_start = time.perf_counter()
        cache_queries_before = _active_database_query_count()
        cache = (
            load_substitution_cache(absence_date, day, conn=conn)
            if conn is not None
            else load_substitution_cache(absence_date, day)
        )
        cache_elapsed = time.perf_counter() - cache_start
        cache_queries = _active_database_query_count() - cache_queries_before
        cache_loading_seconds += cache_elapsed
        cache_loading_queries += cache_queries
        print(
            "[SUBSTITUTION_ENGINE] load_substitution_cache=%.4fs (%d SQL)"
            % (cache_elapsed, cache_queries),
            flush=True,
        )

        requirement_start = time.perf_counter()
        requirements = _build_grouped_substitution_requirements(grouped_rows, cache)
        requirement_build_seconds += time.perf_counter() - requirement_start
        teacher_ids = cache["teacher_ids"]
        representative_absent_teacher_id = grouped_rows[0][1]

        candidate_phase_start = time.perf_counter()
        for requirement in requirements:
            period = requirement["period"]
            substitution_class = {
                "class_name": requirement["class_name"],
                "grade": requirement["grade"] if "grade" in requirement else get_grade_from_class(requirement["class_name"]),
                "language_substitution": requirement["language_substitution"],
            }
            candidates = []

            for teacher_id in teacher_ids:
                # All absentees for this date are excluded, not just the
                # teacher(s) associated with this particular requirement.
                if teacher_id in cache["absent_teachers"]:
                    continue

                teacher_name = cache["teacher_names"].get(teacher_id, "Unknown Teacher")
                if is_teacher_unavailable_on_day(teacher_name, day):
                    continue

                if not is_teacher_eligible_for_class(
                    teacher_id,
                    substitution_class,
                    cache["teacher_classes"],
                ):
                    continue

                teacher_timetable = cache["timetables"].get(teacher_id)
                if teacher_timetable is None or teacher_timetable[period - 1] != "Free":
                    continue

                if period in cache["assigned_periods"].get(teacher_id, set()):
                    continue

                substitutions_today = cache["substitution_count"].get(teacher_id, 0)
                daily_limit_warning = substitutions_today >= MAX_SUBSTITUTIONS_PER_DAY
                free_periods = cache["free_periods"].get(teacher_id, 0)
                continuous_warning = has_three_consecutive_periods_cached(cache, teacher_id, period)
                score = free_periods - substitutions_today

                candidates.append((
                    teacher_id,
                    teacher_name,
                    score,
                    continuous_warning,
                    daily_limit_warning,
                ))

            # Preserve the original scoring and ordering exactly.
            candidates.sort(key=lambda item: (item[3], item[4], -item[2]))

            free_teachers = get_manual_free_teachers(
                cache,
                period,
                representative_absent_teacher_id,
                day,
            )

            suggestion = {
                "absence_id": requirement["absence_ids"][0],
                "absence_ids": requirement["absence_ids"],
                "period": period,
                "class_name": requirement["class_name"],
                "group_label": requirement.get("group_label"),
                "absent_teacher": requirement["absent_teacher"],
                "absent_teacher_names": requirement["absent_teacher_names"],
                "teachers": candidates,
                "free_teachers": free_teachers,
            }
            suggestions.append(suggestion)

        candidate_evaluation_seconds += time.perf_counter() - candidate_phase_start

    sort_start = time.perf_counter()
    suggestions.sort(key=lambda item: item["period"])
    sorting_seconds = time.perf_counter() - sort_start
    total_seconds = time.perf_counter() - total_start
    print(
        "[SUBSTITUTION_ENGINE] input_normalization=%.4fs | absence_fetch=%.4fs (%d SQL) | "
        "cache_loading=%.4fs (%d SQL) | requirement_build=%.4fs | candidate_evaluation=%.4fs | "
        "final_sort=%.4fs | total=%.4fs | suggestions=%d"
        % (
            normalization_seconds,
            absence_fetch_seconds,
            absence_fetch_queries,
            cache_loading_seconds,
            cache_loading_queries,
            requirement_build_seconds,
            candidate_evaluation_seconds,
            sorting_seconds,
            total_seconds,
            len(suggestions),
        ),
        flush=True,
    )
    return suggestions
