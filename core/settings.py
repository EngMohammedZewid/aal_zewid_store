"""Shop settings the manager can change: program name, tax rate and receipt header."""

import base64
from decimal import Decimal, InvalidOperation

from core.db import _now_str, _table_exists, get_connection

DEFAULTS = {
    "app_name": "إدارة المتجر",
    "app_tagline": "نظام الإدارة الاحترافي",
    "tax_percent": "8",
    "store_name": "",
    "store_phone": "",
    "store_address": "",
    "receipt_footer": "شكراً لزيارتكم",
    "receipt_paper": "A5",
    "receipt_logo": "1",
}
RECEIPT_PAPERS = ("58", "80", "A5", "A4")
TEXT_LIMITS = {"app_name": 40, "app_tagline": 60, "store_name": 80, "store_phone": 40, "store_address": 160, "receipt_footer": 200}

# Kept in the database, so every backup includes it. It is not part of DEFAULTS because of its size.
# The print logo is optional: a dark logo made for the screen would use a lot of ink on paper.
LOGO_KEYS = {"screen": "logo_png", "print": "logo_print_png"}
LOGO_MAX_BYTES = 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def read_settings(cursor):
    settings = dict(DEFAULTS)
    if _table_exists(cursor, "app_settings"):
        cursor.execute("SELECT key, value FROM app_settings")
        settings.update({row["key"]: row["value"] for row in cursor.fetchall() if row["key"] in DEFAULTS})
    return settings


def get_settings(db_path):
    connection = get_connection(db_path)
    try:
        return read_settings(connection.cursor())
    finally:
        connection.close()


def tax_rate(settings):
    """8 percent is returned as 0.08."""
    return Decimal(settings["tax_percent"]) / 100


def _clean_percent(value):
    try:
        percent = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not percent.is_finite() or not 0 <= percent <= 100 or percent != percent.quantize(Decimal("0.01")):
        return None
    text = format(percent, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def _store(connection, values):
    now = _now_str()
    connection.executemany(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        [(key, value, now) for key, value in values.items()],
    )
    connection.commit()


def get_branding(db_path):
    """What the sign-in page may show without a login: the name, the tagline and the logos."""
    connection = get_connection(db_path)
    try:
        settings = read_settings(connection.cursor())
        saved = {row["key"]: row["value"] for row in connection.execute("SELECT key, value FROM app_settings WHERE key IN (?, ?)", tuple(LOGO_KEYS.values()))}
    finally:
        connection.close()
    logos = {kind: f"data:image/png;base64,{saved[key]}" if key in saved else None for kind, key in LOGO_KEYS.items()}
    return {
        "app_name": settings["app_name"],
        "app_tagline": settings["app_tagline"],
        "logo": logos["screen"],
        "print_logo": logos["print"],
    }


def save_logo(content, db_path, kind="screen"):
    """Keep a PNG as the shop's logo, or remove it when ``content`` is None."""
    if kind not in LOGO_KEYS:
        return False, "نوع اللوجو غير معروف."
    if content is not None and not content.startswith(PNG_SIGNATURE):
        return False, "اللوجو لازم يكون صورة PNG."
    if content is not None and len(content) > LOGO_MAX_BYTES:
        return False, "صورة اللوجو أكبر من 1 ميجا."
    connection = get_connection(db_path)
    try:
        if content is None:
            connection.execute("DELETE FROM app_settings WHERE key=?", (LOGO_KEYS[kind],))
            connection.commit()
        else:
            _store(connection, {LOGO_KEYS[kind]: base64.b64encode(content).decode("ascii")})
        return True, {"saved": content is not None}
    finally:
        connection.close()


def save_settings(changes, db_path):
    """Save the given keys. Existing invoices keep the tax they were issued with."""
    cleaned = {}
    for key, value in changes.items():
        if key == "tax_percent":
            cleaned[key] = _clean_percent(value)
            if cleaned[key] is None:
                return False, "نسبة الضريبة رقم من 0 إلى 100، بحد أقصى خانتين عشريتين."
        elif key == "receipt_paper":
            if value not in RECEIPT_PAPERS:
                return False, "مقاس ورق الفاتورة غير معروف."
            cleaned[key] = value
        elif key == "receipt_logo":
            if value not in ("0", "1"):
                return False, "اختيار طباعة اللوجو غير صحيح."
            cleaned[key] = value
        elif key in TEXT_LIMITS:
            cleaned[key] = str(value).strip()
            if len(cleaned[key]) > TEXT_LIMITS[key]:
                return False, f"النص أطول من {TEXT_LIMITS[key]} حرفاً."
            if key == "app_name" and not cleaned[key]:
                cleaned[key] = DEFAULTS[key]
        else:
            return False, "إعداد غير معروف."
    connection = get_connection(db_path)
    try:
        _store(connection, cleaned)
        return True, read_settings(connection.cursor())
    finally:
        connection.close()
