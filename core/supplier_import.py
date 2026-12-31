"""Add and edit suppliers from an Excel file, checked as a whole before anything is written.

A supplier is matched by name, and an empty cell keeps the saved value. Saving
plans the file again under the write lock, so it stops if the data changed
after the preview.
"""

import hashlib
import json
import re
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core.db import category_name_key, get_connection
from core.product_import import MAX_ROWS, ImportFileError, back_up, clean_text, open_book

DATA_SHEET = "المورّدين"
COLUMNS = (
    ("name", "اسم المورّد", 34),
    ("contact_person", "الشخص المسؤول", 24),
    ("phone", "الهاتف", 20),
    ("email", "البريد", 28),
    ("address", "العنوان", 40),
)
HEADERS = {key: header for key, header, _ in COLUMNS}
FIELDS = tuple(HEADERS)
# An Egyptian mobile number that Excel stored as a number, which drops its leading zero.
_MOBILE_WITHOUT_ZERO = re.compile(r"1[0125]\d{8}")


def build_workbook(db_path, include_suppliers):
    """An empty template, or every supplier ready to edit or move to another PC."""
    suppliers = []
    if include_suppliers:
        connection = get_connection(db_path)
        try:
            suppliers = [dict(row) for row in connection.execute(f"SELECT {', '.join(FIELDS)} FROM suppliers ORDER BY id")]
        finally:
            connection.close()
    return write_sheet(DATA_SHEET, COLUMNS, suppliers)


def write_sheet(title, columns, rows, help_rows=()):
    """One sheet of text columns with a header, and an optional sheet of instructions."""
    book = Workbook()
    sheet = book.active
    sheet.title = title
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "A2"
    sheet.row_dimensions[1].height = 26
    for column, (_, header, width) in enumerate(columns, start=1):
        letter = get_column_letter(column)
        sheet.column_dimensions[letter].width = width
        sheet.column_dimensions[letter].number_format = "@"  # text, so a phone keeps its leading zero
        cell = sheet.cell(1, column, header)
        cell.font = Font(name="Arial", size=11, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1E293B")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for index, row in enumerate(rows, start=2):
        for column, (key, _, _) in enumerate(columns, start=1):
            value = clean_text(row[key])
            if value:
                cell = sheet.cell(index, column, value)
                cell.data_type = "s"
                cell.number_format = "@"
                cell.font = Font(name="Arial", size=11)
    if help_rows:
        guide = book.create_sheet("تعليمات")
        guide.sheet_view.rightToLeft = True
        for letter, width in zip("ABC", (20, 80, 26)):
            guide.column_dimensions[letter].width = width
        for index, texts in enumerate(help_rows, start=1):
            for column, text in enumerate(texts, start=1):
                cell = guide.cell(index, column, text)
                cell.font = Font(name="Arial", size=11, bold=index == 1)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def _restore_mobile_zero(row, key, text, is_number):
    if key == "phone" and is_number and _MOBILE_WITHOUT_ZERO.fullmatch(text):
        text = "0" + text
        row["warnings"].append(f"Excel شال الصفر من أول الهاتف، فرجّعناه: {text}")
    return text


def read_sheet(content, title, headers, item, template, fix=None):
    """Rows of a sheet written by ``write_sheet``; the first header is the required name."""
    values, formulas = open_book(content)
    name = title if title in values.sheetnames else values.sheetnames[0]
    sheet, source = values[name], formulas[name]
    if not hasattr(sheet, "iter_rows"):
        raise ImportFileError("مفيش بيانات في الملف.")
    known = {category_name_key(header): key for key, header in headers.items()}
    columns = {}
    for cell in sheet[1]:
        key = known.get(category_name_key(cell.value))
        if key in columns:
            raise ImportFileError(f"العمود «{headers[key]}» مكرر في الملف.")
        if key:
            columns[key] = cell.column
    if "name" not in columns:
        raise ImportFileError(f"أعمدة الملف غير معروفة. استخدم {template} اللي بينزل من البرنامج.")
    rows = []
    for index in range(2, sheet.max_row + 1):
        row = {"row": index, "values": {}, "details": [], "errors": [], "warnings": []}
        for key, column in columns.items():
            cell = sheet.cell(index, column)
            value = cell.value
            if cell.data_type == "e" or (value is None and source.cell(index, column).data_type == "f"):
                row["errors"].append(f"خانة «{headers[key]}» فيها معادلة مش مقروءة. اكتب القيمة نفسها.")
                continue
            is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
            text = str(int(value)) if is_number and float(value).is_integer() else clean_text(value)
            if fix:
                text = fix(row, key, text, is_number)
            if text:
                row["values"][key] = text
        if row["values"] or row["errors"]:
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise ImportFileError(f"الملف فيه أكتر من {MAX_ROWS} {item}. قسّمه على أكتر من ملف.")
    if not rows:
        raise ImportFileError("الملف فاضي. املا السطور اللي تحت العناوين.")
    return rows


def _plan(connection, content):
    rows = read_sheet(content, DATA_SHEET, HEADERS, "مورّد", "نموذج المورّدين", _restore_mobile_zero)
    saved = {}
    for supplier in connection.execute(f"SELECT id, {', '.join(FIELDS)} FROM suppliers"):
        saved.setdefault(category_name_key(supplier["name"]), []).append(supplier)
    seen, operations = {}, []
    for row in rows:
        values, errors = row["values"], row["errors"]
        key = category_name_key(values.get("name"))
        matches = saved.get(key, []) if key else []
        operation = None
        if not key:
            errors.append("اسم المورّد مطلوب.")
        elif key in seen:
            errors.append(f"نفس المورّد موجود في سطر {seen[key]}.")
        elif len(matches) > 1:
            errors.append("فيه أكتر من مورّد متسجل بنفس الاسم، فمش معروف أنهي واحد يتعدّل.")
        seen.setdefault(key, row["row"])
        if matches:
            current = matches[0]
            changes = {field: value for field, value in values.items() if field != "name" and value != clean_text(current[field])}
            row["details"] = [f"{HEADERS[field]}: {clean_text(current[field]) or 'فاضي'} ← {value}" for field, value in changes.items()]
            if changes:
                operation = {"id": current["id"], "values": changes}
        elif key:
            if not values.get("phone"):
                errors.append("الهاتف مطلوب للمورّد الجديد.")
            row["details"] = [f"{HEADERS[field]}: {values[field]}" for field in FIELDS[1:] if field in values]
            operation = {"id": None, "values": {field: values.get(field, "") for field in FIELDS}}
        row["action"] = "error" if errors else "same" if operation is None else "update" if operation["id"] else "add"
        if operation and not errors:
            operations.append(operation)
    signature = json.dumps([hashlib.sha256(content).hexdigest(), operations], sort_keys=True, ensure_ascii=False)
    return summarize(rows, signature), operations


def summarize(rows, signature):
    """What the preview shows. The digest changes when the file or the planned changes do."""
    return {
        "digest": hashlib.sha256(signature.encode()).hexdigest(),
        "counts": {action: sum(row["action"] == action for row in rows) for action in ("add", "update", "same", "error")},
        "rows": [
            {"row": row["row"], "action": row["action"], "name": row["values"].get("name", ""), "details": row["details"], "errors": row["errors"], "warnings": row["warnings"]}
            for row in rows
            if row["action"] != "same"
        ],
    }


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
    return save_plan("suppliers", _plan, content, digest, db_path)


def save_plan(table, plan, content, digest, db_path):
    """Plan the file again under the write lock and save it to ``table``."""
    try:
        back_up(db_path)
    except Exception:
        return False, "تعذر أخذ نسخة احتياطية، فلم يتم حفظ أي تغييرات."
    connection = get_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        summary, operations = plan(connection, content)
        if summary["digest"] != digest:
            return False, "بيانات البرنامج اتغيّرت بعد المعاينة. ارفع الملف تاني وراجع المعاينة."
        if summary["counts"]["error"]:
            return False, "صلّح الأخطاء اللي في الملف الأول."
        if not operations:
            return False, "مفيش تغييرات تتحفظ."
        for operation in operations:
            fields = list(operation["values"])  # names come from the code, never from the file
            data = [operation["values"][field] for field in fields]
            if operation["id"] is None:
                connection.execute(f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})", data)
            else:
                connection.execute(f"UPDATE {table} SET {', '.join(f'{field}=?' for field in fields)} WHERE id=?", [*data, operation["id"]])
        connection.commit()
        return True, {"added": summary["counts"]["add"], "updated": summary["counts"]["update"]}
    except ImportFileError as error:
        return False, str(error)
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.rollback()
        connection.close()
