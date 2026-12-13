"""Read-only audit for teacher accounts still using the known default password.

Run from this directory after configuring the same TIDB_* environment
variables used by database.py:
    python audit_default_teacher_passwords.py

This script never prints password hashes or changes database records.
"""

import database as db

DEFAULT_PASSWORD = "teacher@123"


def main():
    conn = db.connect_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT u.id, u.username, t.name, u.password
            FROM users AS u
            LEFT JOIN teachers AS t ON t.id = u.teacher_id
            WHERE u.role = 'teacher'
            ORDER BY u.username
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    matches = []
    legacy_count = 0
    for user_id, username, teacher_name, stored_password in rows:
        if stored_password and not str(stored_password).startswith(db._HASH_PREFIXES):
            legacy_count += 1
        if db.verify_password(stored_password, DEFAULT_PASSWORD)[0]:
            matches.append((user_id, username, teacher_name))

    print(f"Teacher accounts checked: {len(rows)}")
    print(f"Legacy plaintext password records remaining: {legacy_count}")
    print(f"Accounts matching the known default password: {len(matches)}")
    if matches:
        print("Matching accounts (ID | username | teacher name):")
        for user_id, username, teacher_name in matches:
            print(f"{user_id} | {username} | {teacher_name or '(no teacher record)'}")
    else:
        print("No teacher accounts matched the known default password.")
    print("READ-ONLY AUDIT: no database rows were modified.")


if __name__ == "__main__":
    main()
