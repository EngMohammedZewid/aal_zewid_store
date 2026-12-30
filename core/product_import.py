"""Add and edit products from an Excel file.

A file is checked as a whole before anything is written. The preview returns a
digest of the planned changes; saving plans again under the write lock and
refuses to continue if the shop data changed in between. Everything is saved in
one transaction, after a database backup.

An exported file carries the original values in a hidden sheet, so only cells
the user edited count as changes. A sale made after the download is not undone
by uploading the file.
"""

import hashlib
import json
import re
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from core.backup import backup_directory, copy_database
from core.db import (
    CATEGORY_NAME_MAX_LENGTH,
    _begin_legacy_stock_write,
    _column_exists,
    _now_str,
    _parse_count_field,
    _parse_money_field,
    _save_unit_rows,
    _validate_product_input,
    category_name_key,
    get_connection,
    insert_product,
    round_amount,
)
from core.investors import apply_product_change, product_state
from core.phase6_catalog import highest_category_sequences, next_sku_for_code, normalize_category_code

MAX_BYTES = 5 * 1024 * 1024
MAX_UNPACKED_BYTES = 60 * 1024 * 1024
MAX_ROWS = 3000
KEEP_IMPORT_BACKUPS = 10
DEFAULT_SKU_PREFIX = "P"
DEFAULT_REORDER_LEVEL = 5

DATA_SHEET = "المنتجات"
HELP_SHEET = "تعليمات"
ORIGINAL_SHEET = "_original"
LIST_SHEET = "_lists"

# Same names as UNIT_OPTIONS in frontend/src/constants.ts.
UNIT_LABELS = {
    "Piece": "قطعة",
    "Pack": "باكو",
    "Sleeve": "عمود",
    "Dozen": "دستة",
    "Box": "علبة",
    "Carton": "كرتونة",
    "Sheet": "لوح",
    "Kilogram": "كيلوغرام",
    "Meter": "متر",
}

COLUMNS = (
    ("sku", "SKU", 14),
    ("name", "اسم المنتج", 38),
    ("category", "الفئة", 24),
    ("category_code", "رمز الفئة", 12),
    ("cost", "تكلفة القطعة", 14),
    ("price", "سعر بيع القطعة", 15),
    ("stock", "الكمية بالقطعة", 15),
    ("reorder", "حد التنبيه", 12),
    ("supplier", "المورّد", 20),
    ("unit1", "وحدة أكبر 1", 13),
    ("pieces1", "عدد القطع في وحدة 1", 19),
    ("unit_price1", "سعر بيع وحدة 1", 16),
    ("unit2", "وحدة أكبر 2", 13),
    ("pieces2", "عدد القطع في وحدة 2", 19),
    ("unit_price2", "سعر بيع وحدة 2", 16),
    ("investor", "الممول", 20),
)
HEADERS = {key: header for key, header, _ in COLUMNS}
NUMBERS = {"cost", "price", "stock", "reorder", "pieces1", "unit_price1", "pieces2", "unit_price2"}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")
_THOUSANDS = re.compile(r"\d{1,3}(,\d{3})+(\.\d+)?")
_SKU_PREFIX = re.compile(r"([A-Z]{1,10})\d{4}")


class ImportFileError(ValueError):
    """The file as a whole cannot be read. The message is shown to the user."""


# ---------------------------------------------------------------- shop state


def _load_shop(cursor):
    code_column = "code" if _column_exists(cursor, "categories", "code") else "NULL AS code"
    categories = [dict(row) for row in cursor.execute(f"SELECT id, name, {code_column} FROM categories")]
    suppliers = [dict(row) for row in cursor.execute("SELECT id, name FROM suppliers ORDER BY id")]
    category_by_id = {row["id"]: row for row in categories}
    supplier_by_id = {row["id"]: row for row in suppliers}
    units = {}
    for row in cursor.execute(
        """
        SELECT pu.product_id, u.name, pu.pieces_per_unit, pu.selling_price
        FROM product_units pu JOIN units u ON u.id = pu.unit_id
        WHERE pu.is_active = 1 AND pu.pieces_per_unit <> 1
        ORDER BY pu.pieces_per_unit, pu.id
        """
    ):
        units.setdefault(row["product_id"], {})[row["name"]] = {
            "pieces": _number(row["pieces_per_unit"]),
            "price": _number(row["selling_price"]),
        }
    investors = [dict(row) for row in cursor.execute("SELECT id, name FROM investors ORDER BY id")]
    owners = {
        row["product_id"]: row
        for row in cursor.execute("SELECT e.product_id, e.is_service, i.name FROM product_extras e LEFT JOIN investors i ON i.id = e.investor_id")
    }
    products = []
    for row in cursor.execute("SELECT * FROM products ORDER BY id"):
        owner = owners.get(row["id"])
        category = category_by_id.get(row["category_id"])
        supplier = supplier_by_id.get(row["supplier_id"])
        products.append({
            "id": row["id"],
            "sku": str(row["sku"]),
            "name": clean_text(row["name"]),
            "category_id": row["category_id"],
            "supplier_id": row["supplier_id"],
            "category": clean_text(category["name"]) if category else "",
            "category_code": (category["code"] or "") if category else "",
            "supplier": clean_text(supplier["name"]) if supplier else "",
            "cost": _number(row["cost_price"]),
            "price": _number(row["selling_price"]),
            "stock": _number(row["stock_quantity"]),
            "reorder": _number(row["reorder_level"]),
            "units": units.get(row["id"], {}),
            "investor": clean_text(owner["name"]) if owner else "",
            "is_service": bool(owner and owner["is_service"]),
        })
    return {"products": products, "categories": categories, "suppliers": suppliers, "investors": investors}


def clean_text(value):
    return " ".join(str(value if value is not None else "").split())


def _number(value):
    """A Decimal for a readable number, otherwise the cleaned text for an error message."""
    if value is None or isinstance(value, bool):
        return None if value is None else str(value)
    text = clean_text(value).translate(_DIGITS)
    if not text:
        return None
    if _THOUSANDS.fullmatch(text):
        text = text.replace(",", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    return number if number.is_finite() else text


def _plain(number):
    if not isinstance(number, Decimal):
        return "" if number is None else str(number)
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _label(unit_name):
    return UNIT_LABELS.get(unit_name, unit_name)


def _unit_name(label):
    key = category_name_key(label)
    for name, text in UNIT_LABELS.items():
        if key in (category_name_key(text), name.casefold()):
            return name
    return None


# ---------------------------------------------------------------- writing files


def _row_values(product):
    values = {key: product[key] for key in ("sku", "name", "category", "category_code", "cost", "price", "stock", "reorder", "supplier", "investor")}
    for slot, (name, unit) in enumerate(list(product["units"].items())[:2], start=1):
        values.update({f"unit{slot}": _label(name), f"pieces{slot}": unit["pieces"], f"unit_price{slot}": unit["price"]})
    return values


def _write_rows(sheet, products):
    for index, product in enumerate(products, start=2):
        values = _row_values(product)
        for column, (key, _, _) in enumerate(COLUMNS, start=1):
            value = values.get(key)
            if value in (None, ""):
                continue
            cell = sheet.cell(index, column)
            if isinstance(value, Decimal):
                cell.value = int(value) if value == value.to_integral_value() else float(value)
            else:
                cell.value = value
                cell.data_type = "s"  # a name starting with = stays text


def build_workbook(db_path, include_products):
    """An empty template, or every product ready to edit."""
    connection = get_connection(db_path)
    try:
        shop = _load_shop(connection.cursor())
    finally:
        connection.close()
    book = Workbook()
    font = Font(name="Arial", size=11)
    bold = Font(name="Arial", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1E293B")

    sheet = book.active
    sheet.title = DATA_SHEET
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "C2"
    for column, (_, header, width) in enumerate(COLUMNS, start=1):
        cell = sheet.cell(1, column, header)
        cell.font, cell.fill = bold, header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.row_dimensions[1].height = 32
    products = shop["products"] if include_products else []
    _write_rows(sheet, products)
    for row in sheet.iter_rows(min_row=2, max_row=len(products) + 1):
        for cell in row:
            cell.font = font

    lists = book.create_sheet(LIST_SHEET)
    lists.sheet_state = "hidden"
    names = {
        "category": sorted({clean_text(row["name"]) for row in shop["categories"]} - {""}),
        "supplier": sorted({clean_text(row["name"]) for row in shop["suppliers"]} - {""}),
        "investor": sorted(clean_text(row["name"]) for row in shop["investors"]),
        "unit": [label for name, label in UNIT_LABELS.items() if name != "Piece"],
    }
    for column, (kind, values) in enumerate(names.items(), start=1):
        for index, value in enumerate(values, start=1):
            lists.cell(index, column, value).data_type = "s"
        if not values:
            continue
        letter = get_column_letter(column)
        # A new category may be typed, so only units, suppliers and investors are limited to the list.
        rule = DataValidation(
            type="list",
            formula1=f"'{LIST_SHEET}'!${letter}$1:${letter}${len(values)}",
            allow_blank=True,
            showErrorMessage=kind != "category",
            errorTitle="قيمة غير معروفة",
            error="اختار من القائمة.",
        )
        sheet.add_data_validation(rule)
        for position, (key, _, _) in enumerate(COLUMNS, start=1):
            if key == kind or (kind == "unit" and key in ("unit1", "unit2")):
                target = get_column_letter(position)
                rule.add(f"{target}2:{target}{MAX_ROWS + 1}")

    if include_products:
        original = book.create_sheet(ORIGINAL_SHEET)
        original.sheet_state = "hidden"
        original.append([header for _, header, _ in COLUMNS])
        _write_rows(original, products)

    _write_help(book, font, bold, header_fill)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def _write_help(book, font, bold, fill):
    sheet = book.create_sheet(HELP_SHEET)
    sheet.sheet_view.rightToLeft = True
    sheet.column_dimensions["A"].width = 26
    sheet.column_dimensions["B"].width = 78
    sheet.column_dimensions["C"].width = 24
    rows = [
        ("العمود", "تكتب فيه إيه", "مثال"),
        (HEADERS["sku"], "سيبه فاضي للمنتج الجديد وهيطلع لوحده. لو مكتوب وموجود في البرنامج، السطر بيعدّل المنتج ده.", ""),
        (HEADERS["name"], "مطلوب للمنتج الجديد.", "كوب 12 أونز"),
        (HEADERS["category"], "مطلوبة للمنتج الجديد. لو مش موجودة هتتعمل لوحدها.", "أكواب مشروبات"),
        (HEADERS["category_code"], "اختياري، للفئة الجديدة بس: حروف إنجليزي بيبدأ بيها الـ SKU.", "CUP"),
        (HEADERS["cost"], "مطلوبة للمنتج الجديد، بالجنيه. بتتقرّب لخانتين عشريتين.", 1.2),
        (HEADERS["price"], "مطلوب للمنتج الجديد، بالجنيه.", 1.5),
        (HEADERS["stock"], "إجمالي الكمية الموجودة في المحل بالقطعة، مش الزيادة. فاضية للمنتج الجديد = 0.", 2000),
        (HEADERS["reorder"], "اختياري. فاضي للمنتج الجديد = 5.", 100),
        (HEADERS["supplier"], "اختياري. لازم يكون متسجل في البرنامج الأول.", ""),
        (HEADERS["unit1"], "اختياري، لو بتبيع بوحدة أكبر من القطعة.", "كرتونة"),
        (HEADERS["pieces1"], "مطلوب لو كتبت الوحدة.", 1000),
        (HEADERS["unit_price1"], "فاضي للوحدة الجديدة = سعر القطعة × عدد القطع.", 1400),
        ("وحدة أكبر 2", "زي وحدة 1، لو بتبيع بوحدتين (عمود وكرتونة مثلاً).", ""),
        (HEADERS["investor"], "اختياري: المنتج اتشرى بفلوس مين. لازم يكون متسجل في صفحة الممولين الأول.", ""),
        ("", "", ""),
        ("ملاحظات", "المثال اللي في العمود التالت للتوضيح بس. اكتب منتجاتك في شيت «المنتجات»، كل منتج في سطر.", ""),
        ("", "الخانة الفاضية في منتج موجود معناها: سيب القيمة زي ما هي. ومسح السطر مش بيمسح المنتج.", ""),
        ("", "قبل الحفظ البرنامج هيعرض عليك كل اللي هيتغيّر.", ""),
    ]
    for index, row in enumerate(rows, start=1):
        for column, value in enumerate(row, start=1):
            cell = sheet.cell(index, column, value)
            cell.font = bold if index == 1 else font
            cell.alignment = Alignment(horizontal="right", vertical="top", wrap_text=True)
            if index == 1:
                cell.fill = fill


# ---------------------------------------------------------------- reading files


def _open(content, data_only):
    return load_workbook(BytesIO(content), data_only=data_only)


def _header_columns(sheet):
    known = {category_name_key(header): key for key, header, _ in COLUMNS}
    found = {}
    for cell in sheet[1]:
        key = known.get(category_name_key(cell.value))
        if key is None:
            continue
        if key in found:
            raise ImportFileError(f"العمود «{HEADERS[key]}» مكرر في الملف.")
        found[key] = cell.column
    return found


def _sheet_rows(sheet, formulas=None):
    """Return ``[(row number, values, unreadable cell errors)]`` for the rows that are not empty."""
    columns = _header_columns(sheet)
    rows = []
    for index in range(2, sheet.max_row + 1):
        values, errors = {}, []
        for key, column in columns.items():
            cell = sheet.cell(index, column)
            value = cell.value
            if cell.data_type == "e":
                errors.append(f"خانة «{HEADERS[key]}» فيها خطأ معادلة.")
                value = None
            elif value is None and formulas is not None and formulas.cell(index, column).data_type == "f":
                errors.append(f"خانة «{HEADERS[key]}» فيها معادلة نتيجتها مش محفوظة. افتح الملف في Excel واحفظه.")
            if key in NUMBERS:
                value = _number(value)
            elif isinstance(value, float) and value.is_integer():
                value = str(int(value))
            else:
                value = clean_text(value)
            if value not in (None, ""):
                values[key] = value
        if values or errors:
            rows.append((index, values, errors))
            if len(rows) > MAX_ROWS:
                raise ImportFileError(f"الملف فيه أكتر من {MAX_ROWS} منتج. قسّمه على أكتر من ملف.")
    return columns, rows


def open_book(content):
    """Open an uploaded workbook twice: with the saved values, and with the formulas."""
    if not content:
        raise ImportFileError("الملف فاضي.")
    if len(content) > MAX_BYTES:
        raise ImportFileError("الملف أكبر من 5 ميجا.")
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise ImportFileError("الملف أكبر من المسموح.")
        return _open(content, True), _open(content, False)
    except ImportFileError:
        raise
    except Exception as error:  # openpyxl raises many types for a damaged file
        raise ImportFileError("تعذر قراءة الملف. احفظه من Excel بصيغة xlsx وجرّب تاني.") from error


def read_file(content):
    values, formulas = open_book(content)
    name = DATA_SHEET if DATA_SHEET in values.sheetnames else values.sheetnames[0]
    sheet = values[name]
    if not hasattr(sheet, "iter_rows") or sheet.max_row < 1:
        raise ImportFileError("مفيش بيانات في الملف.")
    columns, rows = _sheet_rows(sheet, formulas[name])
    if "sku" not in columns and "name" not in columns:
        raise ImportFileError("أعمدة الملف غير معروفة. استخدم النموذج اللي بينزل من البرنامج.")
    if not rows:
        raise ImportFileError("مفيش منتجات في الملف.")
    originals = {}
    if ORIGINAL_SHEET in values.sheetnames:
        originals = {row["sku"]: row for _, row, _ in _sheet_rows(values[ORIGINAL_SHEET])[1] if row.get("sku")}
    return rows, originals


# ---------------------------------------------------------------- planning


def _check_number(row, key, value):
    """Clean one number and note its error or rounding on the row."""
    parse = _parse_count_field if key in ("stock", "reorder", "pieces1", "pieces2") else _parse_money_field
    cleaned, error = parse(value, HEADERS[key])
    if error:
        row["errors"].append(error)
        return None
    if parse is _parse_money_field and Decimal(str(cleaned)) != value:
        row["warnings"].append(f"{HEADERS[key]} {_plain(value)} هتتقرّب إلى {_plain(Decimal(str(cleaned)))}.")
    return cleaned


def _read_units(row, values):
    """Return the larger units written on the row as ``{name: {pieces, price}}``."""
    units = {}
    for slot in ("1", "2"):
        label, pieces, price = values.get("unit" + slot), values.get("pieces" + slot), values.get("unit_price" + slot)
        if not label:
            if pieces is not None or price is not None:
                row["errors"].append(f"اكتب اسم «{HEADERS['unit' + slot]}».")
            continue
        name = _unit_name(label)
        if name is None:
            row["errors"].append(f"الوحدة «{label}» غير معروفة. اختار من القائمة.")
            continue
        if name == "Piece":
            row["errors"].append("القطعة هي الوحدة الأساسية. اكتب وحدة أكبر منها.")
            continue
        if name in units:
            row["errors"].append(f"الوحدة «{label}» مكررة في نفس السطر.")
            continue
        pieces_written = pieces is not None
        if pieces_written:
            pieces = _check_number(row, "pieces" + slot, pieces)
            if pieces is not None and pieces < 2:
                row["errors"].append(f"{HEADERS['pieces' + slot]} لازم يكون 2 أو أكتر.")
        if price is not None:
            price = _check_number(row, "unit_price" + slot, price)
        units[name] = {"pieces": pieces, "price": price, "pieces_header": HEADERS["pieces" + slot], "pieces_written": pieces_written}
    return units


class _Planner:
    def __init__(self, cursor, rows, originals):
        self.cursor = cursor
        self.rows = rows
        self.originals = originals
        shop = _load_shop(cursor)
        self.products = {}
        for product in shop["products"]:
            self.products.setdefault(product["sku"].casefold(), []).append(product)
        self.names = {category_name_key(product["name"]): product for product in shop["products"]}
        self.categories = {category_name_key(row["name"]): row for row in shop["categories"] if clean_text(row["name"])}
        self.suppliers = {category_name_key(row["name"]): row for row in reversed(shop["suppliers"])}
        self.investors = {category_name_key(row["name"]): row for row in shop["investors"]}
        self.codes = {row["code"] for row in shop["categories"] if row["code"]}
        self.new_categories = {}
        self.taken = set(self.products)
        self.taken.update(values["sku"].casefold() for _, values, _ in rows if values.get("sku"))
        self.sequences = {}
        self.category_prefix = {}
        counts = {}
        for product in shop["products"]:
            match = _SKU_PREFIX.fullmatch(product["sku"])
            if match and product["category_id"] is not None:
                key = (product["category_id"], match[1])
                counts[key] = counts.get(key, 0) + 1
        for (category_id, prefix), _ in sorted(counts.items(), key=lambda item: item[1]):
            self.category_prefix[category_id] = prefix

    def _find(self, sku):
        """Match the exact SKU first: older products may have SKUs that differ only in letter case."""
        matches = self.products.get(sku.casefold(), [])
        exact = [product for product in matches if product["sku"] == sku]
        return exact[0] if exact else matches[0] if len(matches) == 1 else None

    def plan(self):
        seen_skus, seen_names, results = {}, {}, []
        for number, values, errors in self.rows:
            row = {"row": number, "sku": values.get("sku", ""), "name": values.get("name", ""), "errors": list(errors), "warnings": [], "details": [], "operation": None}
            results.append(row)
            product = self._find(row["sku"]) if row["sku"] else None
            sku_key = product["sku"] if product else row["sku"].casefold()
            if sku_key and sku_key in seen_skus:
                row["errors"].append(f"نفس الـ SKU موجود في سطر {seen_skus[sku_key]}.")
            elif sku_key:
                seen_skus[sku_key] = number
            name_key = category_name_key(row["name"] or (product["name"] if product else ""))
            # Existing products may already share a name; only a new one must be unique.
            if product is None and name_key and name_key in seen_names:
                row["errors"].append(f"نفس اسم المنتج موجود في سطر {seen_names[name_key]}.")
            elif name_key:
                seen_names[name_key] = number
            if product is not None:
                self._plan_update(row, values, product)
            else:
                self._plan_new(row, values, name_key)
            row["action"] = "error" if row["errors"] else row.pop("kind")
            row.pop("kind", None)
        return results

    def _category(self, row, values):
        name = values["category"]
        key, code = category_name_key(name), values.get("category_code")
        existing = self.categories.get(key)
        if existing is not None:
            if code and normalize_category_code(code) != existing["code"]:
                row["warnings"].append("رمز الفئة الموجودة ما بيتغيّرش من الملف.")
            return {"id": existing["id"], "key": key, "name": clean_text(existing["name"])}
        if len(name) > CATEGORY_NAME_MAX_LENGTH:
            row["errors"].append(f"اسم الفئة أطول من {CATEGORY_NAME_MAX_LENGTH} حرفاً.")
            return None
        clean_code = normalize_category_code(code) if code else None
        if code and clean_code is None:
            row["errors"].append("رمز الفئة لازم يكون حروف إنجليزي من 1 إلى 10.")
            return None
        planned = self.new_categories.setdefault(key, {"name": name, "code": None})
        if clean_code and clean_code != planned["code"]:
            if planned["code"]:
                row["errors"].append(f"الفئة «{name}» مكتوب لها رمزين مختلفين.")
            elif clean_code in self.codes:
                row["errors"].append(f"رمز الفئة «{clean_code}» مستخدم لفئة تانية.")
            else:
                planned["code"] = clean_code
                self.codes.add(clean_code)
        return {"id": None, "key": key, "name": planned["name"]}

    def _supplier(self, row, name):
        supplier = self.suppliers.get(category_name_key(name))
        if supplier is None:
            row["errors"].append(f"المورّد «{name}» غير موجود. ضيفه من صفحة المورّدين الأول.")
        return supplier

    def _investor(self, row, name):
        investor = self.investors.get(category_name_key(name))
        if investor is None:
            row["errors"].append(f"الممول «{name}» غير موجود. ضيفه من صفحة الممولين الأول.")
        return investor

    def _next_sku(self, row, category):
        existing = self.categories.get(category["key"])
        if existing is not None:
            prefix = normalize_category_code(existing["code"]) or self.category_prefix.get(existing["id"])
        else:
            prefix = self.new_categories[category["key"]]["code"]
        prefix = prefix or DEFAULT_SKU_PREFIX
        if prefix not in self.sequences:
            self.sequences[prefix] = highest_category_sequences(self.cursor, [prefix])[prefix]
        while True:
            sku = next_sku_for_code(prefix, self.sequences[prefix])
            if sku is None:
                row["errors"].append("تسلسل الـ SKU للفئة دي اكتمل. اكتب SKU بإيدك.")
                return ""
            self.sequences[prefix] += 1
            if sku.casefold() not in self.taken:
                self.taken.add(sku.casefold())
                return sku

    def _plan_new(self, row, values, name_key):
        row["kind"] = "add"
        clash = self.names.get(name_key) if name_key else None
        if clash is not None:
            row["errors"].append(f"المنتج موجود بالفعل. لو عايز تعدّله اكتب الـ SKU بتاعه: {clash['sku']}.")
        for key in ("name", "category", "cost", "price"):
            if key not in values:
                row["errors"].append(f"«{HEADERS[key]}» مطلوب للمنتج الجديد.")
        numbers = {"stock": 0, "reorder": DEFAULT_REORDER_LEVEL}
        for key in ("cost", "price", "stock", "reorder"):
            if key in values:
                numbers[key] = _check_number(row, key, values[key])
        category = self._category(row, values) if "category" in values else None
        supplier = self._supplier(row, values["supplier"]) if "supplier" in values else None
        investor = self._investor(row, values["investor"]) if "investor" in values else None
        units = _read_units(row, values)
        for name, unit in units.items():
            if not unit["pieces_written"]:
                row["errors"].append(f"اكتب {unit['pieces_header']} ({_label(name)}).")
        if row["errors"]:
            return
        fields, error = _validate_product_input(
            self.cursor, None, row["sku"], row["name"], None, None, numbers["cost"], numbers["price"], numbers["stock"], numbers["reorder"], sku_required=False
        )
        if error:
            row["errors"].append(error)
            return
        row["sku"] = fields["sku"] or self._next_sku(row, category)
        if row["errors"]:
            return
        for unit in units.values():
            if unit["price"] is None:
                unit["price"] = round_amount(Decimal(str(numbers["price"])) * unit["pieces"])
        self._price_warnings(row, numbers["cost"], numbers["price"], units)
        row["details"] = [
            f"الفئة: {category['name']}",
            f"التكلفة: {_plain(_number(numbers['cost']))}",
            f"البيع: {_plain(_number(numbers['price']))}",
            f"الكمية: {numbers['stock']}",
            *(f"{_label(name)} ({unit['pieces']} قطعة): {_plain(_number(unit['price']))}" for name, unit in units.items()),
            *([f"الممول: {investor['name']}"] if investor else []),
        ]
        row["operation"] = {
            "type": "add",
            "sku": row["sku"],
            "name": fields["name"],
            "category_key": category["key"],
            "supplier_id": supplier["id"] if supplier else None,
            "investor_id": investor["id"] if investor else None,
            **numbers,
            "units": {name: {"pieces": unit["pieces"], "price": unit["price"]} for name, unit in units.items()},
        }

    def _price_warnings(self, row, cost, price, units):
        if price == 0:
            row["warnings"].append("سعر البيع صفر.")
        elif price < cost:
            row["warnings"].append("سعر البيع أقل من التكلفة.")
        for name, unit in units.items():
            if unit["price"] < round_amount(Decimal(str(cost)) * int(unit["pieces"])):
                row["warnings"].append(f"سعر بيع ال{_label(name)} أقل من تكلفتها.")

    def _changed(self, row, label, value, original, current, same):
        """True when the user edited this cell to something the shop does not already have."""
        if same(value, original) or same(value, current):
            return False
        if not same(original, current):
            row["warnings"].append(f"{label} اتغيّر في البرنامج بعد تنزيل الملف (كان {_plain(original) or '-'} وبقى {_plain(current) or '-'}). راجع القيمة الجديدة.")
        row["details"].append(f"{label}: من {_plain(current) if current not in (None, '') else '-'} إلى {_plain(value)}")
        return True

    def _plan_update(self, row, values, product):
        row["kind"] = "same"
        current = _row_values(product)
        original = self.originals.get(product["sku"], current)
        row["sku"] = product["sku"]
        row["name"] = row["name"] or product["name"]
        changes = {}
        equal = lambda left, right: left == right
        same_text = lambda left, right: category_name_key(left) == category_name_key(right)
        if "name" in values and self._changed(row, "الاسم", values["name"], original.get("name"), current["name"], equal):
            changes["name"] = values["name"]
        if "category" in values and self._changed(row, "الفئة", values["category"], original.get("category"), current["category"], same_text):
            category = self._category(row, values)
            changes["category_key"] = category["key"] if category else None
        if "supplier" in values and self._changed(row, "المورّد", values["supplier"], original.get("supplier"), current["supplier"], same_text):
            supplier = self._supplier(row, values["supplier"])
            changes["supplier_id"] = supplier["id"] if supplier else None
        if "investor" in values and self._changed(row, "الممول", values["investor"], original.get("investor"), current["investor"], same_text):
            investor = self._investor(row, values["investor"])
            changes["investor_id"] = investor["id"] if investor else None
            if product["is_service"]:
                row["errors"].append("الخدمة ما ينفعش تتسجل على ممول.")
        for key, label in (("cost", "التكلفة"), ("price", "سعر البيع"), ("stock", "الكمية"), ("reorder", "حد التنبيه")):
            if key in values and self._changed(row, label, values[key], original.get(key), current[key], equal):
                changes[key] = _check_number(row, key, values[key])
        if product["is_service"] and changes.get("stock"):
            row["errors"].append("الخدمة مالهاش مخزون.")
        units = self._unit_changes(row, values, original, product)
        if row["errors"]:
            return
        cost = changes.get("cost", float(product["cost"]))
        price = changes.get("price", float(product["price"]))
        _, error = _validate_product_input(
            self.cursor, product["id"], "", changes.get("name", product["name"]), None, None, cost, price,
            changes.get("stock", 0), changes.get("reorder", 0), sku_required=False,
        )
        if error:
            row["errors"].append(error)
            return
        for name, unit in units.items():
            if unit["price"] is None:
                unit["price"] = round_amount(Decimal(str(price)) * unit["pieces"])
            if name not in product["units"]:
                row["details"].append(f"وحدة جديدة {_label(name)} ({unit['pieces']} قطعة): {_plain(_number(unit['price']))}")
        if not changes and not units:
            return
        final_units = {name: {"pieces": int(unit["pieces"]), "price": float(unit["price"])} for name, unit in product["units"].items()}
        final_units.update(units)
        if "price" in changes:
            for name in product["units"]:
                if name not in units:
                    row["warnings"].append(f"سعر ال{_label(name)} هيفضل زي ما هو: {_plain(product['units'][name]['price'])}.")
        if {"price", "cost"} & changes.keys() or units:
            self._price_warnings(row, cost, price, final_units)
        row["kind"] = "update"
        row["operation"] = {"type": "update", "id": product["id"], "changes": changes, "units": units}

    def _unit_changes(self, row, values, original, product):
        ignored = {"errors": [], "warnings": []}
        written, before = _read_units(row, values), _read_units(ignored, original)
        for name in before.keys() - written.keys():
            if name in product["units"]:
                row["warnings"].append(f"وحدة {_label(name)} هتفضل موجودة. احذفها من صفحة المنتج لو مش محتاجها.")
        changed = {}
        for name, unit in written.items():
            current = product["units"].get(name)
            if current is None:
                if not unit["pieces_written"]:
                    row["errors"].append(f"اكتب {unit['pieces_header']} ({_label(name)}).")
                changed[name] = {"pieces": unit["pieces"], "price": unit["price"]}
                continue
            pieces, price = int(current["pieces"]), float(current["price"])
            old = before.get(name, {"pieces": pieces, "price": price})
            equal = lambda left, right: left == right
            result, touched = {"pieces": pieces, "price": price}, False
            for key, label, now in (("pieces", f"عدد القطع في ال{_label(name)}", pieces), ("price", f"سعر ال{_label(name)}", price)):
                if unit[key] is None:
                    continue
                if self._changed(row, label, _number(unit[key]), _number(old[key]), _number(now), equal):
                    result[key], touched = unit[key], True
            if touched:
                changed[name] = result
        return changed


def _plan(cursor, content):
    rows, originals = read_file(content)
    planner = _Planner(cursor, rows, originals)
    results = planner.plan()
    operations = [row["operation"] for row in results if row["operation"] and not row["errors"]]
    used = {operation.get("category_key") or operation.get("changes", {}).get("category_key") for operation in operations}
    new_categories = {key: value for key, value in planner.new_categories.items() if key in used}
    counts = {action: sum(1 for row in results if row["action"] == action) for action in ("add", "update", "same", "error")}
    signature = json.dumps([hashlib.sha256(content).hexdigest(), operations, new_categories], sort_keys=True, ensure_ascii=False)
    summary = {
        "digest": hashlib.sha256(signature.encode()).hexdigest(),
        "counts": counts,
        "new_categories": [value["name"] for value in new_categories.values()],
        "rows": [
            {key: row[key] for key in ("row", "action", "sku", "name", "details", "errors", "warnings")}
            for row in results
            if row["action"] != "same" or row["warnings"]
        ],
    }
    return summary, operations, new_categories, planner


def preview_import(content, db_path):
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            return blocked
        return True, _plan(cursor, content)[0]
    except ImportFileError as error:
        return False, str(error)
    finally:
        connection.rollback()
        connection.close()


# ---------------------------------------------------------------- saving


def back_up(db_path):
    directory = backup_directory(db_path) or Path(db_path).resolve().parent / "backups"
    copy_database(db_path, directory / f"before_import_{datetime.now():%Y%m%d_%H%M%S_%f}.db")
    for old in sorted(directory.glob("before_import_*.db"))[:-KEEP_IMPORT_BACKUPS]:
        old.unlink(missing_ok=True)


def apply_import(content, digest, db_path):
    """Save the previewed changes, all or nothing."""
    try:
        back_up(db_path)
    except Exception:
        return False, "تعذر أخذ نسخة احتياطية، فلم يتم حفظ أي تغييرات."
    connection = get_connection(db_path)
    try:
        cursor = connection.cursor()
        blocked = _begin_legacy_stock_write(cursor, db_path)
        if blocked is not None:
            return blocked
        summary, operations, new_categories, planner = _plan(cursor, content)
        if summary["digest"] != digest:
            return False, "بيانات البرنامج اتغيّرت بعد المعاينة. ارفع الملف تاني وراجع المعاينة."
        if summary["counts"]["error"]:
            return False, "صلّح الأخطاء اللي في الملف الأول."
        if not operations:
            return False, "مفيش تغييرات تتحفظ."
        category_ids = {key: row["id"] for key, row in planner.categories.items()}
        for key, category in new_categories.items():
            if _column_exists(cursor, "categories", "code"):
                cursor.execute("INSERT INTO categories (name, description, code) VALUES (?, '', ?)", (category["name"], category["code"]))
            else:
                cursor.execute("INSERT INTO categories (name, description) VALUES (?, '')", (category["name"],))
            category_ids[key] = cursor.lastrowid
        for operation in operations:
            error = (_add if operation["type"] == "add" else _update)(connection, cursor, operation, category_ids, db_path)
            if error:
                return False, f"{error} لم يتم حفظ أي تغييرات."
        connection.commit()
        return True, {"added": summary["counts"]["add"], "updated": summary["counts"]["update"]}
    except ImportFileError as error:
        return False, str(error)
    except Exception:
        return False, "حدث خطأ، لم يتم حفظ أي تغييرات."
    finally:
        connection.rollback()
        connection.close()


def _unit_rows(units, cost):
    return [
        {
            "unit_name": name,
            "pieces_per_unit": unit["pieces"],
            "cost_price": round_amount(Decimal(str(cost)) * unit["pieces"]),
            "selling_price": unit["price"],
            "is_default": False,
        }
        for name, unit in units.items()
    ]


def _add(connection, cursor, operation, category_ids, db_path):
    base = {"unit_name": "Piece", "pieces_per_unit": 1, "cost_price": operation["cost"], "selling_price": operation["price"], "is_default": True}
    saved, payload = insert_product(
        connection, cursor, None, operation["sku"], operation["name"], category_ids[operation["category_key"]],
        operation["cost"], operation["price"], operation["stock"], operation["reorder"], operation["supplier_id"],
        db_path=db_path, units=[base, *_unit_rows(operation["units"], operation["cost"])], seed_units=False,
        extras={"investor_id": operation["investor_id"]},
    )
    return None if saved else payload


def _update(connection, cursor, operation, category_ids, db_path):
    product_id, changes = operation["id"], dict(operation["changes"])
    extras = {"investor_id": changes.pop("investor_id")} if "investor_id" in changes else None
    before = product_state(cursor, product_id)
    if "category_key" in changes:
        changes["category_id"] = category_ids[changes.pop("category_key")]
    names = {"cost": "cost_price", "price": "selling_price", "stock": "stock_quantity", "reorder": "reorder_level"}
    columns = {names.get(key, key): value for key, value in changes.items()}
    if columns:
        assignments = ", ".join(f"{column}=?" for column in columns)
        cursor.execute(f"UPDATE products SET {assignments} WHERE id=?", (*columns.values(), product_id))
    if "cost" in changes:
        cursor.execute(
            "UPDATE product_units SET cost_price=ROUND(? * pieces_per_unit, 2), updated_at=? WHERE product_id=?",
            (changes["cost"], _now_str(), product_id),
        )
    if "price" in changes:
        cursor.execute(
            "UPDATE product_units SET selling_price=?, updated_at=? WHERE product_id=? AND pieces_per_unit=1",
            (changes["price"], _now_str(), product_id),
        )
    if operation["units"]:
        cursor.execute("SELECT cost_price, selling_price FROM products WHERE id=?", (product_id,))
        product = cursor.fetchone()
        rows = _unit_rows(operation["units"], product["cost_price"])
        error = _save_unit_rows(cursor, connection, product_id, rows, product["cost_price"], product["selling_price"], db_path)
        if error:
            return error
    return apply_product_change(cursor, product_id, before, extras)
