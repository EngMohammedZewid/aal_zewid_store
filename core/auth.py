"""Local login for the web app.

The first two accounts are created only when the users table is empty, and only
from STORE_MANAGER_PASSWORD and STORE_CASHIER_PASSWORD. There is no built-in
password. Existing accounts are left unchanged.
"""

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta

from core.db import TIMESTAMP_FORMAT, _now_str, get_connection

DEFAULT_MANAGER_USERNAME = "manager"
DEFAULT_CASHIER_USERNAME = "cashier"
PUBLISHED_PASSWORDS = frozenset({"manager123", "cashier123"})
STAGING_FIXTURE_PASSWORDS = frozenset({"staging-manager-pass", "staging-cashier-pass"})
SESSION_HOURS = 12
PBKDF2_ITERATIONS = 260000
COOKIE_NAME = "store_session"
PRODUCTION_PASSWORD_LENGTH = 12


class AccountProvisioningError(RuntimeError):
    """Startup cannot create accounts safely."""


def production_mode():
    return os.environ.get("STORE_ENV", "").strip().lower() == "production"


def _minimum_password_length():
    return PRODUCTION_PASSWORD_LENGTH if production_mode() else 4


def _production_password_rejected(password):
    if not production_mode():
        return False
    return password in (PUBLISHED_PASSWORDS | STAGING_FIXTURE_PASSWORDS)


def password_error(password):
    if len(password) < _minimum_password_length():
        return f"كلمة المرور قصيرة جداً. أقل عدد {_minimum_password_length()} حرف."
    if _production_password_rejected(password):
        return "كلمة المرور دي معروفة ومنشورة. اختار واحدة تانية."
    return None


def _explicit_password(name):
    if name not in os.environ:
        return None
    value = os.environ.get(name) or ""
    if not value.strip():
        return None
    return value


def validate_bootstrap_passwords():
    """Return the two explicit bootstrap passwords, or refuse to invent any."""
    manager_password = _explicit_password("STORE_MANAGER_PASSWORD")
    cashier_password = _explicit_password("STORE_CASHIER_PASSWORD")
    if manager_password is None or cashier_password is None:
        raise AccountProvisioningError(
            "STORE_MANAGER_PASSWORD and STORE_CASHIER_PASSWORD must be set before the first accounts are created."
        )
    if production_mode():
        forbidden = PUBLISHED_PASSWORDS | STAGING_FIXTURE_PASSWORDS
        if (
            manager_password in forbidden
            or cashier_password in forbidden
            or manager_password == cashier_password
            or len(manager_password) < PRODUCTION_PASSWORD_LENGTH
            or len(cashier_password) < PRODUCTION_PASSWORD_LENGTH
        ):
            raise AccountProvisioningError(
                "Production passwords must be unique, at least 12 characters, and must not be a published or staging password."
            )
    return manager_password, cashier_password


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password, password_hash):
    try:
        algorithm, iterations, salt, expected = password_hash.split("$", 3)
    except (AttributeError, ValueError):
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations))
    return hmac.compare_digest(digest.hex(), expected)


def _public_user(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
    }


def seed_default_users(db_path):
    """Insert the two local accounts when no users exist yet.

    A database that already has users is returned untouched. Missing passwords
    raise before any account row is inserted.
    """
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) FROM users")
        if cursor.fetchone()[0] > 0:
            return
        manager_password, cashier_password = validate_bootstrap_passwords()
        now = _now_str()
        cursor.execute(
            "INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?, ?, 'manager', 1, ?)",
            (DEFAULT_MANAGER_USERNAME, hash_password(manager_password), now),
        )
        cursor.execute(
            "INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?, ?, 'cashier', 1, ?)",
            (DEFAULT_CASHIER_USERNAME, hash_password(cashier_password), now),
        )
        conn.commit()
    finally:
        conn.close()


def authenticate(username, password, db_path):
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip(),))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row or not row["is_active"]:
        return None
    if not verify_password(password or "", row["password_hash"]):
        return None
    return _public_user(row)


def create_session(user_id, db_path):
    token = secrets.token_urlsafe(32)
    now = _now_str()
    expires_at = (datetime.now() + timedelta(hours=SESSION_HOURS)).strftime(TIMESTAMP_FORMAT)
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
    cursor.execute(
        "INSERT INTO auth_sessions (token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
        (token, user_id, expires_at, now),
    )
    conn.commit()
    conn.close()
    return token


def get_user_by_token(token, db_path):
    if not token:
        return None
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT u.*
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token = ? AND s.expires_at > ? AND u.is_active = 1
        """,
        (token, _now_str()),
    )
    row = cursor.fetchone()
    conn.close()
    return _public_user(row)


def delete_session(token, db_path):
    if not token:
        return
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
    conn.commit()
    conn.close()


def delete_user_sessions(user_id, db_path, existing_cursor=None):
    if existing_cursor is not None:
        existing_cursor.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        return
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def list_users(db_path):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users ORDER BY username")
    rows = cursor.fetchall()
    conn.close()
    return [_public_user(row) for row in rows]


def _active_manager_count(cursor, exclude_user_id=None):
    if exclude_user_id is None:
        cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'manager' AND is_active = 1")
        return cursor.fetchone()[0]
    cursor.execute(
        "SELECT COUNT(*) FROM users WHERE role = 'manager' AND is_active = 1 AND id != ?",
        (exclude_user_id,),
    )
    return cursor.fetchone()[0]


def create_user(username, password, role, db_path):
    username = (username or "").strip()
    password = password or ""
    if role not in {"manager", "cashier"}:
        return False, "الدور يجب أن يكون مديراً أو كاشير"
    if len(username) < 3:
        return False, "اسم المستخدم قصير جداً"
    rejected = password_error(password)
    if rejected:
        return False, rejected
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO users (username, password_hash, role, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
            (username, hash_password(password), role, _now_str()),
        )
        user_id = cursor.lastrowid
        conn.commit()
        return True, user_id
    except Exception:
        conn.rollback()
        return False, "اسم المستخدم مستخدم مسبقاً"
    finally:
        conn.close()


def update_user(user_id, db_path, role=None, is_active=None, password=None):
    conn = get_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            return False, "المستخدم غير موجود"
        next_role = role if role is not None else row["role"]
        next_active = row["is_active"] if is_active is None else (1 if is_active else 0)
        if next_role not in {"manager", "cashier"}:
            return False, "الدور يجب أن يكون مديراً أو كاشير"
        rejected = password_error(password) if password else None
        if rejected:
            return False, rejected
        loses_manager = row["role"] == "manager" and row["is_active"] and (next_role != "manager" or not next_active)
        if loses_manager and _active_manager_count(cursor, exclude_user_id=user_id) == 0:
            return False, "يجب أن يبقى مدير نشط واحد على الأقل"
        cursor.execute(
            "UPDATE users SET role = ?, is_active = ? WHERE id = ?",
            (next_role, next_active, user_id),
        )
        if password:
            cursor.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id))
            delete_user_sessions(user_id, db_path, existing_cursor=cursor)
        conn.commit()
        return True, "تم تحديث المستخدم"
    except Exception:
        conn.rollback()
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات"
    finally:
        conn.close()
