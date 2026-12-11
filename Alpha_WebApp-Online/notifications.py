"""Additive notification persistence and Expo push delivery for Alpha Staff Portal.

This module deliberately does not import or modify Alpha substitution logic.
All notification writes are separate from business writes and are invoked only
by callers after the relevant Alpha helper has returned successfully.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime

from database import connect_db

logger = logging.getLogger(__name__)
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
_PUSH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="alpha-push")
# Keep notification persistence/recipient lookups off the request thread.
# The semaphore bounds both running and queued callbacks so a burst of
# school changes cannot create an unbounded notification backlog.
_NOTIFICATION_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alpha-notify")
_NOTIFICATION_QUEUE_LIMIT = 256
_NOTIFICATION_QUEUE_SLOTS = threading.BoundedSemaphore(_NOTIFICATION_QUEUE_LIMIT)


def initialize_notifications() -> None:
    """Create only the two new notification tables; existing tables are untouched."""
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS mobile_push_devices (
                id BIGINT NOT NULL AUTO_INCREMENT,
                user_id BIGINT NOT NULL,
                session_token_hash CHAR(64) NOT NULL,
                expo_push_token VARCHAR(255) NOT NULL,
                platform VARCHAR(20) NOT NULL DEFAULT 'android',
                device_name VARCHAR(120) NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_mobile_push_devices_token (expo_push_token),
                KEY idx_mobile_push_devices_user (user_id),
                KEY idx_mobile_push_devices_session (session_token_hash)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS mobile_notifications (
                id BIGINT NOT NULL AUTO_INCREMENT,
                user_id BIGINT NOT NULL,
                category VARCHAR(40) NOT NULL,
                title VARCHAR(180) NOT NULL,
                body TEXT NOT NULL,
                data_json LONGTEXT NULL,
                dedupe_key VARCHAR(190) NULL,
                created_at DATETIME NOT NULL,
                read_at DATETIME NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_mobile_notifications_user_dedupe (user_id, dedupe_key),
                KEY idx_mobile_notifications_user_created (user_id, created_at),
                KEY idx_mobile_notifications_user_read (user_id, read_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def register_push_device(user_id: int, session_token_hash: str, push_token: str,
                         platform: str = "android", device_name: str | None = None) -> None:
    now = datetime.utcnow()
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO mobile_push_devices
                (user_id, session_token_hash, expo_push_token, platform,
                 device_name, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                user_id=VALUES(user_id),
                session_token_hash=VALUES(session_token_hash),
                platform=VALUES(platform),
                device_name=VALUES(device_name),
                updated_at=VALUES(updated_at)
        """, (user_id, session_token_hash, push_token, platform[:20],
              (device_name or None), now, now))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def unregister_push_session(session_token_hash: str) -> None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM mobile_push_devices WHERE session_token_hash=%s",
                       (session_token_hash,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _active_push_tokens(user_id: int) -> list[str]:
    """Only send to devices whose exact mobile login session is still active."""
    conn = connect_db()
    cursor = conn.cursor()
    try:
        # Remove registrations that can no longer represent a valid login.
        cursor.execute("""
            DELETE d FROM mobile_push_devices d
            LEFT JOIN mobile_api_sessions s
              ON s.token_hash = d.session_token_hash
            WHERE s.id IS NULL
               OR s.revoked_at IS NOT NULL
               OR s.expires_at <= UTC_TIMESTAMP()
        """)
        conn.commit()
        cursor.execute("""
            SELECT d.expo_push_token
            FROM mobile_push_devices d
            INNER JOIN mobile_api_sessions s
              ON s.token_hash = d.session_token_hash
            WHERE d.user_id=%s
              AND s.revoked_at IS NULL
              AND s.expires_at > UTC_TIMESTAMP()
        """, (user_id,))
        return [str(row[0]) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()


def _delete_invalid_push_tokens(tokens: list[str]) -> None:
    if not tokens:
        return
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.executemany("DELETE FROM mobile_push_devices WHERE expo_push_token=%s",
                           [(token,) for token in tokens])
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("Could not remove invalid Expo push tokens")
    finally:
        cursor.close()
        conn.close()


def _send_expo_push(user_id: int, title: str, body: str, data: dict) -> None:
    tokens = _active_push_tokens(user_id)
    if not tokens:
        return
    access_token = os.getenv("EXPO_ACCESS_TOKEN", "").strip()
    invalid_tokens: list[str] = []
    # Expo accepts batches of up to 100 messages.
    for offset in range(0, len(tokens), 100):
        batch = tokens[offset:offset + 100]
        messages = [{
            "to": token,
            "title": title,
            "body": body,
            "data": data,
            "sound": "default",
            "priority": "high",
            "channelId": "alpha-general",
        } for token in batch]
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        request = urllib.request.Request(
            EXPO_PUSH_URL,
            data=json.dumps(messages, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                result = json.loads(response.read().decode("utf-8"))
            tickets = result.get("data") or []
            for token, ticket in zip(batch, tickets):
                details = ticket.get("details") or {}
                if ticket.get("status") == "error" and details.get("error") == "DeviceNotRegistered":
                    invalid_tokens.append(token)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            # The in-app notification is already safely persisted. Push failures
            # must not roll back or fail the original school operation.
            logger.exception("Expo push delivery failed for Alpha user id %s", user_id)
    _delete_invalid_push_tokens(invalid_tokens)


def _notify_user(user_id: int, category: str, title: str, body: str,
                 data: dict | None = None, dedupe_key: str | None = None) -> bool:
    payload = data or {}
    conn = connect_db()
    cursor = conn.cursor()
    created = False
    try:
        cursor.execute("""
            INSERT IGNORE INTO mobile_notifications
                (user_id, category, title, body, data_json, dedupe_key, created_at, read_at)
            VALUES (%s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(), NULL)
        """, (user_id, category[:40], title[:180], body,
              json.dumps(payload, ensure_ascii=False), dedupe_key))
        created = cursor.rowcount == 1
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("Could not persist an Alpha notification for user id %s", user_id)
        return False
    finally:
        cursor.close()
        conn.close()
    # Push is queued only after the notification row itself is committed.
    # The DB-backed notification history is authoritative; a worker/network
    # failure can delay or drop a push, but cannot slow or undo the Alpha write.
    if created:
        try:
            _PUSH_EXECUTOR.submit(_dispatch_push_safely, user_id, title, body, payload)
        except Exception:
            logger.exception("Could not queue Expo push for Alpha user id %s", user_id)
    return created


def _dispatch_push_safely(user_id: int, title: str, body: str, payload: dict) -> None:
    try:
        _send_expo_push(user_id, title, body, payload)
    except Exception:
        logger.exception("Unexpected push dispatch error for Alpha user id %s", user_id)


def _safe_notify_user(user_id: int, *args, **kwargs) -> None:
    try:
        _notify_user(user_id, *args, **kwargs)
    except Exception:
        logger.exception("Notification dispatch failed for Alpha user id %s", user_id)


def _teacher_user_ids(teacher_id: int) -> list[int]:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM users WHERE teacher_id=%s AND role='teacher'", (teacher_id,))
        return [int(row[0]) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()


def _admin_user_ids(exclude_user_id: int | None = None) -> list[int]:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        if exclude_user_id is None:
            cursor.execute("SELECT id FROM users WHERE role='admin'")
        else:
            cursor.execute("SELECT id FROM users WHERE role='admin' AND id<>%s", (exclude_user_id,))
        return [int(row[0]) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()


def _notify_admins(exclude_user_id: int | None, category: str, title: str,
                   body: str, data: dict, dedupe_key: str) -> None:
    try:
        admin_ids = _admin_user_ids(exclude_user_id)
    except Exception:
        logger.exception("Could not resolve Alpha administrator notification recipients")
        return
    for admin_id in admin_ids:
        _safe_notify_user(admin_id, category, title, body, data,
                          f"{dedupe_key}:admin:{admin_id}")


def _format_date(value) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def get_absence_notification_context(absence_id: int) -> dict | None:
    """Capture an absence and its linked substitutions before deletion.

    Use separate lookups instead of a subquery in a JOIN ON clause. TiDB Cloud
    rejects that ON-clause pattern (error 1105), while these two queries retain
    support for both legacy substitutions.absence_id links and the newer
    substitution_absences relationship table.
    """
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT id, teacher_id, date, day
            FROM absences
            WHERE id=%s
            LIMIT 1
        """, (absence_id,))
        absence_row = cursor.fetchone()
        if not absence_row:
            return None

        # UNION (rather than UNION ALL) avoids duplicate notifications when a
        # legacy direct link and a relationship-table link both exist.
        cursor.execute("""
            SELECT
                s.id AS substitution_id,
                s.substitute_teacher_id,
                s.period,
                COALESCE(s.group_label, s.class_name) AS class_name
            FROM substitutions s
            WHERE s.absence_id=%s

            UNION

            SELECT
                s.id AS substitution_id,
                s.substitute_teacher_id,
                s.period,
                COALESCE(s.group_label, s.class_name) AS class_name
            FROM substitution_absences sa
            INNER JOIN substitutions s
                ON s.id=sa.substitution_id
            WHERE sa.absence_id=%s
        """, (absence_id, absence_id))
        substitution_rows = cursor.fetchall()

        return {
            "absence_id": int(absence_row[0]),
            "teacher_id": int(absence_row[1]),
            "date": _format_date(absence_row[2]),
            "day": str(absence_row[3] or ""),
            "substitutions": [
                {
                    "id": int(row[0]),
                    "teacher_id": int(row[1]) if row[1] is not None else None,
                    "period": row[2],
                    "class_name": str(row[3] or ""),
                }
                for row in substitution_rows
            ],
        }
    finally:
        cursor.close()
        conn.close()


def notify_absence_created(teacher_id: int, absence_id: int, date_text: str,
                           day: str, actor_user_id: int | None = None,
                           teacher_name: str | None = None) -> None:
    dedupe = f"absence-created:{absence_id}"
    for user_id in _teacher_user_ids(teacher_id):
        _safe_notify_user(
            user_id, "absences", "Absence recorded",
            f"You have been marked absent on {date_text}, {day}. Tap to view details.",
            {"screen": "/teacher/absences", "absenceId": absence_id, "date": date_text},
            dedupe,
        )
    _notify_admins(
        actor_user_id, "admin", "Absence recorded by another administrator",
        f"An absence was recorded for {teacher_name or f'teacher ID {teacher_id}'} on {date_text}, {day}.",
        {"screen": "/admin/absences", "absenceId": absence_id, "date": date_text},
        dedupe,
    )


def notify_absence_deleted(context: dict | None, actor_user_id: int | None = None) -> None:
    if not context:
        return
    absence_id = context["absence_id"]
    date_text = context["date"]
    day = context["day"]
    teacher_id = context["teacher_id"]
    dedupe = f"absence-deleted:{absence_id}"
    for user_id in _teacher_user_ids(teacher_id):
        _safe_notify_user(
            user_id, "absences", "Absence record removed",
            f"Your absence record for {date_text}, {day} has been removed.",
            {"screen": "/teacher/absences", "absenceId": absence_id, "date": date_text},
            dedupe,
        )
    # A grouped substitution is removed only when this was its final absence
    # association. Preserve assignments that still belong to another absence.
    surviving_ids = set()
    if context.get("substitutions"):
        conn = connect_db()
        cursor = conn.cursor()
        try:
            ids = [item["id"] for item in context["substitutions"]]
            placeholders = ",".join(["%s"] * len(ids))
            cursor.execute(f"SELECT id FROM substitutions WHERE id IN ({placeholders})", tuple(ids))
            surviving_ids = {int(row[0]) for row in cursor.fetchall()}
        finally:
            cursor.close()
            conn.close()
    for item in context.get("substitutions", []):
        if item["id"] in surviving_ids or item["teacher_id"] is None:
            continue
        for user_id in _teacher_user_ids(item["teacher_id"]):
            _safe_notify_user(
                user_id, "substitutions", "Substitution assignment cancelled",
                f"Your Period {item['period']} assignment for Class {item['class_name']} on {date_text} was cancelled because the linked absence was removed.",
                {"screen": "/teacher/substitutions", "date": date_text},
                f"absence-substitution-cancelled:{absence_id}:{item['id']}",
            )
    _notify_admins(
        actor_user_id, "admin", "Absence deleted by another administrator",
        f"An absence record for teacher ID {teacher_id} on {date_text}, {day} was deleted.",
        {"screen": "/admin/absences", "date": date_text}, dedupe,
    )


def notify_substitutions_finalized(items: list[dict], actor_user_id: int | None = None) -> None:
    if not items:
        return
    absence_ids = sorted({int(value) for item in items
                          for value in (item.get("absence_ids") or ([item.get("absence_id")] if item.get("absence_id") else []))})
    if not absence_ids:
        return
    conn = connect_db()
    cursor = conn.cursor()
    try:
        placeholders = ",".join(["%s"] * len(absence_ids))
        cursor.execute(f"SELECT id, date, day FROM absences WHERE id IN ({placeholders})", tuple(absence_ids))
        absence_dates = {int(row[0]): (_format_date(row[1]), str(row[2] or "")) for row in cursor.fetchall()}
    finally:
        cursor.close()
        conn.close()

    assigned = defaultdict(list)
    unassigned = defaultdict(list)
    for item in items:
        linked = item.get("absence_ids") or ([item.get("absence_id")] if item.get("absence_id") else [])
        context = next((absence_dates.get(int(value)) for value in linked if int(value) in absence_dates), None)
        if context is None:
            continue
        date_text, day = context
        item_summary = {"period": item.get("period"),
                        "class_name": item.get("group_label") or item.get("class_name") or "Class"}
        teacher_id = item.get("teacher_id")
        if teacher_id is None:
            # A named manual substitute is not an unfilled requirement.
            manual_name = str(item.get("manual_substitute_name") or "").strip()
            if not manual_name:
                unassigned[(date_text, day)].append(item_summary)
        else:
            assigned[(int(teacher_id), date_text, day)].append(item_summary)

    for (teacher_id, date_text, day), records in assigned.items():
        detail = "; ".join(f"{r['class_name']}, Period {r['period']}" for r in records[:6])
        body = f"You have been assigned substitutions on {date_text}, {day}. Tap to view details."
        if detail:
            body += f" Assignments: {detail}."
        digest = hashlib.sha256(json.dumps(sorted((str(r['class_name']), str(r['period'])) for r in records)).encode()).hexdigest()[:16]
        user_ids = _teacher_user_ids(teacher_id)
        for user_id in user_ids:
            _safe_notify_user(
                user_id, "substitutions", "New substitution assignment", body,
                {"screen": "/teacher/substitutions", "date": date_text},
                f"substitution-finalized:{user_id}:{date_text}:{digest}",
            )
            for record in records:
                class_name = record["class_name"]
                period = record["period"]
                _safe_notify_user(
                    user_id, "substitutions", "New substitution assigned",
                    f"A new substitution has been assigned to you: Class {class_name}, Period {period} on {date_text}.",
                    {"screen": "/teacher/substitutions", "date": date_text},
                    f"substitution-finalized-detail:{user_id}:{date_text}:{period}:{hashlib.sha256(str(class_name).encode()).hexdigest()[:10]}:{datetime.utcnow().strftime('%Y%m%d%H%M')}",
                )

    for (date_text, day), records in unassigned.items():
        count = len(records)
        detail = "; ".join(f"{r['class_name']} Period {r['period']}" for r in records[:8])
        body = f"{count} substitution requirement(s) remain unassigned for {date_text}, {day}. Review the requirements."
        if detail:
            body += f" {detail}."
        digest = hashlib.sha256(json.dumps(sorted((str(r['class_name']), str(r['period'])) for r in records)).encode()).hexdigest()[:16]
        _notify_admins(
            actor_user_id, "admin", "Unassigned substitution requirements", body,
            {"screen": "/admin/substitutions", "date": date_text, "unassignedCount": count},
            f"unassigned-after-finalize:{date_text}:{digest}",
        )


def get_substitution_notification_context(substitution_id: int) -> dict | None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT s.id, s.substitute_teacher_id, s.period,
                   COALESCE(s.group_label, s.class_name),
                   MIN(a.date), MIN(a.day)
            FROM substitutions s
            LEFT JOIN substitution_absences sa ON sa.substitution_id=s.id
            LEFT JOIN absences a ON a.id=COALESCE(sa.absence_id, s.absence_id)
            WHERE s.id=%s
            GROUP BY s.id, s.substitute_teacher_id, s.period,
                     s.group_label, s.class_name
        """, (substitution_id,))
        row = cursor.fetchone()
        if not row:
            return None
        return {"id": int(row[0]), "teacher_id": int(row[1]) if row[1] is not None else None,
                "period": row[2], "class_name": str(row[3] or "Class"),
                "date": _format_date(row[4]) if row[4] else "", "day": str(row[5] or "")}
    finally:
        cursor.close()
        conn.close()


def notify_substitution_reassigned(context: dict | None, new_teacher_id: int,
                                   actor_user_id: int | None = None) -> None:
    if not context:
        return
    old_teacher_id = context.get("teacher_id")
    if old_teacher_id == new_teacher_id:
        return
    substitution_id = context["id"]
    period = context["period"]
    class_name = context["class_name"]
    date_text = context["date"]
    common_data = {"date": date_text, "substitutionId": substitution_id}
    if old_teacher_id is not None:
        for user_id in _teacher_user_ids(old_teacher_id):
            _safe_notify_user(
                user_id, "substitutions", "Substitution assignment changed",
                f"Your Period {period} assignment has been changed by the administrator on {date_text}.",
                {**common_data, "screen": "/teacher/substitutions"},
                f"substitution-reassigned-old:{substitution_id}:{old_teacher_id}:{new_teacher_id}",
            )
    if new_teacher_id is not None:
        for user_id in _teacher_user_ids(new_teacher_id):
            _safe_notify_user(
                user_id, "substitutions", "New substitution assigned",
                f"A new substitution has been assigned to you: Class {class_name}, Period {period} on {date_text}.",
                {**common_data, "screen": "/teacher/substitutions"},
                f"substitution-reassigned-new:{substitution_id}:{new_teacher_id}",
            )
    _notify_admins(
        actor_user_id, "admin", "Substitution assignment changed by another administrator",
        f"The substitute for Class {class_name}, Period {period} on {date_text} was changed.",
        {**common_data, "screen": "/admin/substitutions"},
        f"substitution-edit:{substitution_id}:{old_teacher_id}:{new_teacher_id}",
    )


def notify_timetable_changes(teacher_id: int, teacher_name: str,
                             old_timetable, new_timetable,
                             old_classes, new_classes,
                             actor_user_id: int | None = None) -> None:
    # A failed optional snapshot must not be interpreted as an empty timetable;
    # skip only the alert while allowing the already-completed update to stand.
    if old_timetable is None or old_classes is None:
        return
    old_by_day = {str(row[0]): [str(v or "") for v in row[1:10]] for row in (old_timetable or [])}
    new_by_day = {str(row[0]): [str(v or "") for v in row[1:10]] for row in (new_timetable or [])}
    changes = []
    for day, new_periods in new_by_day.items():
        old_periods = old_by_day.get(day, [])
        for index, new_value in enumerate(new_periods):
            old_value = old_periods[index] if index < len(old_periods) else ""
            if old_value == new_value:
                continue
            label = f"{day}, Period {index + 1}"
            changes.append(f"{label} is now Free" if new_value.strip().casefold() == "free"
                           else f"{label} changed to {new_value or 'Unassigned'}")
    old_class_set = set(old_classes or [])
    new_class_set = set(new_classes or [])
    added = sorted(new_class_set - old_class_set)
    removed = sorted(old_class_set - new_class_set)
    if added:
        changes.append("Class capabilities added: " + ", ".join(added))
    if removed:
        changes.append("Class capabilities removed: " + ", ".join(removed))
    if not changes:
        return

    details = "; ".join(changes[:8])
    for user_id in _teacher_user_ids(teacher_id):
        _safe_notify_user(
            user_id, "timetable", "Your timetable has been updated",
            "Your timetable has been updated: " + details + ("; and other changes." if len(changes) > 8 else ""),
            {"screen": "/teacher/timetable", "teacherId": teacher_id},
            "timetable-updated:" + hashlib.sha256((str(teacher_id) + details).encode()).hexdigest()[:24],
        )
    _notify_admins(
        actor_user_id, "admin", "Teacher timetable updated by another administrator",
        f"The timetable or class capabilities for {teacher_name} were updated.",
        {"screen": "/admin/teachers", "teacherId": teacher_id},
        "timetable-admin:" + hashlib.sha256((str(teacher_id) + details).encode()).hexdigest()[:24],
    )


def notify_account_created_by_name(teacher_name: str) -> None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT t.id
            FROM teachers t
            INNER JOIN users u ON u.teacher_id=t.id AND u.role='teacher'
            WHERE LOWER(t.name)=LOWER(%s)
            ORDER BY u.id DESC
            LIMIT 1
        """, (teacher_name,))
        row = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()
    if row:
        notify_account_created(int(row[0]))


def notify_account_created(teacher_id: int) -> None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, username FROM users WHERE teacher_id=%s AND role='teacher' LIMIT 1", (teacher_id,))
        row = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()
    if not row:
        return
    user_id, username = int(row[0]), str(row[1])
    _safe_notify_user(
        user_id, "security", "Your Alpha account has been created",
        f"Your Alpha Staff Portal account has been created. Your username is {username}. Contact the administrator for your initial sign-in details.",
        {"screen": "/change-password"}, f"account-created:{user_id}",
    )


def notify_password_changed(user_id: int, role: str = "teacher") -> None:
    # Administrators explicitly opted out of alerts for their own actions.
    if role == "admin":
        return
    title = "Login password changed"
    _safe_notify_user(
        user_id, "security", title,
        "Your Alpha Staff Portal login password was changed successfully. If you did not make this change, contact the administrator.",
        {"screen": "/change-password"}, f"password-changed:{user_id}:{datetime.utcnow().strftime('%Y%m%d%H%M')}",
    )


def notify_staff_password_changed(actor_user_id: int | None = None) -> None:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM users WHERE role='teacher'")
        user_ids = [int(row[0]) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()
    stamp = datetime.utcnow().strftime("%Y%m%d%H%M")
    for user_id in user_ids:
        _safe_notify_user(
            user_id, "security", "Shared staff access password changed",
            "The shared staff access password has been changed by an administrator. Use the updated password when prompted.",
            {"screen": "/teacher/today-substitutions"}, f"staff-password-changed:{user_id}:{stamp}",
        )


def list_notifications(user_id: int, filter_value: str = "all", limit: int = 100) -> dict:
    limit = max(1, min(int(limit), 100))
    where = "user_id=%s"
    params: list = [user_id]
    if filter_value == "unread":
        where += " AND read_at IS NULL"
    elif filter_value == "read":
        where += " AND read_at IS NOT NULL"
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(f"""
            SELECT id, category, title, body, data_json, created_at, read_at
            FROM mobile_notifications
            WHERE {where}
            ORDER BY created_at DESC, id DESC
            LIMIT %s
        """, tuple(params + [limit]))
        rows = cursor.fetchall()
        cursor.execute("SELECT COUNT(*) FROM mobile_notifications WHERE user_id=%s", (user_id,))
        total_count = int(cursor.fetchone()[0])
        cursor.execute("SELECT COUNT(*) FROM mobile_notifications WHERE user_id=%s AND read_at IS NULL", (user_id,))
        unread_count = int(cursor.fetchone()[0])
    finally:
        cursor.close()
        conn.close()

    items = []
    for row in rows:
        try:
            data = json.loads(row[4]) if row[4] else {}
        except (TypeError, ValueError):
            data = {}
        created_at = row[5]
        if isinstance(created_at, datetime):
            created_at = created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        read_at = row[6]
        if isinstance(read_at, datetime):
            read_at = read_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        items.append({"id": int(row[0]), "category": str(row[1]), "title": str(row[2]),
                      "body": str(row[3]), "data": data, "createdAt": str(created_at),
                      "readAt": str(read_at) if read_at else None, "isRead": read_at is not None})
    return {"notifications": items, "totalCount": total_count, "unreadCount": unread_count}


def mark_notification_read(user_id: int, notification_id: int) -> bool:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE mobile_notifications
            SET read_at=COALESCE(read_at, UTC_TIMESTAMP())
            WHERE id=%s AND user_id=%s
        """, (notification_id, user_id))
        found = cursor.rowcount > 0
        if not found:
            cursor.execute("SELECT id FROM mobile_notifications WHERE id=%s AND user_id=%s LIMIT 1",
                           (notification_id, user_id))
            found = cursor.fetchone() is not None
        conn.commit()
        return found
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def mark_all_notifications_read(user_id: int) -> int:
    conn = connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE mobile_notifications
            SET read_at=UTC_TIMESTAMP()
            WHERE user_id=%s AND read_at IS NULL
        """, (user_id,))
        count = int(cursor.rowcount)
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def _run_notification_callback(callback, args: tuple, kwargs: dict) -> None:
    """Execute one optional notification callback outside the request thread."""
    callback_name = getattr(callback, "__name__", callback.__class__.__name__)
    try:
        callback(*args, **kwargs)
    except Exception:
        logger.exception("Post-commit Alpha notification hook failed (%s)", callback_name)
    finally:
        _NOTIFICATION_QUEUE_SLOTS.release()


def safe_notification_call(callback, *args, **kwargs) -> None:
    """Queue optional notifications without delaying a committed Alpha action.

    The notification callback may perform recipient lookups and several
    notification-table writes. Those operations must not run synchronously in
    a web/mobile request after the underlying Alpha action has committed.
    Running them in a small worker pool keeps notification database activity
    isolated from the substitution workflow.

    A bounded semaphore limits running plus queued callbacks. If the queue is
    full or the executor is shutting down, the optional notification is
    skipped and logged rather than blocking or failing the school operation.
    """
    callback_name = getattr(callback, "__name__", callback.__class__.__name__)
    if not callable(callback):
        logger.error("Skipping non-callable Alpha notification hook: %r", callback)
        return

    if not _NOTIFICATION_QUEUE_SLOTS.acquire(blocking=False):
        logger.warning(
            "Skipping optional Alpha notification hook (%s): notification queue is full (%s)",
            callback_name,
            _NOTIFICATION_QUEUE_LIMIT,
        )
        return

    try:
        _NOTIFICATION_EXECUTOR.submit(_run_notification_callback, callback, args, kwargs)
    except Exception:
        _NOTIFICATION_QUEUE_SLOTS.release()
        logger.exception("Could not queue Alpha notification hook (%s)", callback_name)
