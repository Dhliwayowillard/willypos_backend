"""
Read-only audit of existing product names.

Lists possible duplicates (same name in another capitalisation, singular/plural or
punctuation variants, reordered or near-identical spellings) and names with
leading, trailing or repeated spaces. Nothing is changed, merged or deleted.

    python manage.py audit_product_names
    python manage.py audit_product_names --format csv --output /tmp/product-audit.csv

Each row reports the product, the product it may duplicate, SKU, barcode, why it
was flagged and a recommended action. History counts (sales, purchases, stock...)
are included so a human can decide which record to keep. Merging is deliberately
not automated: it needs explicit approval and a database backup first.
"""

import csv
import io
import json
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db.models import Count, Sum

from Inventory import naming
from Inventory.models import Product

COLUMNS = [
    'product_id', 'product_name', 'product_active', 'sku', 'barcode',
    'possible_match_id', 'possible_match_name', 'match_active', 'match_sku', 'match_barcode',
    'reason', 'recommended_action', 'product_history', 'match_history',
]


def history_counts(product_ids):
    """{product_id: {relation: count}} for every table that references a product."""
    counts = defaultdict(dict)
    for relation in Product._meta.related_objects:
        if relation.name == 'stock_levels':
            continue
        rows = (
            relation.related_model.objects.filter(**{f'{relation.field.name}__in': product_ids})
            .values(relation.field.name)
            .annotate(total=Count('pk'))
        )
        for row in rows:
            counts[row[relation.field.name]][relation.name] = row['total']
    for row in (
        Product._meta.get_field('stock_levels').related_model.objects
        .filter(product__in=product_ids).values('product').annotate(qty=Sum('quantity'))
    ):
        counts[row['product']]['stock_quantity'] = row['qty']
    return counts


def describe(history):
    if not history:
        return 'no history'
    return ', '.join(f'{name}={value}' for name, value in sorted(history.items()))


def weight(history):
    return sum(v for k, v in history.items() if k != 'stock_quantity') + (1 if history.get('stock_quantity') else 0)


class Command(BaseCommand):
    help = 'Read-only report of possible duplicate product names. Changes no data.'

    def add_arguments(self, parser):
        parser.add_argument('--format', choices=['table', 'csv', 'json'], default='table')
        parser.add_argument('--output', help='Write the report to this file instead of stdout.')

    def handle(self, *args, **options):
        products = list(Product.objects.defer('name_key').order_by('id'))
        history = history_counts([p.id for p in products])
        rows = []

        def entry(product, match, reason, action):
            return {
                'product_id': product.id,
                'product_name': product.name,
                'product_active': product.is_active,
                'sku': product.sku,
                'barcode': product.barcode or '',
                'possible_match_id': match.id if match else '',
                'possible_match_name': match.name if match else '',
                'match_active': match.is_active if match else '',
                'match_sku': match.sku if match else '',
                'match_barcode': (match.barcode or '') if match else '',
                'reason': reason,
                'recommended_action': action,
                'product_history': describe(history.get(product.id, {})),
                'match_history': describe(history.get(match.id, {})) if match else '',
            }

        # 1. Format problems (leading / trailing / repeated spaces)
        for product in products:
            name = product.name
            if name != name.strip() or naming.collapse_spaces(name) != name:
                clean = naming.collapse_spaces(name.strip())
                reason = 'Leading/trailing spaces' if name != name.strip() else 'Repeated internal spaces'
                rows.append(entry(
                    product, None, reason,
                    f"Rename to '{clean}' (history is unaffected); check it does not duplicate another product first.",
                ))

        # 2. Definite duplicates: same normalised key
        by_key = defaultdict(list)
        for product in products:
            by_key[naming.build_name_key(product.name)].append(product)
        for key, group in by_key.items():
            if len(group) < 2:
                continue
            # The record with the most history (then the lowest id) is the reference record.
            group.sort(key=lambda p: (-weight(history.get(p.id, {})), p.id))
            primary = group[0]
            for product in group[1:]:
                if product.name == primary.name:
                    reason = 'Exact same name'
                elif product.name.casefold() == primary.name.casefold():
                    reason = 'Capitalisation difference'
                else:
                    reason = 'Singular/plural or punctuation difference'
                both_active = product.is_active and primary.is_active
                if both_active:
                    action = (
                        'Review: keep the record with sales/stock history and deactivate the other. '
                        'If their histories must be combined, use a controlled, approved merge after a backup.'
                    )
                else:
                    action = 'No action needed: one record is already inactive and is kept for history.'
                rows.append(entry(product, primary, reason, action))

        # 3. Possible duplicates needing human review (reordered words, near-identical spelling)
        active = [p for p in products if p.is_active]
        keyed = [(p, naming.build_name_key(p.name)) for p in active]
        seen = set()
        for i, (a, key_a) in enumerate(keyed):
            tokens_a = key_a.split()
            for b, key_b in keyed[i + 1:]:
                if key_a == key_b:
                    continue
                if 2 * min(len(key_a), len(key_b)) < 0.9 * (len(key_a) + len(key_b)) and sorted(tokens_a) != sorted(key_b.split()):
                    continue
                entry_b = naming._make_entry(b.id, b.name, key_b, b.sku, b.barcode, b.is_active)
                if naming._is_potential_duplicate(key_a, tokens_a, entry_b) and (a.id, b.id) not in seen:
                    seen.add((a.id, b.id))
                    rows.append(entry(
                        b, a, 'Similar spelling or reordered words (uncertain)',
                        'Review manually; this may be a genuinely different product. Leave as is if so.',
                    ))

        self._emit(rows, options)

    def _emit(self, rows, options):
        fmt = options['format']
        if fmt == 'json':
            text = json.dumps(rows, indent=2, default=str)
        elif fmt == 'csv':
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
            text = buffer.getvalue()
        else:
            lines = [f'Product name audit: {len(rows)} finding(s). Nothing was changed.', '']
            for row in rows:
                lines.append(
                    f"#{row['product_id']} {row['product_name']!r} (SKU {row['sku']}, barcode {row['barcode'] or '-'}, "
                    f"{'active' if row['product_active'] else 'inactive'})"
                )
                if row['possible_match_id'] != '':
                    lines.append(
                        f"    possible match: #{row['possible_match_id']} {row['possible_match_name']!r} "
                        f"(SKU {row['match_sku']}, barcode {row['match_barcode'] or '-'}, "
                        f"{'active' if row['match_active'] else 'inactive'})"
                    )
                lines.append(f"    reason: {row['reason']}")
                lines.append(f"    history: {row['product_history']}"
                             + (f" | match: {row['match_history']}" if row['match_history'] else ''))
                lines.append(f"    recommended: {row['recommended_action']}")
                lines.append('')
            text = '\n'.join(lines)

        if options.get('output'):
            with open(options['output'], 'w', encoding='utf-8', newline='') as handle:
                handle.write(text)
            self.stdout.write(f"Audit written to {options['output']} ({len(rows)} finding(s)). Nothing was changed.")
        else:
            self.stdout.write(text)
