"""Bulk product import (CSV / Excel) with the same naming rules as the product form.

Every row passes through ``Inventory.naming.check_name`` using a shared
``NameIndex`` which is extended after each accepted row, so duplicates inside the
file are caught as well as duplicates of existing products. Nothing is ever
merged, updated or deleted: a row either creates a new product or is skipped
and reported with its row number and reason.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Optional

from django.db import IntegrityError, transaction

from . import naming
from .models import Category, Product

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000

IMPORTED = 'imported'
DUPLICATE = 'duplicate'
INVALID = 'invalid'
REVIEW = 'review'

# header (normalised) -> canonical column
_HEADER_ALIASES = {
    'name': 'name', 'product name': 'name', 'product': 'name', 'item': 'name', 'item name': 'name',
    'category': 'category', 'category name': 'category',
    'cost price': 'cost_price', 'cost': 'cost_price', 'buying price': 'cost_price',
    'selling price': 'selling_price', 'price': 'selling_price', 'sale price': 'selling_price',
    'retail price': 'selling_price', 'selling': 'selling_price',
    'barcode': 'barcode', 'bar code': 'barcode',
    'description': 'description',
    'reorder level': 'reorder_level', 'reorder': 'reorder_level', 'min stock': 'reorder_level',
}
REQUIRED_COLUMNS = ('name', 'category', 'cost_price', 'selling_price')
DEFAULT_REORDER_LEVEL = 5


class ImportFileError(Exception):
    """The file itself cannot be processed (wrong type, too large, missing columns...)."""


@dataclass
class RowResult:
    row: int
    name: str
    status: str
    message: str = ''
    code: str = ''
    match: Optional[dict] = None
    product_id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            'row': self.row,
            'name': self.name,
            'status': self.status,
            'code': self.code,
            'message': self.message,
            'match': self.match,
            'product_id': self.product_id,
        }


@dataclass
class ImportSummary:
    dry_run: bool
    filename: str = ''
    rows: list = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(1 for r in self.rows if r.status == status)

    def as_dict(self) -> dict:
        return {
            'dry_run': self.dry_run,
            'filename': self.filename,
            'total_rows': len(self.rows),
            'imported': self.count(IMPORTED),
            'duplicates': self.count(DUPLICATE),
            'invalid': self.count(INVALID),
            'needs_review': self.count(REVIEW),
            'rows': [r.as_dict() for r in self.rows],
        }


# ---------------------------------------------------------------------------
# File reading
# ---------------------------------------------------------------------------
def _normalise_header(value) -> str:
    return ' '.join(str(value or '').replace('_', ' ').replace('-', ' ').lower().split())


def _cell_to_text(value) -> str:
    """Cell value as text without trimming (edge spaces in names must stay visible)."""
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_csv(data: bytes) -> list[list[str]]:
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = data.decode('latin-1')
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    return [list(row) for row in csv.reader(io.StringIO(text), dialect)]


def _read_xlsx(data: bytes) -> list[list[str]]:
    try:
        from openpyxl import load_workbook
    except ImportError:  # pragma: no cover - depends on the environment
        raise ImportFileError('Excel import is not available on this server (openpyxl is not installed). Upload a CSV file instead.')
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ImportFileError('The Excel file could not be read. Make sure it is a valid .xlsx file.')
    sheet = workbook.active
    rows = [[_cell_to_text(c) for c in row] for row in sheet.iter_rows(values_only=True)]
    workbook.close()
    return rows


def read_table(uploaded_file) -> list[dict]:
    """Return rows as ``{'_row': n, canonical_column: text}`` dictionaries."""
    filename = (getattr(uploaded_file, 'name', '') or '').lower()
    size = getattr(uploaded_file, 'size', None)
    if size is not None and size > MAX_FILE_BYTES:
        raise ImportFileError(f'File is too large (maximum {MAX_FILE_BYTES // (1024 * 1024)} MB).')
    data = uploaded_file.read()
    if len(data) > MAX_FILE_BYTES:
        raise ImportFileError(f'File is too large (maximum {MAX_FILE_BYTES // (1024 * 1024)} MB).')

    if filename.endswith('.csv') or filename.endswith('.txt'):
        table = _read_csv(data)
    elif filename.endswith('.xlsx'):
        table = _read_xlsx(data)
    elif filename.endswith('.xls'):
        raise ImportFileError('Old .xls files are not supported. Save the file as .xlsx or .csv and try again.')
    else:
        raise ImportFileError('Unsupported file type. Upload a .csv or .xlsx file.')

    if not table:
        raise ImportFileError('The file is empty.')

    columns = [_HEADER_ALIASES.get(_normalise_header(h)) for h in table[0]]
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise ImportFileError(
            'Missing required column(s): ' + ', '.join(missing) +
            '. Expected columns: name, category, cost_price, selling_price '
            '(optional: barcode, description, reorder_level).'
        )

    rows = []
    for offset, cells in enumerate(table[1:], start=2):     # row 1 is the header
        record = {}
        for column, cell in zip(columns, cells):
            if column and column not in record:
                record[column] = _cell_to_text(cell)
        if not any(v.strip() for v in record.values()):
            continue                                        # blank line
        record['_row'] = offset
        rows.append(record)
    if len(rows) > MAX_ROWS:
        raise ImportFileError(f'Too many rows ({len(rows)}). Split the file into batches of at most {MAX_ROWS}.')
    return rows


# ---------------------------------------------------------------------------
# Row validation
# ---------------------------------------------------------------------------
def _parse_money(text: str, label: str):
    text = (text or '').strip().replace(',', '')
    if text == '':
        return None, f'{label} is required.'
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, f'{label} must be a number.'
    if not value.is_finite() or value < 0:
        return None, f'{label} cannot be negative.'
    if value.as_tuple().exponent < -2:
        return None, f'{label} can have at most 2 decimal places.'
    if value >= Decimal('10') ** 10:
        return None, f'{label} is too large.'
    return value, ''


def _parse_row_fields(record: dict, categories: dict):
    """Validate non-name fields. Returns (fields, error_message)."""
    category_name = (record.get('category') or '').strip()
    if not category_name:
        return None, 'Category is required.'
    category = categories.get(category_name.casefold())
    if category is None:
        return None, f"Category '{category_name}' does not exist. Create it first or fix the spelling."

    cost, error = _parse_money(record.get('cost_price'), 'Cost price')
    if error:
        return None, error
    price, error = _parse_money(record.get('selling_price'), 'Selling price')
    if error:
        return None, error
    if price < cost:
        return None, 'Selling price must be greater than or equal to cost price.'

    reorder_text = (record.get('reorder_level') or '').strip()
    reorder = DEFAULT_REORDER_LEVEL
    if reorder_text:
        try:
            reorder = int(Decimal(reorder_text))
        except (InvalidOperation, ValueError):
            return None, 'Reorder level must be a whole number.'
        if reorder < 0:
            return None, 'Reorder level cannot be negative.'

    barcode = (record.get('barcode') or '').strip() or None
    if barcode and len(barcode) > 50:
        return None, 'Barcode cannot exceed 50 characters.'

    return {
        'category': category,
        'cost_price': cost,
        'selling_price': price,
        'reorder_level': reorder,
        'barcode': barcode,
        'description': (record.get('description') or '').strip(),
    }, ''


def import_products(uploaded_file, user=None, *, dry_run: bool = False, include_review: bool = False) -> dict:
    """Validate (and, unless ``dry_run``, create) the products listed in ``uploaded_file``.

    Rows that only look *similar* to an existing product (``review``) are skipped
    unless ``include_review`` is true. Each created product is saved on its own,
    so one bad row never blocks the others.
    """
    records = read_table(uploaded_file)
    summary = ImportSummary(dry_run=dry_run, filename=getattr(uploaded_file, 'name', ''))

    categories = {c.name.casefold(): c for c in Category.objects.all()}
    index = naming.NameIndex.load()
    barcodes = {
        b.casefold(): True
        for b in Product.objects.exclude(barcode__isnull=True).values_list('barcode', flat=True)
    }

    for record in records:
        raw_name = record.get('name', '')
        row = record['_row']
        shown_name = raw_name

        check = naming.check_name(raw_name, index, is_active=True)
        if check.severity == 'error':
            status = DUPLICATE if check.is_duplicate else INVALID
            summary.rows.append(RowResult(row, shown_name, status, check.message, check.code, check.match))
            continue
        if check.severity == 'warning' and not include_review:
            summary.rows.append(RowResult(row, check.name, REVIEW, check.message, check.code, check.match))
            continue

        fields, error = _parse_row_fields(record, categories)
        if error:
            summary.rows.append(RowResult(row, check.name, INVALID, error, 'invalid_field'))
            continue

        barcode = fields['barcode']
        if barcode and barcodes.get(barcode.casefold()):
            summary.rows.append(RowResult(
                row, check.name, DUPLICATE, f"Barcode '{barcode}' is already used by another product.", 'barcode_duplicate',
            ))
            continue

        if dry_run:
            index.add(check.name)
            if barcode:
                barcodes[barcode.casefold()] = True
            summary.rows.append(RowResult(row, check.name, IMPORTED, 'Would be imported.'))
            continue

        product = Product(
            name=check.name, created_by=user, updated_by=user, **fields,
        )
        try:
            with transaction.atomic():
                product.save()
        except naming.DuplicateProductError as exc:
            summary.rows.append(RowResult(row, check.name, DUPLICATE, exc.check.message, exc.check.code, exc.check.match))
            continue
        except IntegrityError as exc:
            text = str(exc).lower()
            if 'barcode' in text:
                message, code = f"Barcode '{barcode}' is already used by another product.", 'barcode_duplicate'
            else:
                message, code = naming.MSG_EXACT, naming.EXACT
            summary.rows.append(RowResult(row, check.name, DUPLICATE, message, code))
            continue

        index.add(product.name, pk=product.pk, sku=product.sku, barcode=product.barcode)
        if barcode:
            barcodes[barcode.casefold()] = True
        summary.rows.append(RowResult(row, product.name, IMPORTED, 'Imported.', product_id=product.pk))

    return summary.as_dict()
