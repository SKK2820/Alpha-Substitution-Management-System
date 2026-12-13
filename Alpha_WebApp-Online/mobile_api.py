"""Mobile-only JSON API for Alpha Substitution Management System.

Stage 2 authentication and Stage 3 role-specific dashboard endpoints live here.
The existing browser-session routes and substitution engine are not modified.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
import os
from functools import wraps

from flask import Blueprint, g, jsonify, request, send_file

from database import connect_db, login_user


logger = logging.getLogger(__name__)
mobile_api = Blueprint("mobile_api", __name__, url_prefix="/api/mobile")

MOBILE_SESSION_DAYS = 7
DRAFT_HOURS = 8
MAX_USERNAME_LENGTH = 150
MAX_PASSWORD_LENGTH = 1024


def _json_error(code: str, message: str, status: int):
    response = jsonify({
        "success": False,
        "error": {"code": code, "message": message},
    })
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _json_success(data: dict, status: int = 200):
    response = jsonify({"success": True, "data": data})
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _date_text(value) -> str:
    """Serialize a MySQL date/datetime value without changing its calendar date."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def initialize_mobile_api() -> None:
    """Create the additive mobile session and substitution-draft tables.

    These tables have no foreign keys, so they do not depend on the exact
    integer width or storage-engine details of existing Alpha tables. No
    existing Alpha tables or records are altered.
    """
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS mobile_api_sessions (
                id BIGINT NOT NULL AUTO_INCREMENT,
                user_id BIGINT NOT NULL,
                token_hash CHAR(64) NOT NULL,
                created_at DATETIME NOT NULL,
                expires_at DATETIME NOT NULL,
                revoked_at DATETIME NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_mobile_api_sessions_token_hash (token_hash),
                KEY idx_mobile_api_sessions_user_id (user_id),
                KEY idx_mobile_api_sessions_expires_at (expires_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS mobile_substitution_drafts (
                token_hash CHAR(64) NOT NULL,
                user_id BIGINT NOT NULL,
                absence_ids LONGTEXT NOT NULL,
                suggestions_json LONGTEXT NOT NULL,
                preview_json LONGTEXT NULL,
                status VARCHAR(24) NOT NULL DEFAULT 'suggestions',
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                expires_at DATETIME NOT NULL,
                PRIMARY KEY (token_hash),
                KEY idx_mobile_substitution_drafts_user_id (user_id),
                KEY idx_mobile_substitution_drafts_expires_at (expires_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _bearer_token() -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, separator, token = header.partition(" ")
    if not separator or scheme.casefold() != "bearer":
        return None
    token = token.strip()
    if not token or len(token) > 256:
        return None
    return token


def mobile_auth_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        token = _bearer_token()
        if token is None:
            return _json_error(
                "authentication_required",
                "A valid mobile access token is required.",
                401,
            )

        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        conn = None
        cursor = None
        try:
            conn = connect_db()
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT u.id, u.username, u.role, u.teacher_id
                FROM mobile_api_sessions AS s
                INNER JOIN users AS u ON u.id = s.user_id
                WHERE s.token_hash = %s
                  AND s.revoked_at IS NULL
                  AND s.expires_at > UTC_TIMESTAMP()
                LIMIT 1
                """,
                (token_hash,),
            )
            row = cursor.fetchone()
        except Exception:
            logger.exception("Mobile API session validation failed")
            return _json_error(
                "authentication_unavailable",
                "The authentication service is temporarily unavailable.",
                503,
            )
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()

        if row is None or row[2] not in ("admin", "teacher"):
            return _json_error(
                "invalid_or_expired_token",
                "Your session is invalid or has expired. Please sign in again.",
                401,
            )

        g.mobile_user = {
            "id": row[0],
            "username": row[1],
            "role": row[2],
            "teacher_id": row[3],
        }
        g.mobile_token_hash = token_hash
        return view(*args, **kwargs)

    return wrapped


@mobile_api.route("/login", methods=["POST"])
def mobile_login():
    if not request.is_json:
        return _json_error(
            "json_required", "Send the login details as JSON.", 415
        )

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _json_error("invalid_request", "Invalid login request.", 400)

    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return _json_error(
            "invalid_request", "Username and password are required.", 400
        )

    username = username.strip()
    if (
        not username
        or not password
        or len(username) > MAX_USERNAME_LENGTH
        or len(password) > MAX_PASSWORD_LENGTH
    ):
        return _json_error(
            "invalid_request", "Enter a valid username and password.", 400
        )

    from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
    try:
        if not check_auth_rate_limit("account-login", username, subject_limit=10, ip_limit=120):
            return _json_error(
                "too_many_attempts",
                "Too many unsuccessful sign-in attempts. Please try again in 15 minutes.",
                429,
            )
        # Reuse Alpha's existing password verification and legacy-hash upgrade.
        user = login_user(username, password)
    except RateLimitStoreUnavailable:
        logger.exception("Shared mobile login rate limiter unavailable")
        return _json_error("authentication_unavailable", "The authentication service is temporarily unavailable.", 503)
    except Exception:
        logger.exception("Mobile login failed because the user store was unavailable")
        return _json_error(
            "authentication_unavailable",
            "The authentication service is temporarily unavailable.",
            503,
        )

    if not user or len(user) < 4 or user[2] not in ("admin", "teacher"):
        return _json_error(
            "invalid_credentials", "Invalid username or password.", 401
        )

    user_id, stored_username, role, teacher_id = user[:4]
    if role == "teacher" and teacher_id is None:
        return _json_error(
            "account_not_configured",
            "This staff account is not linked to a teacher profile. Please contact the administrator.",
            403,
        )

    try:
        clear_auth_rate_limit("account-login", username, clear_ip=True)
    except RateLimitStoreUnavailable:
        logger.exception("Could not reset successful mobile login rate-limit counters")

    raw_token = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = now_utc + timedelta(days=MOBILE_SESSION_DAYS)

    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO mobile_api_sessions
                (user_id, token_hash, created_at, expires_at, revoked_at)
            VALUES (%s, %s, %s, %s, NULL)
            """,
            (user_id, token_hash, now_utc, expires_at),
        )
        conn.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        logger.exception("Could not create a mobile API session")
        return _json_error(
            "session_creation_failed",
            "Could not create your mobile session. Please try again.",
            503,
        )
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()

    return _json_success(
        {
            "accessToken": raw_token,
            "tokenType": "Bearer",
            "expiresAt": expires_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
            "user": {
                "id": user_id,
                "username": stored_username,
                "role": role,
                "teacherId": teacher_id,
            },
        }
    )


@mobile_api.route("/me", methods=["GET"])
@mobile_auth_required
def mobile_me():
    user = g.mobile_user
    return _json_success(
        {
            "user": {
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
                "teacherId": user["teacher_id"],
            }
        }
    )


@mobile_api.route("/push/register", methods=["POST"])
@mobile_auth_required
def mobile_register_push_device():
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send the push device details as JSON.", 415)
    push_token = payload.get("expoPushToken")
    platform = payload.get("platform", "android")
    device_name = payload.get("deviceName")
    from notifications import is_valid_expo_push_token
    if not is_valid_expo_push_token(push_token):
        return _json_error("invalid_push_token", "A valid Expo push token is required.", 400)
    if platform not in ("android", "ios"):
        return _json_error("invalid_platform", "The device platform is invalid.", 400)
    if device_name is not None and not isinstance(device_name, str):
        return _json_error("invalid_device_name", "The device name is invalid.", 400)
    try:
        from notifications import (
            register_push_device,
            PushDeviceLimitReached,
        )
    except Exception:
        logger.exception("Push notification registration support is unavailable")
        return _json_error(
            "push_registration_unavailable",
            "Push notifications could not be configured on this server.",
            503,
        )

    try:
        register_push_device(
            g.mobile_user["id"],
            g.mobile_token_hash,
            push_token,
            platform,
            (device_name or "")[:120],
        )
        return _json_success({"message": "Push notifications enabled for this device."})
    except PushDeviceLimitReached:
        return _json_error(
            "push_device_limit_reached",
            "This account already has the maximum of five active push devices.",
            409,
        )
    except ValueError:
        return _json_error("invalid_push_token", "The push device details are invalid.", 400)
    except Exception:
        logger.exception("Could not register push device for mobile user id %s", g.mobile_user["id"])
        return _json_error("push_registration_failed", "Could not enable push notifications on this device.", 503)


@mobile_api.route("/notifications", methods=["GET"])
@mobile_auth_required
def mobile_list_notifications():
    filter_value = (request.args.get("filter") or "all").strip().lower()
    if filter_value not in ("all", "unread", "read"):
        return _json_error("invalid_filter", "Choose all, unread, or read notifications.", 400)
    try:
        from notifications import list_notifications
        try:
            limit = int(request.args.get("limit", "100"))
        except (TypeError, ValueError):
            limit = 100
        return _json_success(list_notifications(g.mobile_user["id"], filter_value, limit))
    except Exception:
        logger.exception("Could not load notifications for mobile user id %s", g.mobile_user["id"])
        return _json_error("notifications_unavailable", "Could not load your notifications.", 503)


@mobile_api.route("/notifications/<int:notification_id>/read", methods=["POST"])
@mobile_auth_required
def mobile_mark_notification_read(notification_id: int):
    try:
        from notifications import mark_notification_read
        if not mark_notification_read(g.mobile_user["id"], notification_id):
            return _json_error("notification_not_found", "This notification could not be found.", 404)
        return _json_success({"message": "Notification marked as read."})
    except Exception:
        logger.exception("Could not mark notification %s as read for user id %s", notification_id, g.mobile_user["id"])
        return _json_error("notification_update_failed", "Could not update this notification.", 503)


@mobile_api.route("/notifications/read-all", methods=["POST"])
@mobile_auth_required
def mobile_mark_all_notifications_read():
    try:
        from notifications import mark_all_notifications_read
        count = mark_all_notifications_read(g.mobile_user["id"])
        return _json_success({"message": "All notifications marked as read.", "updatedCount": count})
    except Exception:
        logger.exception("Could not mark all notifications read for user id %s", g.mobile_user["id"])
        return _json_error("notification_update_failed", "Could not update your notifications.", 503)


@mobile_api.route("/dashboard", methods=["GET"])
@mobile_auth_required
def mobile_dashboard():
    """Return only the dashboard data allowed for the authenticated role.

    Dashboard statistics are sourced from Alpha's existing database helpers.
    This endpoint does not generate or modify substitution assignments.
    """
    user = g.mobile_user
    now = datetime.now()
    today_iso = now.strftime("%Y-%m-%d")
    display_date = now.strftime("%d %B %Y (%A)")

    try:
        if user["role"] == "admin":
            from database import get_dashboard_stats, get_today_substitutions

            stats = get_dashboard_stats(today_iso)
            today_rows = get_today_substitutions(today_iso)
            today_items = [
                {
                    "period": row[0],
                    "className": str(row[1] or "—"),
                    "substituteName": str(row[2] or "Substitute Not Available"),
                }
                for row in today_rows[:8]
            ]
            return _json_success(
                {
                    "role": "admin",
                    "today": today_iso,
                    "displayDate": display_date,
                    "username": user["username"],
                    "stats": {
                        "totalTeachers": int(stats["total_teachers"]),
                        "absencesToday": int(stats["absences_today"]),
                        "substitutionsToday": int(stats["substitutions_today"]),
                        "unavailableToday": int(stats["unavailable_today"]),
                    },
                    "todaySubstitutions": today_items,
                    "todaySubstitutionsTotal": len(today_rows),
                }
            )

        if user["role"] == "teacher":
            teacher_id = user.get("teacher_id")
            if teacher_id is None:
                return _json_error(
                    "account_not_configured",
                    "This staff account is not linked to a teacher profile. Please contact the administrator.",
                    403,
                )

            from database import get_teacher_details, get_my_absences, get_my_substitutions

            teacher = get_teacher_details(teacher_id)
            if not teacher:
                return _json_error(
                    "account_not_configured",
                    "Your teacher profile could not be found. Please contact the administrator.",
                    403,
                )

            substitution_rows = get_my_substitutions(teacher_id)
            absence_rows = get_my_absences(teacher_id)

            assignments = [
                {
                    "date": _date_text(row[0]),
                    "day": str(row[1] or ""),
                    "period": row[2],
                    "className": str(row[3] or "—"),
                }
                for row in substitution_rows
            ]
            absences = [
                {"date": _date_text(row[0]), "day": str(row[1] or "")}
                for row in absence_rows
            ]
            upcoming_assignments = [
                item for item in assignments if item["date"] >= today_iso
            ]
            today_assignments = [
                item for item in assignments if item["date"] == today_iso
            ]

            return _json_success(
                {
                    "role": "teacher",
                    "today": today_iso,
                    "displayDate": display_date,
                    "username": user["username"],
                    "teacher": {
                        "name": str(teacher[0] or user["username"]),
                        "subject": str(teacher[1] or "Not specified"),
                    },
                    "stats": {
                        "todaySubstitutions": len(today_assignments),
                        "upcomingSubstitutions": len(upcoming_assignments),
                        "totalSubstitutions": len(assignments),
                        "totalAbsences": len(absences),
                    },
                    "recentSubstitutions": assignments[:5],
                    "recentAbsences": absences[:5],
                }
            )

        return _json_error(
            "role_not_supported",
            "This account role is not supported by the mobile application.",
            403,
        )
    except Exception:
        logger.exception("Could not load the mobile dashboard for user id %s", user["id"])
        return _json_error(
            "dashboard_unavailable",
            "The dashboard could not be loaded. Please refresh and try again.",
            503,
        )


@mobile_api.route("/logout", methods=["POST"])
@mobile_auth_required
def mobile_logout():
    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE mobile_api_sessions
            SET revoked_at = UTC_TIMESTAMP()
            WHERE token_hash = %s AND revoked_at IS NULL
            """,
            (g.mobile_token_hash,),
        )
        cursor.execute("DELETE FROM mobile_push_devices WHERE session_token_hash=%s", (g.mobile_token_hash,))
        conn.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        logger.exception("Could not revoke a mobile API session")
        return _json_error(
            "logout_failed",
            "The server could not revoke this session. The app will still remove the local token.",
            503,
        )
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()

    return _json_success({"message": "Signed out successfully."})


@mobile_api.after_request
def prevent_mobile_api_caching(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


# ---------------------------------------------------------------------------
# Stage 4 — Admin workflow APIs
# These endpoints are an adapter around existing Alpha database functions.
# Candidate generation and batch finalization remain in database.py.
# ---------------------------------------------------------------------------


def mobile_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if getattr(g, "mobile_user", {}).get("role") != "admin":
            return _json_error(
                "admin_required",
                "Administrator access is required for this action.",
                403,
            )
        return view(*args, **kwargs)
    return wrapped


ADMIN_CLASSES = [
    "XII-A", "XII-B", "XI-A", "XI-B", "X-A", "X-B", "X-C",
    "IX-A", "IX-B", "IX-C", "VIII-A", "VIII-B", "VIII-C", "VIII-D",
    "VII-A", "VII-B", "VII-C", "VII-D", "VI-A", "VI-B", "VI-C", "VI-D",
    "V-A", "V-B", "V-C", "V-D", "IV-A", "IV-B", "IV-C", "IV-D",
    "III-A", "III-B", "III-C", "III-D", "II-A", "II-B", "II-C", "II-D",
    "I-A", "I-B", "I-C", "I-D", "UKG-A", "UKG-B", "UKG-C",
    "LKG-A", "LKG-B", "LKG-C", "Pre-KG",
]
ADMIN_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def _json_payload():
    if not request.is_json:
        return None
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else None


def _draft_key():
    return g.mobile_token_hash


@mobile_api.route("/internal/maintenance/cleanup", methods=["POST"])
def mobile_maintenance_cleanup():
    """Remove expired sessions, orphaned drafts, and stale push registrations.

    This endpoint is intended for an external scheduler. It deliberately uses
    a dedicated shared secret rather than a mobile bearer token, and fails
    closed when the secret has not been configured in the environment.
    """
    expected_secret = os.environ.get("ALPHA_CLEANUP_SECRET", "").strip()
    supplied_secret = request.headers.get("X-Alpha-Cleanup-Secret", "").strip()

    if not expected_secret:
        logger.error("Mobile maintenance cleanup is disabled: ALPHA_CLEANUP_SECRET is not configured")
        return _json_error(
            "maintenance_not_configured",
            "The maintenance endpoint is not configured.",
            503,
        )

    if not supplied_secret or not hmac.compare_digest(supplied_secret, expected_secret):
        return _json_error(
            "maintenance_authentication_required",
            "A valid maintenance secret is required.",
            403,
        )

    started = time.perf_counter()
    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()

        cursor.execute(
            """
            DELETE FROM mobile_api_sessions
            WHERE expires_at <= UTC_TIMESTAMP()
            """
        )
        deleted_sessions = max(int(cursor.rowcount or 0), 0)

        cursor.execute(
            """
            DELETE FROM mobile_substitution_drafts
            WHERE expires_at <= UTC_TIMESTAMP()
              AND (
                  status <> 'finalizing'
                  OR updated_at <= UTC_TIMESTAMP() - INTERVAL 60 MINUTE
              )
            """
        )
        deleted_drafts = max(int(cursor.rowcount or 0), 0)

        cursor.execute("""
            DELETE FROM auth_rate_limits
            WHERE updated_at <= UTC_TIMESTAMP() - INTERVAL 1 DAY
        """)
        deleted_rate_limits = max(int(cursor.rowcount or 0), 0)

        # Push-device orphan cleanup belongs here, not on every notification.
        # The session_token_hash and mobile_api_sessions.token_hash indexes
        # support this join; valid active registrations are retained.
        cursor.execute("""
            DELETE d FROM mobile_push_devices d
            LEFT JOIN mobile_api_sessions s
              ON s.token_hash = d.session_token_hash
            WHERE s.id IS NULL
               OR s.revoked_at IS NOT NULL
               OR s.expires_at <= UTC_TIMESTAMP()
        """)
        deleted_push_devices = max(int(cursor.rowcount or 0), 0)

        conn.commit()
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        print(
            "[ALPHA_CLEANUP] SUCCESS"
            " | sessions_deleted=%d | drafts_deleted=%d | rate_limit_buckets_deleted=%d"
            " | push_devices_deleted=%d | duration_ms=%.2f"
            % (deleted_sessions, deleted_drafts, deleted_rate_limits,
               deleted_push_devices, duration_ms),
            flush=True,
        )
        response = _json_success({
            "sessionsDeleted": deleted_sessions,
            "draftsDeleted": deleted_drafts,
            "rateLimitBucketsDeleted": deleted_rate_limits,
            "pushDevicesDeleted": deleted_push_devices,
            "durationMs": duration_ms,
        })
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                logger.exception("Mobile maintenance cleanup rollback failed")
        logger.exception("Mobile maintenance cleanup failed")
        return _json_error(
            "maintenance_cleanup_failed",
            "The maintenance cleanup could not be completed.",
            503,
        )
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.exception("Mobile maintenance cleanup cursor close failed")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.exception("Mobile maintenance cleanup connection close failed")


def _save_mobile_draft(absence_ids, suggestions):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires = now + timedelta(hours=DRAFT_HOURS)
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO mobile_substitution_drafts
                (token_hash, user_id, absence_ids, suggestions_json,
                 preview_json, status, created_at, updated_at, expires_at)
            VALUES (%s, %s, %s, %s, NULL, 'suggestions', %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                user_id=VALUES(user_id),
                absence_ids=VALUES(absence_ids),
                suggestions_json=VALUES(suggestions_json),
                preview_json=NULL,
                status='suggestions',
                created_at=VALUES(created_at),
                updated_at=VALUES(updated_at),
                expires_at=VALUES(expires_at)
            """,
            (
                _draft_key(),
                g.mobile_user["id"],
                json.dumps(absence_ids),
                json.dumps(suggestions, ensure_ascii=False),
                now,
                now,
                expires,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _load_mobile_draft():
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT absence_ids, suggestions_json, preview_json, status
            FROM mobile_substitution_drafts
            WHERE token_hash=%s AND user_id=%s AND expires_at > UTC_TIMESTAMP()
            LIMIT 1
            """,
            (_draft_key(), g.mobile_user["id"]),
        )
        row = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()
    if row is None:
        return None
    return {
        "absence_ids": json.loads(row[0]),
        "suggestions": json.loads(row[1]),
        "preview": json.loads(row[2]) if row[2] else None,
        "status": row[3],
    }


def _update_mobile_draft(preview, status):
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            UPDATE mobile_substitution_drafts
            SET preview_json=%s, status=%s, updated_at=UTC_TIMESTAMP()
            WHERE token_hash=%s AND user_id=%s AND expires_at > UTC_TIMESTAMP()
            """,
            (
                json.dumps(preview, ensure_ascii=False) if preview is not None else None,
                status,
                _draft_key(),
                g.mobile_user["id"],
            ),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _delete_mobile_draft():
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "DELETE FROM mobile_substitution_drafts WHERE token_hash=%s AND user_id=%s",
            (_draft_key(), g.mobile_user["id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _serialize_suggestion(item, index):
    teachers = item.get("teachers") or []
    free_teachers = item.get("free_teachers") or []
    return {
        "requirementId": index,
        "absenceId": item.get("absence_id"),
        "absenceIds": item.get("absence_ids") or [],
        "period": item.get("period"),
        "className": str(item.get("class_name") or ""),
        "groupLabel": item.get("group_label"),
        "absentTeacher": str(item.get("absent_teacher") or ""),
        "candidates": [
            {
                "teacherId": candidate[0],
                "name": str(candidate[1]),
                "score": candidate[2],
                "continuousWarning": bool(candidate[3]),
                "dailyLimitWarning": bool(candidate[4]),
                "recommended": candidate_index == 0,
            }
            for candidate_index, candidate in enumerate(teachers)
        ],
        "freeTeachers": [
            {"teacherId": teacher[0], "name": str(teacher[1])}
            for teacher in free_teachers
        ],
    }


@mobile_api.route("/admin/absences/suggestions", methods=["POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_record_absences_and_suggest():
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send the absence details as JSON.", 415)

    date_text = payload.get("date")
    teacher_ids = payload.get("teacherIds")
    if not isinstance(date_text, str):
        return _json_error("invalid_date", "Choose a valid absence date.", 400)
    try:
        absence_date = datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError:
        return _json_error("invalid_date", "Use the date format YYYY-MM-DD.", 400)
    if not isinstance(teacher_ids, list) or not teacher_ids:
        return _json_error("teachers_required", "Select at least one absent teacher.", 400)

    normalized_ids = []
    for value in teacher_ids:
        if isinstance(value, bool):
            return _json_error("invalid_teacher", "One of the selected teachers is invalid.", 400)
        try:
            teacher_id = int(value)
        except (TypeError, ValueError):
            return _json_error("invalid_teacher", "One of the selected teachers is invalid.", 400)
        if teacher_id not in normalized_ids:
            normalized_ids.append(teacher_id)
    if len(normalized_ids) > 100:
        return _json_error("too_many_teachers", "Select no more than 100 teachers at once.", 400)

    try:
        from database import (
            absence_exists,
            fetch_all_teachers,
            generate_substitution_candidates,
            record_absence,
        )

        teacher_rows = fetch_all_teachers()
        teacher_map = {int(row[0]): str(row[1]) for row in teacher_rows}
        invalid_ids = [value for value in normalized_ids if value not in teacher_map]
        if invalid_ids:
            return _json_error("teacher_not_found", "Refresh the teacher list and try again.", 409)

        day = absence_date.strftime("%A")
        created_ids = []
        created_names = []
        duplicate_names = []
        # Match the existing optimized web route: one caller-owned connection
        # is reused for all duplicate checks and absence inserts in this POST.
        absence_conn = connect_db()
        try:
            for teacher_id in normalized_ids:
                if absence_exists(teacher_id, date_text, conn=absence_conn):
                    duplicate_names.append(teacher_map[teacher_id])
                    continue
                absence_id = record_absence(teacher_id, date_text, day, conn=absence_conn)
                created_ids.append(int(absence_id))
                created_names.append({"teacherId": teacher_id, "name": teacher_map[teacher_id]})
        finally:
            absence_conn.close()

        # Each Alpha record_absence() call commits before this post-commit hook.
        from notifications import notify_absence_created, safe_notification_call
        for absence_id, created in zip(created_ids, created_names):
            safe_notification_call(notify_absence_created, created["teacherId"], absence_id,
                                   date_text, day, g.mobile_user["id"], created["name"])

        if not created_ids:
            return _json_success({
                "date": date_text,
                "day": day,
                "createdAbsences": [],
                "duplicateTeachers": duplicate_names,
                "suggestions": [],
                "message": "All selected teachers were already marked absent on this date.",
            })

        # Match the optimized web Suggestions route: pass one caller-owned
        # connection through Alpha's unchanged candidate-generation engine.
        suggestion_conn = connect_db()
        try:
            suggestions = generate_substitution_candidates(created_ids, conn=suggestion_conn)
        finally:
            suggestion_conn.close()
        stored_suggestions = []
        for item in suggestions:
            stored_suggestions.append({
                "absence_id": item.get("absence_id"),
                "absence_ids": item.get("absence_ids") or [],
                "period": item.get("period"),
                "class_name": item.get("class_name"),
                "group_label": item.get("group_label"),
                "absent_teacher": item.get("absent_teacher"),
                "teachers": item.get("teachers") or [],
                "free_teachers": item.get("free_teachers") or [],
            })
        _save_mobile_draft(created_ids, stored_suggestions)
        return _json_success({
            "date": date_text,
            "day": day,
            "createdAbsences": created_names,
            "duplicateTeachers": duplicate_names,
            "suggestions": [
                _serialize_suggestion(item, index)
                for index, item in enumerate(stored_suggestions)
            ],
            "requirementCount": len(stored_suggestions),
        })
    except Exception:
        logger.exception("Mobile absence and suggestion workflow failed for user id %s", g.mobile_user["id"])
        return _json_error(
            "suggestion_generation_failed",
            "Absences may have been recorded, but Alpha could not generate suggestions. Check the backend log before retrying.",
            503,
        )


@mobile_api.route("/admin/substitutions/preview", methods=["POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_preview_substitutions():
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send substitution selections as JSON.", 415)
    selections = payload.get("selections")
    if not isinstance(selections, list):
        return _json_error("invalid_selections", "The substitution selections are missing.", 400)

    preview_conn = None
    try:
        draft = _load_mobile_draft()
        if draft is None or draft["status"] not in ("suggestions", "previewed"):
            return _json_error("draft_expired", "Your substitution draft has expired. Record the absences again.", 409)

        suggestions = draft["suggestions"]
        pending_ids = {int(value) for value in draft["absence_ids"]}
        if len(selections) != len(suggestions):
            return _json_error("incomplete_selections", "Choose a substitute for every requirement before previewing.", 400)

        selection_map = {}
        for selection in selections:
            if not isinstance(selection, dict):
                return _json_error("invalid_selection", "One of the selections is invalid.", 400)
            try:
                requirement_id = int(selection.get("requirementId"))
            except (TypeError, ValueError):
                return _json_error("invalid_selection", "One of the selections is invalid.", 400)
            if requirement_id in selection_map:
                return _json_error("duplicate_selection", "A substitution requirement was selected more than once.", 400)
            selection_map[requirement_id] = selection

        assigned_substitutes = set()
        preview_data = []
        for index, requirement in enumerate(suggestions):
            selection = selection_map.get(index)
            if selection is None:
                return _json_error("incomplete_selections", "Choose a substitute for every requirement before previewing.", 400)

            absence_ids = [int(value) for value in (requirement.get("absence_ids") or [])]
            if not absence_ids or not set(absence_ids).issubset(pending_ids):
                return _json_error("invalid_absence_association", "An absence association does not match this recording session.", 409)
            period = int(requirement.get("period"))
            class_name = str(requirement.get("class_name") or "").strip()
            if not class_name:
                return _json_error("invalid_requirement", "A substitution requirement is missing its class.", 409)

            selection_type = selection.get("selectionType")
            teacher_id = None
            manual_substitute_name = None
            duplicate_key = None
            teacher_name = "Substitute Not Available"

            if selection_type == "teacher":
                try:
                    selected_id = int(selection.get("teacherId"))
                except (TypeError, ValueError):
                    return _json_error("invalid_substitute", "Select a valid suggested substitute.", 400)
                eligible_ids = {int(candidate[0]) for candidate in (requirement.get("teachers") or [])}
                if selected_id not in eligible_ids:
                    return _json_error("substitute_not_in_suggestions", "The selected substitute is not in Alpha's generated candidate list. Regenerate suggestions.", 409)
                from database import get_teacher_name
                if preview_conn is None:
                    preview_conn = connect_db()
                teacher_name = get_teacher_name(selected_id, conn=preview_conn)
                if not teacher_name:
                    return _json_error("substitute_not_found", "The selected substitute no longer exists.", 409)
                teacher_id = selected_id
                duplicate_key = (str(teacher_name).strip().casefold(), period)
            elif selection_type == "manual":
                entered = selection.get("manualName", "")
                if not isinstance(entered, str):
                    return _json_error("invalid_manual_name", "Enter a valid manual substitute name.", 400)
                manual_substitute_name = entered.strip()[:150] or None
                if manual_substitute_name:
                    teacher_name = manual_substitute_name + " (Manual Entry)"
                    duplicate_key = (manual_substitute_name.casefold(), period)
            elif selection_type == "none":
                pass
            else:
                return _json_error("invalid_selection_type", "Choose a suggested substitute, manual entry, or not available.", 400)

            if duplicate_key is not None:
                if duplicate_key in assigned_substitutes:
                    warning_name = manual_substitute_name or teacher_name
                    return _json_error(
                        "duplicate_substitute",
                        f"{warning_name} is already assigned to another class during Period {period}. Please select a different substitute.",
                        409,
                    )
                assigned_substitutes.add(duplicate_key)

            preview_data.append({
                "absence_id": absence_ids[0],
                "absence_ids": absence_ids,
                "period": period,
                "class_name": class_name,
                "group_label": requirement.get("group_label") or None,
                "teacher_id": teacher_id,
                "teacher_name": teacher_name,
                "manual_substitute_name": manual_substitute_name,
                "absent_teacher": str(requirement.get("absent_teacher") or ""),
            })

        _update_mobile_draft(preview_data, "previewed")
        return _json_success({
            "substitutions": [
                {
                    "requirementId": index,
                    "period": item["period"],
                    "absentTeacher": item["absent_teacher"],
                    "className": item["group_label"] or item["class_name"],
                    "baseClassName": item["class_name"],
                    "groupLabel": item["group_label"],
                    "teacherName": item["teacher_name"],
                    "teacherId": item["teacher_id"],
                    "manualSubstituteName": item["manual_substitute_name"],
                    "absenceIds": item["absence_ids"],
                }
                for index, item in enumerate(preview_data)
            ],
            "requirementCount": len(preview_data),
            "unassignedCount": sum(1 for item in preview_data if item["teacher_name"] == "Substitute Not Available"),
        })
    except Exception:
        logger.exception("Mobile substitution preview failed for user id %s", g.mobile_user["id"])
        return _json_error("preview_failed", "Could not prepare the substitution preview. Please try again.", 503)
    finally:
        if preview_conn is not None:
            try:
                preview_conn.close()
            except Exception:
                logger.exception("Failed to close mobile preview DB connection")


@mobile_api.route("/admin/substitutions/finalize", methods=["POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_finalize_substitutions():
    conn = None
    cursor = None
    try:
        # Atomically claim the draft so a double tap/retry cannot normally
        # finalize the same preview twice.
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE mobile_substitution_drafts
            SET status='finalizing', updated_at=UTC_TIMESTAMP()
            WHERE token_hash=%s AND user_id=%s AND status='previewed'
              AND expires_at > UTC_TIMESTAMP()
            """,
            (_draft_key(), g.mobile_user["id"]),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return _json_error("preview_required", "Prepare a substitution preview before finalizing.", 409)
        cursor.execute(
            """
            SELECT preview_json FROM mobile_substitution_drafts
            WHERE token_hash=%s AND user_id=%s LIMIT 1
            """,
            (_draft_key(), g.mobile_user["id"]),
        )
        row = cursor.fetchone()
        if row is None or not row[0]:
            conn.rollback()
            return _json_error("preview_required", "The substitution preview is missing. Please preview again.", 409)
        preview_data = json.loads(row[0])
        conn.commit()
        cursor.close()
        cursor = None
        conn.close()
        conn = None

        from database import insert_substitutions_batch
        # IMPORTANT: use Alpha's unchanged batch insertion helper.
        insert_substitutions_batch(preview_data)
        from notifications import notify_substitutions_finalized, safe_notification_call
        safe_notification_call(notify_substitutions_finalized, preview_data, g.mobile_user["id"])
        _delete_mobile_draft()
        return _json_success({
            "message": "Substitution timetable finalized successfully.",
            "finalizedCount": len(preview_data),
            "unassignedCount": sum(1 for item in preview_data if item.get("teacher_name") == "Substitute Not Available"),
        })
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.exception("Mobile substitution finalization failed for user id %s", g.mobile_user["id"])
        # Restore the draft so the administrator can retry after resolving the error.
        try:
            conn2 = connect_db()
            cursor2 = conn2.cursor()
            cursor2.execute(
                """
                UPDATE mobile_substitution_drafts
                SET status='previewed', updated_at=UTC_TIMESTAMP()
                WHERE token_hash=%s AND user_id=%s AND status='finalizing'
                """,
                (_draft_key(), g.mobile_user["id"]),
            )
            conn2.commit()
            cursor2.close()
            conn2.close()
        except Exception:
            logger.exception("Could not restore mobile substitution draft after failure")
        return _json_error("finalize_failed", "Alpha could not finalize the substitutions. Check the backend log before retrying.", 503)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None:
            conn.close()


@mobile_api.route("/admin/teachers", methods=["GET", "POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_teachers():
    try:
        from database import add_teacher, count_teachers, fetch_all_teachers
        if request.method == "GET":
            rows = fetch_all_teachers()
            return _json_success({
                "teachers": [
                    {"id": int(row[0]), "name": str(row[1]), "subject": str(row[2] or ""), "contact": str(row[3] or "")}
                    for row in rows
                ],
                "classes": ADMIN_CLASSES,
                "totalTeachers": int(count_teachers()),
            })
        payload = _json_payload()
        if payload is None:
            return _json_error("json_required", "Send teacher details as JSON.", 415)
        name = str(payload.get("name") or "").strip()
        subject = str(payload.get("subject") or "").strip()
        contact = str(payload.get("contact") or "").strip()
        classes = payload.get("classes", [])
        timetable = payload.get("timetable")
        if not name or not subject:
            return _json_error("teacher_details_required", "Teacher name and subject are required.", 400)
        parsed_timetable = _validate_mobile_timetable(timetable)
        if parsed_timetable is None:
            return _json_error("invalid_timetable", "Enter all five weekdays with nine periods each.", 400)
        if not isinstance(classes, list) or any(not isinstance(value, str) or value not in ADMIN_CLASSES for value in classes):
            return _json_error("invalid_classes", "One or more selected classes are invalid.", 400)
        initial_username, initial_password = add_teacher(
            name, subject, contact, parsed_timetable, list(dict.fromkeys(classes))
        )
        from notifications import notify_account_created_by_name, safe_notification_call
        safe_notification_call(notify_account_created_by_name, name)
        return _json_success({
            "message": "Teacher added successfully.",
            "initialUsername": initial_username,
            "initialPassword": initial_password,
        }, 201)
    except ValueError as error:
        return _json_error("teacher_validation_failed", str(error), 409)
    except Exception:
        logger.exception("Mobile admin teacher operation failed")
        return _json_error("teacher_operation_failed", "Could not complete the teacher operation. Check the backend log.", 503)


def _validate_mobile_timetable(value):
    if not isinstance(value, list) or len(value) != len(ADMIN_DAYS):
        return None
    by_day = {}
    for row in value:
        if not isinstance(row, dict) or row.get("day") not in ADMIN_DAYS:
            return None
        periods = row.get("periods")
        if not isinstance(periods, list) or len(periods) != 9:
            return None
        if any(not isinstance(period, str) or len(period) > 80 for period in periods):
            return None
        by_day[row["day"]] = [period.strip() for period in periods]
    if set(by_day) != set(ADMIN_DAYS):
        return None
    return [[day] + by_day[day] for day in ADMIN_DAYS]


def _teacher_username_from_name(name):
    username = name.lower().strip()
    for prefix in ("mr. ", "mr ", "mrs. ", "mrs ", "ms. ", "ms ", "miss ", "dr. ", "dr "):
        if username.startswith(prefix):
            username = username[len(prefix):]
            break
    return username.strip()


@mobile_api.route("/admin/teachers/<int:teacher_id>", methods=["GET", "POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_teacher_detail(teacher_id):
    try:
        from database import get_teacher, get_full_timetable, get_teacher_classes, update_teacher_full
        if request.method == "GET":
            teacher = get_teacher(teacher_id)
            if not teacher:
                return _json_error("teacher_not_found", "Teacher not found.", 404)
            timetable = get_full_timetable(teacher_id)
            classes = get_teacher_classes(teacher_id)
            return _json_success({
                "teacher": {"id": int(teacher[0]), "name": str(teacher[1]), "subject": str(teacher[2] or ""), "contact": str(teacher[3] or "")},
                "classes": classes,
                "classOptions": ADMIN_CLASSES,
                "timetable": [
                    {"day": str(row[0]), "periods": [str(value or "") for value in row[1:10]]}
                    for row in timetable
                ],
            })
        payload = _json_payload()
        if payload is None:
            return _json_error("json_required", "Send teacher changes as JSON.", 415)
        name = str(payload.get("name") or "").strip()
        subject = str(payload.get("subject") or "").strip()
        contact = str(payload.get("contact") or "").strip()
        classes = payload.get("classes", [])
        timetable = _validate_mobile_timetable(payload.get("timetable"))
        if not name or not subject:
            return _json_error("teacher_details_required", "Teacher name and subject are required.", 400)
        if timetable is None:
            return _json_error("invalid_timetable", "Enter all five weekdays with nine periods each.", 400)
        if not isinstance(classes, list) or any(not isinstance(value, str) or value not in ADMIN_CLASSES for value in classes):
            return _json_error("invalid_classes", "One or more selected classes are invalid.", 400)
        existing_teacher = get_teacher(teacher_id)
        if not existing_teacher:
            return _json_error("teacher_not_found", "Teacher not found.", 404)
        from database import get_full_timetable, get_teacher_classes
        try:
            old_timetable = get_full_timetable(teacher_id)
            old_classes = get_teacher_classes(teacher_id)
        except Exception:
            logger.exception("Could not snapshot teacher timetable before saving; continuing with the existing update operation")
            old_timetable, old_classes = None, None
        normalized_classes = list(dict.fromkeys(classes))
        update_teacher_full(teacher_id, name, subject, contact, normalized_classes, timetable)
        from notifications import notify_timetable_changes, safe_notification_call
        safe_notification_call(notify_timetable_changes, teacher_id, name, old_timetable, timetable,
                               old_classes, normalized_classes, g.mobile_user["id"])
        return _json_success({"message": "Teacher details and timetable updated successfully."})
    except Exception:
        logger.exception("Mobile teacher update failed for teacher id %s", teacher_id)
        return _json_error("teacher_update_failed", "Could not update this teacher. Check the backend log.", 503)


@mobile_api.route("/admin/absences", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_absences():
    try:
        from database import get_absences_by_date, search_absences
        name = (request.args.get("name") or "").strip()
        date_text = (request.args.get("date") or "").strip()
        if date_text:
            try:
                datetime.strptime(date_text, "%Y-%m-%d")
            except ValueError:
                return _json_error("invalid_date", "Use the date format YYYY-MM-DD.", 400)
        if name or date_text:
            rows = search_absences(name=name, date=date_text)
        else:
            rows = get_absences_by_date(datetime.now().strftime("%Y-%m-%d"))
        return _json_success({
            "absences": [
                {"id": int(row[0]), "teacherName": str(row[1]), "date": _date_text(row[2]), "day": str(row[3] or "")}
                for row in rows
            ],
            "searchName": name,
            "searchDate": date_text,
        })
    except Exception:
        logger.exception("Mobile absence list failed")
        return _json_error("absences_unavailable", "Could not load absence records.", 503)


@mobile_api.route("/admin/absences/<int:absence_id>", methods=["DELETE"])
@mobile_auth_required
@mobile_admin_required
def mobile_delete_admin_absence(absence_id: int):
    """Delete an absence through Alpha's existing cascade-aware helper.

    The helper removes legacy one-to-one substitution rows, lets the existing
    substitution_absences relationship remove the matching grouped links, and
    removes grouped substitution parents only when no absence links remain.
    Any mobile draft for this login is invalidated first so it cannot later
    finalize assignments against a deleted absence.
    """
    check_conn = None
    cursor = None
    try:
        check_conn = connect_db()
        cursor = check_conn.cursor()
        from notifications import get_absence_notification_context
        try:
            absence_context = get_absence_notification_context(absence_id)
        except Exception:
            logger.exception("Could not snapshot absence %s before deletion; continuing with Alpha's existing delete helper", absence_id)
            absence_context = None
        cursor.execute("SELECT id FROM absences WHERE id=%s LIMIT 1", (absence_id,))
        exists = cursor.fetchone()
        cursor.close()
        cursor = None
        check_conn.close()
        check_conn = None

        if exists is None:
            return _json_error("absence_not_found", "This absence record no longer exists. Refresh the list and try again.", 404)

        # A draft may contain this absence (or other IDs from the same workflow).
        # Discard it before deletion so stale suggestions cannot be finalized.
        _delete_mobile_draft()

        from database import delete_absence
        delete_absence(absence_id)
        from notifications import notify_absence_deleted, safe_notification_call
        safe_notification_call(notify_absence_deleted, absence_context, g.mobile_user["id"])
        return _json_success({
            "message": "Absence and its linked substitution association(s) deleted successfully.",
            "absenceId": absence_id,
        })
    except Exception:
        logger.exception("Mobile absence deletion failed for absence id %s", absence_id)
        return _json_error("absence_delete_failed", "Could not delete this absence. Refresh the list and try again.", 503)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if check_conn is not None:
            try:
                check_conn.close()
            except Exception:
                pass


@mobile_api.route("/admin/substitutions", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_substitutions():
    """Return substitution rows plus the website's current/future edit eligibility.

    The teacher list intentionally contains every registered teacher, matching
    the original web dropdown. Final availability validation remains in the
    existing database.update_substitution_teacher() function.
    """
    try:
        from database import fetch_all_teachers, search_today_substitutions_with_absent_teacher
        name = (request.args.get("name") or "").strip()
        date_text = (request.args.get("date") or "").strip()
        if date_text:
            try:
                datetime.strptime(date_text, "%Y-%m-%d")
            except ValueError:
                return _json_error("invalid_date", "Use the date format YYYY-MM-DD.", 400)

        rows = search_today_substitutions_with_absent_teacher(
            teacher_name=name,
            date=date_text,
        )
        teacher_rows = fetch_all_teachers()
        return _json_success({
            "substitutions": [
                {
                    "id": int(row[6]),
                    "date": _date_text(row[0]),
                    "day": str(row[1] or ""),
                    "absentTeacher": str(row[2] or ""),
                    "period": row[3],
                    "className": str(row[4] or ""),
                    "substituteName": str(row[5] or "Substitute Not Available"),
                    "substituteTeacherId": int(row[7]) if row[7] is not None else None,
                    "editAllowed": bool(row[8]),
                }
                for row in rows
            ],
            "teachers": [
                {"id": int(teacher[0]), "name": str(teacher[1] or "")}
                for teacher in teacher_rows
            ],
            "searchName": name,
            "searchDate": date_text,
        })
    except Exception:
        logger.exception("Mobile substitution list failed")
        return _json_error("substitutions_unavailable", "Could not load substitution records.", 503)


@mobile_api.route("/admin/substitutions/<int:substitution_id>/teacher", methods=["POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_update_substitution_teacher(substitution_id: int):
    """Edit a finalized/current substitution using Alpha's existing validator."""
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send the replacement teacher as JSON.", 415)

    raw_teacher_id = payload.get("teacherId")
    if isinstance(raw_teacher_id, bool):
        return _json_error("invalid_input", "Please select a valid replacement teacher.", 400)
    try:
        teacher_id = int(raw_teacher_id)
    except (TypeError, ValueError):
        return _json_error("invalid_input", "Please select a valid replacement teacher.", 400)
    if teacher_id <= 0:
        return _json_error("invalid_input", "Please select a valid replacement teacher.", 400)

    messages = {
        "updated": "Substitute teacher updated successfully.",
        "unchanged": "That teacher is already assigned to this substitution.",
        "invalid_input": "Please select a valid substitute teacher.",
        "not_found": "The substitution record could not be found.",
        "invalid_period": "The substitution has an invalid period.",
        "no_linked_absence": "This substitution has no linked absence record and cannot be edited.",
        "inconsistent_absence_dates": "The linked absences do not share one date and day. This substitution cannot be edited.",
        "past_substitution": "Previous substitutions cannot be edited.",
        "teacher_not_found": "The selected teacher could not be found.",
        "special_unavailable": "The selected teacher is unavailable on that day.",
        "teacher_absent": "The selected teacher is marked absent on that date and cannot be assigned.",
        "teacher_busy": "The selected teacher is busy or already has a class during this period.",
        "already_assigned": "The selected teacher is already assigned as a substitute for another class during this period.",
    }
    try:
        from database import update_substitution_teacher
        from notifications import get_substitution_notification_context
        try:
            previous_assignment = get_substitution_notification_context(substitution_id)
        except Exception:
            logger.exception("Could not snapshot substitution %s before editing; continuing with Alpha's existing validator", substitution_id)
            previous_assignment = None
        status = update_substitution_teacher(substitution_id, teacher_id)
    except Exception:
        logger.exception(
            "Mobile substitution edit failed for substitution %s",
            substitution_id,
        )
        return _json_error(
            "update_failed",
            "The substitute could not be updated because of a database error. Please try again.",
            503,
        )

    message = messages.get(status)
    if status == "updated":
        from notifications import notify_substitution_reassigned, safe_notification_call
        safe_notification_call(notify_substitution_reassigned, previous_assignment, teacher_id, g.mobile_user["id"])
    if status in ("updated", "unchanged"):
        return _json_success({"status": status, "message": message})

    status_codes = {
        "invalid_input": 400,
        "not_found": 404,
        "teacher_not_found": 404,
        "invalid_period": 409,
        "no_linked_absence": 409,
        "inconsistent_absence_dates": 409,
        "past_substitution": 409,
        "special_unavailable": 409,
        "teacher_absent": 409,
        "teacher_busy": 409,
        "already_assigned": 409,
    }
    return _json_error(
        status or "update_failed",
        message or "The substitute could not be updated.",
        status_codes.get(status, 503),
    )


@mobile_api.route("/change-password", methods=["POST"])
@mobile_auth_required
def mobile_change_own_password():
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send password changes as JSON.", 415)
    current_password = payload.get("currentPassword")
    new_password = payload.get("newPassword")
    confirm_password = payload.get("confirmPassword")
    if not all(isinstance(value, str) and value for value in (current_password, new_password, confirm_password)):
        return _json_error("password_fields_required", "Enter your current password and both new-password fields.", 400)
    if any(len(value) > MAX_PASSWORD_LENGTH for value in (current_password, new_password, confirm_password)):
        return _json_error("password_too_long", "Passwords must be 1024 characters or fewer.", 400)
    from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
    try:
        if not check_auth_rate_limit("user-password-change", str(g.mobile_user["id"]), subject_limit=5, ip_limit=60):
            return _json_error("too_many_attempts", "Too many password-change attempts. Please try again in 15 minutes.", 429)
    except RateLimitStoreUnavailable:
        return _json_error("authentication_unavailable", "The authentication service is temporarily unavailable.", 503)
    if new_password != confirm_password:
        return _json_error("password_mismatch", "The new passwords do not match.", 400)
    try:
        from database import login_user, update_user_password, validate_new_password
        validate_new_password(new_password)
        user = login_user(g.mobile_user["username"], current_password)
        if user is None:
            return _json_error("incorrect_current_password", "Your current password is incorrect.", 401)
        update_user_password(
            g.mobile_user["id"], new_password,
            keep_session_token_hash=g.mobile_token_hash,
        )
        try:
            clear_auth_rate_limit("user-password-change", str(g.mobile_user["id"]))
        except RateLimitStoreUnavailable:
            logger.exception("Could not clear successful password-change rate-limit counter")
        from notifications import notify_password_changed, safe_notification_call
        safe_notification_call(notify_password_changed, g.mobile_user["id"], g.mobile_user["role"])
        return _json_success({"message": "Your login password has been changed successfully."})
    except ValueError as error:
        return _json_error("password_policy_failed", str(error), 400)
    except Exception:
        logger.exception("Mobile own-password change failed for user id %s", g.mobile_user["id"])
        return _json_error("password_change_failed", "Could not change your password. Please try again.", 503)


@mobile_api.route("/admin/change-staff-password", methods=["POST"])
@mobile_auth_required
@mobile_admin_required
def mobile_change_staff_password():
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send password changes as JSON.", 415)
    current_password = payload.get("currentPassword")
    new_password = payload.get("newPassword")
    confirm_password = payload.get("confirmPassword")
    if not all(isinstance(value, str) and value for value in (current_password, new_password, confirm_password)):
        return _json_error("password_fields_required", "Enter the current staff password and both new-password fields.", 400)
    if any(len(value) > MAX_PASSWORD_LENGTH for value in (current_password, new_password, confirm_password)):
        return _json_error("password_too_long", "Passwords must be 1024 characters or fewer.", 400)
    from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
    try:
        if not check_auth_rate_limit("staff-password-change", str(g.mobile_user["id"]), subject_limit=5, ip_limit=60):
            return _json_error("too_many_attempts", "Too many staff-password change attempts. Please try again in 15 minutes.", 429)
    except RateLimitStoreUnavailable:
        return _json_error("authentication_unavailable", "The authentication service is temporarily unavailable.", 503)
    if new_password != confirm_password:
        return _json_error("password_mismatch", "The new passwords do not match.", 400)
    try:
        from database import verify_staff_password, update_staff_password, validate_new_password
        validate_new_password(new_password)
        if not verify_staff_password(current_password):
            return _json_error("incorrect_current_staff_password", "The current staff password is incorrect.", 401)
        update_staff_password(new_password)
        try:
            clear_auth_rate_limit("staff-password-change", str(g.mobile_user["id"]))
        except RateLimitStoreUnavailable:
            logger.exception("Could not clear successful staff-password rate-limit counter")
        from notifications import notify_staff_password_changed, safe_notification_call
        safe_notification_call(notify_staff_password_changed, g.mobile_user["id"])
        return _json_success({"message": "The shared staff password has been changed successfully."})
    except ValueError as error:
        return _json_error("password_policy_failed", str(error), 400)
    except Exception:
        logger.exception("Mobile staff-password change failed for admin id %s", g.mobile_user["id"])
        return _json_error("staff_password_change_failed", "Could not change the shared staff password.", 503)


# ---------------------------------------------------------------------------
# Stage 5 — Teacher mobile workspace
# These endpoints mirror the existing teacher portal routes and always derive
# the teacher_id from the authenticated mobile session. No client-supplied
# teacher identifier is accepted.
# ---------------------------------------------------------------------------


def mobile_teacher_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = getattr(g, "mobile_user", {})
        if user.get("role") != "teacher":
            return _json_error(
                "teacher_required",
                "This section is available to teacher accounts only.",
                403,
            )
        if user.get("teacher_id") is None:
            return _json_error(
                "account_not_configured",
                "Your staff account is not linked to a teacher profile. Please contact the administrator.",
                403,
            )
        return view(*args, **kwargs)
    return wrapped


def _mobile_teacher_id():
    """Return the teacher linked to the already-authenticated mobile user."""
    return int(g.mobile_user["teacher_id"])


@mobile_api.route("/teacher/timetable", methods=["GET"])
@mobile_auth_required
@mobile_teacher_required
def mobile_teacher_timetable():
    """Return the signed-in teacher's own five-day, nine-period timetable."""
    try:
        from database import get_teacher_details, get_teacher_full_timetable

        teacher_id = _mobile_teacher_id()
        teacher = get_teacher_details(teacher_id)
        if not teacher:
            return _json_error(
                "teacher_profile_missing",
                "Your teacher profile could not be found. Please contact the administrator.",
                404,
            )

        rows = get_teacher_full_timetable(teacher_id)
        timetable = [
            {
                "day": str(row[0] or ""),
                "periods": [str(value or "") for value in row[1:10]],
            }
            for row in rows
        ]
        return _json_success({
            "teacher": {"name": str(teacher[0] or ""), "subject": str(teacher[1] or "")},
            "timetable": timetable,
        })
    except Exception:
        logger.exception("Could not load timetable for teacher id %s", g.mobile_user.get("teacher_id"))
        return _json_error(
            "teacher_timetable_unavailable",
            "Your timetable could not be loaded. Please refresh and try again.",
            503,
        )


@mobile_api.route("/teacher/substitutions", methods=["GET"])
@mobile_auth_required
@mobile_teacher_required
def mobile_teacher_substitutions():
    """Return the signed-in teacher's own substitution assignments."""
    try:
        from database import get_my_substitutions

        rows = get_my_substitutions(_mobile_teacher_id())
        substitutions = [
            {
                "date": _date_text(row[0]),
                "day": str(row[1] or ""),
                "period": row[2],
                "className": str(row[3] or "—"),
            }
            for row in rows
        ]
        return _json_success({
            "substitutions": substitutions,
            "totalCount": len(substitutions),
        })
    except Exception:
        logger.exception("Could not load substitutions for teacher id %s", g.mobile_user.get("teacher_id"))
        return _json_error(
            "teacher_substitutions_unavailable",
            "Your substitutions could not be loaded. Please refresh and try again.",
            503,
        )


@mobile_api.route("/teacher/absences", methods=["GET"])
@mobile_auth_required
@mobile_teacher_required
def mobile_teacher_absences():
    """Return the signed-in teacher's own absence history."""
    try:
        from database import get_my_absences

        rows = get_my_absences(_mobile_teacher_id())
        absences = [
            {"date": _date_text(row[0]), "day": str(row[1] or "")}
            for row in rows
        ]
        return _json_success({"absences": absences, "totalCount": len(absences)})
    except Exception:
        logger.exception("Could not load absences for teacher id %s", g.mobile_user.get("teacher_id"))
        return _json_error(
            "teacher_absences_unavailable",
            "Your absence history could not be loaded. Please refresh and try again.",
            503,
        )


@mobile_api.route("/teacher/today-substitutions", methods=["POST"])
@mobile_auth_required
@mobile_teacher_required
def mobile_teacher_today_substitutions():
    """Show the school-wide today's list only after shared staff-password verification.

    This mirrors the existing web portal's /staff_password -> /today_substitutions
    gate. The password is verified for this request and is never stored in the
    mobile session or returned to the client.
    """
    payload = _json_payload()
    if payload is None:
        return _json_error("json_required", "Send the staff password as JSON.", 415)

    staff_password = payload.get("staffPassword")
    if not isinstance(staff_password, str) or not staff_password:
        return _json_error("staff_password_required", "Enter the shared staff password to continue.", 400)

    if len(staff_password) > MAX_PASSWORD_LENGTH:
        return _json_error("invalid_staff_password", "The staff password is too long.", 400)

    from security import check_auth_rate_limit, clear_auth_rate_limit, RateLimitStoreUnavailable
    try:
        if not check_auth_rate_limit(
            "staff-shared-password", str(g.mobile_user["id"]),
            subject_limit=10, ip_limit=120,
        ):
            return _json_error(
                "too_many_attempts",
                "Too many incorrect staff-password attempts. Please try again in 15 minutes.",
                429,
            )
        from database import get_today_substitutions, verify_staff_password

        if not verify_staff_password(staff_password):
            return _json_error("incorrect_staff_password", "The shared staff password is incorrect.", 401)

        try:
            clear_auth_rate_limit("staff-shared-password", str(g.mobile_user["id"]))
        except RateLimitStoreUnavailable:
            logger.exception("Could not clear successful mobile staff-password rate-limit counter")
        today = datetime.now().date().isoformat()
        rows = get_today_substitutions(today)
        substitutions = [
            {
                "period": row[0],
                "className": str(row[1] or "—"),
                "substituteName": str(row[2] or "Substitute Not Available"),
            }
            for row in rows
        ]
        return _json_success({
            "date": today,
            "displayDate": datetime.now().strftime("%d %B %Y (%A)"),
            "substitutions": substitutions,
            "totalCount": len(substitutions),
        })
    except RateLimitStoreUnavailable:
        logger.exception("Shared mobile staff-password rate limiter unavailable")
        return _json_error("authentication_unavailable", "The authentication service is temporarily unavailable.", 503)
    except Exception:
        logger.exception("Could not verify staff password or load today's substitutions for teacher id %s", g.mobile_user.get("teacher_id"))
        return _json_error(
            "today_substitutions_unavailable",
            "Today's school-wide substitutions could not be loaded. Please try again.",
            503,
        )


# ---------------------------------------------------------------------------
# Stage 6 — administrator history, reports, and teacher lifecycle management.
# These endpoints reuse the same read/delete helpers as the Alpha web portal.
# ---------------------------------------------------------------------------


@mobile_api.route("/admin/history/absences", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_absence_history():
    """Return today, upcoming, previous, or all absence records."""
    scope = (request.args.get("scope") or "today").strip().casefold()
    if scope not in {"today", "upcoming", "previous", "all"}:
        return _json_error("invalid_scope", "Choose today, upcoming, previous, or all records.", 400)

    name = (request.args.get("name") or "").strip()
    date_text = (request.args.get("date") or "").strip()
    if date_text:
        try:
            datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            return _json_error("invalid_date", "Use the date format YYYY-MM-DD.", 400)

    try:
        from database import (
            fetch_absences,
            fetch_upcoming_absences,
            get_absences_by_date,
            search_absences,
            search_previous_absences,
            search_upcoming_absences,
        )

        # An explicit date is an exact-date search across the complete register,
        # matching the original web application's search behaviour.
        if date_text:
            rows = search_absences(name=name, date=date_text)
        elif scope == "today":
            today = datetime.now().strftime("%Y-%m-%d")
            rows = search_absences(name=name, date=today) if name else get_absences_by_date(today)
        elif scope == "upcoming":
            rows = search_upcoming_absences(name=name) if name else fetch_upcoming_absences()
        elif scope == "previous":
            rows = search_previous_absences(name=name) if name else fetch_absences()
        else:
            rows = search_absences(name=name)

        return _json_success({
            "scope": scope,
            "absences": [
                {
                    "id": int(row[0]),
                    "teacherName": str(row[1] or ""),
                    "date": _date_text(row[2]),
                    "day": str(row[3] or ""),
                }
                for row in rows
            ],
            "searchName": name,
            "searchDate": date_text,
        })
    except Exception:
        logger.exception("Mobile administrator absence history failed")
        return _json_error("absence_history_unavailable", "Could not load the requested absence records.", 503)


@mobile_api.route("/admin/history/substitutions", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_substitution_history():
    """Return today, upcoming, previous, or all substitution records.

    The existing Alpha search helper supplies linked absent-teacher names,
    grouped class labels, record IDs, substitute IDs, and edit eligibility.
    The mobile layer only filters those returned records by date scope.
    """
    scope = (request.args.get("scope") or "today").strip().casefold()
    if scope not in {"today", "upcoming", "previous", "all"}:
        return _json_error("invalid_scope", "Choose today, upcoming, previous, or all records.", 400)

    name = (request.args.get("name") or "").strip()
    date_text = (request.args.get("date") or "").strip()
    if date_text:
        try:
            datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            return _json_error("invalid_date", "Use the date format YYYY-MM-DD.", 400)

    try:
        from database import fetch_all_teachers, search_today_substitutions_with_absent_teacher

        rows = search_today_substitutions_with_absent_teacher(
            teacher_name=name,
            date=date_text,
        )
        today = datetime.now().date()
        selected_rows = []
        for row in rows:
            record_date = datetime.strptime(_date_text(row[0]), "%Y-%m-%d").date()
            if date_text or scope == "all":
                include = True
            elif scope == "today":
                include = record_date == today
            elif scope == "upcoming":
                include = record_date > today
            else:
                include = record_date < today
            if include:
                selected_rows.append(row)

        teacher_rows = fetch_all_teachers()
        return _json_success({
            "scope": scope,
            "substitutions": [
                {
                    "id": int(row[6]),
                    "date": _date_text(row[0]),
                    "day": str(row[1] or ""),
                    "absentTeacher": str(row[2] or ""),
                    "period": row[3],
                    "className": str(row[4] or ""),
                    "substituteName": str(row[5] or "Substitute Not Available"),
                    "substituteTeacherId": int(row[7]) if row[7] is not None else None,
                    "editAllowed": bool(row[8]),
                }
                for row in selected_rows
            ],
            "teachers": [
                {"id": int(teacher[0]), "name": str(teacher[1] or "")}
                for teacher in teacher_rows
            ],
            "searchName": name,
            "searchDate": date_text,
        })
    except Exception:
        logger.exception("Mobile administrator substitution history failed")
        return _json_error("substitution_history_unavailable", "Could not load the requested substitution records.", 503)


@mobile_api.route("/admin/reports", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_reports():
    """Return the same all-time report rows used by Alpha's web exports."""
    try:
        from database import get_all_absences_report, get_all_substitutions_report

        absence_rows = get_all_absences_report()
        substitution_rows = get_all_substitutions_report()
        return _json_success({
            "absences": [
                {
                    "teacherName": str(row[0] or ""),
                    "date": _date_text(row[1]),
                    "day": str(row[2] or ""),
                }
                for row in absence_rows
            ],
            "substitutions": [
                {
                    "date": _date_text(row[0]),
                    "period": row[1],
                    "className": str(row[2] or ""),
                    "substituteName": str(row[3] or ""),
                }
                for row in substitution_rows
            ],
        })
    except Exception:
        logger.exception("Mobile administrator report retrieval failed")
        return _json_error("reports_unavailable", "Could not load Alpha report data.", 503)




@mobile_api.route("/admin/exports/<string:report_type>/<string:scope>", methods=["GET"])
@mobile_auth_required
@mobile_admin_required
def mobile_admin_export(report_type: str, scope: str):
    """Generate a protected, branded Excel or PDF export for administrators.

    Report data is read-only. The route reuses Alpha's existing report query
    helpers and does not change absence or substitution records.
    """
    file_format = (request.args.get("format") or "").strip().lower()
    if file_format not in {"xlsx", "pdf"}:
        return _json_error("invalid_export_format", "Choose either xlsx or pdf format.", 400)

    valid_scopes = {
        "absences": {"all", "date-range"},
        "substitutions": {"today", "upcoming"},
    }
    if report_type not in valid_scopes or scope not in valid_scopes[report_type]:
        return _json_error("invalid_export_scope", "The requested export option is not supported.", 404)

    try:
        from mobile_report_exports import build_excel_report, build_pdf_report
        from database import (
            get_all_absences_report,
            get_absences_report_by_date_range,
            connect_db,
            _SUBSTITUTION_ABSENCE_SUMMARY_SQL,
        )

        today = date.today()
        generated_at = datetime.now()
        logo_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "static", "images", "mobile_report_logo.png"
        )

        if report_type == "absences":
            if scope == "all":
                selected_rows = get_all_absences_report()
                report_title = "ALL ABSENCES REPORT"
                period_label = "All available absence records"
                file_stem = "Alpha_Absences_All"
            else:
                start_text = (request.args.get("start_date") or "").strip()
                end_text = (request.args.get("end_date") or "").strip()
                try:
                    start_date = date.fromisoformat(start_text)
                    end_date = date.fromisoformat(end_text)
                except ValueError:
                    return _json_error(
                        "invalid_date_range", "Select valid start and end dates in YYYY-MM-DD format.", 400
                    )
                if end_date < start_date:
                    return _json_error(
                        "invalid_date_range", "The end date must be on or after the start date.", 400
                    )
                selected_rows = get_absences_report_by_date_range(start_date, end_date)
                report_title = "ABSENCES BY DATE RANGE"
                period_label = f"{start_date.strftime('%d-%m-%Y')} to {end_date.strftime('%d-%m-%Y')} (inclusive)"
                file_stem = f"Alpha_Absences_{start_date.isoformat()}_to_{end_date.isoformat()}"

            headers = ["Teacher", "Date", "Day"]
            rows = [
                [str(row[0] or ""), _mobile_report_date(row[1]), str(row[2] or "")]
                for row in selected_rows
            ]

        else:
            # Use the same absence-link summary used by the existing Alpha
            # report helper, while also retaining manual substitute names.
            # This is a read-only report query and does not touch assignments.
            conn = connect_db()
            cursor = conn.cursor()
            try:
                cursor.execute(f"""
                    SELECT
                        absence_info.absence_date,
                        s.period,
                        COALESCE(s.group_label, s.class_name) AS display_class,
                        CASE
                            WHEN s.manual_substitute_name IS NOT NULL
                                 AND TRIM(s.manual_substitute_name) <> ''
                                THEN s.manual_substitute_name
                            WHEN t.name IS NOT NULL THEN t.name
                            ELSE 'Substitute Not Available'
                        END AS substitute_name
                    FROM substitutions s
                    JOIN ({_SUBSTITUTION_ABSENCE_SUMMARY_SQL}) AS absence_info
                      ON absence_info.substitution_id = s.id
                    LEFT JOIN teachers t
                      ON s.substitute_teacher_id = t.id
                    ORDER BY absence_info.absence_date, s.period, display_class
                """)
                source_rows = cursor.fetchall()
            finally:
                cursor.close()
                conn.close()

            if scope == "today":
                selected_rows = [row for row in source_rows if _mobile_report_date(row[0]) == today]
                report_title = "TODAY'S SUBSTITUTIONS"
                period_label = today.strftime("%d-%m-%Y (%A)")
                file_stem = f"Alpha_Substitutions_Today_{today.isoformat()}"
            else:
                selected_rows = [row for row in source_rows if _mobile_report_date(row[0]) > today]
                report_title = "UPCOMING SUBSTITUTIONS"
                period_label = f"From {today.strftime('%d-%m-%Y')} onwards (future dates only)"
                file_stem = f"Alpha_Substitutions_Upcoming_{today.isoformat()}"

            headers = ["Date", "Period", "Class", "Substitute Teacher"]
            rows = [
                [
                    _mobile_report_date(row[0]),
                    row[1],
                    str(row[2] or ""),
                    str(row[3] or "Substitute Not Available"),
                ]
                for row in selected_rows
            ]

        if file_format == "xlsx":
            buffer = build_excel_report(
                report_title=report_title,
                period_label=period_label,
                headers=headers,
                rows=rows,
                logo_path=logo_path,
                generated_at=generated_at,
            )
            mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            extension = "xlsx"
        else:
            buffer = build_pdf_report(
                report_title=report_title,
                period_label=period_label,
                headers=headers,
                rows=rows,
                logo_path=logo_path,
                generated_at=generated_at,
            )
            mimetype = "application/pdf"
            extension = "pdf"

        filename = f"{file_stem}.{extension}"
        response = send_file(
            buffer,
            mimetype=mimetype,
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    except Exception:
        logger.exception("Mobile administrator export generation failed")
        return _json_error("export_generation_failed", "Could not generate the requested report. Check the Flask server log.", 503)


def _mobile_report_date(value):
    """Normalize a MySQL date/datetime or ISO date string to date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


@mobile_api.route("/admin/teachers/<int:teacher_id>", methods=["DELETE"])
@mobile_auth_required
@mobile_admin_required
def mobile_delete_admin_teacher(teacher_id: int):
    """Delete a teacher using the existing web application's delete helper.

    Before deletion, all mobile substitution drafts are cleared because they
    may contain suggestions that reference the teacher being removed.
    """
    try:
        from database import delete_teacher, get_teacher

        teacher = get_teacher(teacher_id)
        if not teacher:
            return _json_error("teacher_not_found", "This teacher no longer exists. Refresh the directory.", 404)

        # The existing mobile draft table is additive and already initialized
        # by Stage 2. Clear all admin drafts to prevent stale candidate lists.
        conn = connect_db()
        cursor = conn.cursor()
        try:
            cursor.execute("DELETE FROM mobile_substitution_drafts")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()

        delete_teacher(teacher_id)
        return _json_success({
            "teacherId": teacher_id,
            "teacherName": str(teacher[1] or ""),
            "message": "Teacher deleted. Alpha's existing delete operation also removed the teacher's timetable, absence records and substitution assignments associated with this teacher.",
        })
    except Exception:
        logger.exception("Mobile teacher deletion failed for teacher id %s", teacher_id)
        return _json_error("teacher_delete_failed", "Could not delete this teacher. Check the backend log and refresh the directory.", 503)
