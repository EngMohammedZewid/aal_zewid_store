"""Shop settings the manager can change: program name, tax rate and receipt header."""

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
}
RECEIPT_PAPERS = ("58", "80", "A5", "A4")
TEXT_LIMITS = {"app_name": 40, "app_tagline": 60, "store_name": 80, "store_phone": 40, "store_address": 160, "receipt_footer": 200}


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
        now = _now_str()
        connection.executemany(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            [(key, value, now) for key, value in cleaned.items()],
        )
        connection.commit()
        return True, read_settings(connection.cursor())
    finally:
        connection.close()
