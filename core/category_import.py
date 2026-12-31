"""Add and edit product categories from an Excel file, checked as a whole before anything is written.

A category is matched by name, and an empty cell keeps the saved value. The
rules are the same as in the categories window.
"""

import hashlib
import json

from core.db import _column_exists, _validate_category_fields, category_name_key, get_connection
from core.phase6_catalog import highest_category_sequences, normalize_category_code
from core.product_import import ImportFileError, clean_text
from core.supplier_import import read_sheet, save_plan, summarize, write_sheet

DATA_SHEET = "التصنيفات"
COLUMNS = (
    ("name", "اسم التصنيف", 34),
    ("code", "الرمز", 14),
    ("description", "الوصف", 50),
)
HEADERS = {key: header for key, header, _ in COLUMNS}
FIELDS = tuple(HEADERS)
HELP = (
    ("العمود", "المطلوب", "مثال"),
    (HEADERS["name"], "مطلوب، ومن غير تكرار. لو الاسم موجود في البرنامج بياناته بتتعدّل، ولو جديد بيتضاف.", "أكواب مشروبات"),
    (HEADERS["code"], "اختياري: من 1 إلى 10 حروف إنجليزي، ومن غير تكرار. أكواد المنتجات الجديدة بتبدأ بيه.", "CUP"),
    (HEADERS["description"], "اختياري.", "أكواب ورق وبلاستيك"),
)


def _load(connection):
    code = "code" if _column_exists(connection.cursor(), "categories", "code") else "NULL AS code"
    return [dict(row) for row in connection.execute(f"SELECT id, name, {code}, description FROM categories ORDER BY id")]


def build_workbook(db_path, include_categories):
    """An empty template, or every category ready to edit or move to another PC."""
    categories = []
    if include_categories:
        connection = get_connection(db_path)
        try:
            categories = [category for category in _load(connection) if clean_text(category["name"])]
        finally:
            connection.close()
    return write_sheet(DATA_SHEET, COLUMNS, categories, HELP)


def _plan(connection, content):
    rows = read_sheet(content, DATA_SHEET, HEADERS, "تصنيف", "نموذج التصنيفات")
    cursor = connection.cursor()
    has_code = _column_exists(cursor, "categories", "code")
    categories = _load(connection)
    saved = {}
    for category in categories:
        saved.setdefault(category_name_key(category["name"]), []).append(category)
    code_owner = {category["code"]: category for category in categories if category["code"]}
    highest = highest_category_sequences(cursor, list(code_owner))
    seen, seen_codes, operations = {}, {}, []
    for row in rows:
        values, errors = row["values"], row["errors"]
        key = category_name_key(values.get("name"))
        matches = saved.get(key, []) if key else []
        current = matches[0] if matches else None
        operation = None
        if not key:
            errors.append("اسم التصنيف مطلوب.")
        else:
            if key in seen:
                errors.append(f"نفس التصنيف موجود في سطر {seen[key]}.")
            elif len(matches) > 1:
                errors.append("فيه أكتر من تصنيف متسجل بنفس الاسم، فمش معروف أنهي واحد يتعدّل.")
            seen.setdefault(key, row["row"])
            _, error = _validate_category_fields(values["name"], values.get("description"), values.get("code"))
            if error:
                errors.append(error)
        code = normalize_category_code(values["code"]) if "code" in values else None
        if code:
            values["code"] = code
            owner = code_owner.get(code)
            old_code = current["code"] if current else None
            if not has_code:
                errors.append("رمز التصنيف غير متاح في قاعدة البيانات هذه.")
            if code in seen_codes:
                errors.append(f"الرمز «{code}» مكرر في سطر {seen_codes[code]}.")
            seen_codes.setdefault(code, row["row"])
            if owner and owner is not current:
                errors.append(f"الرمز «{code}» مستخدم في تصنيف «{owner['name']}».")
            elif old_code and old_code != code and highest[old_code] > 0:
                errors.append(f"لا يمكن تغيير الرمز «{old_code}» لأن منتجات لها SKU مولّد منه.")
        if current:
            changes = {field: values[field] for field in FIELDS[1:] if field in values and values[field] != clean_text(current[field])}
            row["details"] = [f"{HEADERS[field]}: {clean_text(current[field]) or 'فاضي'} ← {value}" for field, value in changes.items()]
            if changes:
                operation = {"id": current["id"], "values": changes}
        elif key:
            row["details"] = [f"{HEADERS[field]}: {values[field]}" for field in FIELDS[1:] if field in values]
            new = {"name": values["name"], "description": values.get("description", "")}
            operation = {"id": None, "values": {**new, "code": code} if code else new}
        row["action"] = "error" if errors else "same" if operation is None else "update" if operation["id"] else "add"
        if operation and not errors:
            operations.append(operation)
    signature = json.dumps([hashlib.sha256(content).hexdigest(), operations], sort_keys=True, ensure_ascii=False)
    return summarize(rows, signature), operations


def preview_import(content, db_path):
    connection = get_connection(db_path)
    try:
        return True, _plan(connection, content)[0]
    except ImportFileError as error:
        return False, str(error)
    finally:
        connection.close()


def apply_import(content, digest, db_path):
    """Save the previewed changes, all or nothing."""
    return save_plan("categories", _plan, content, digest, db_path)
