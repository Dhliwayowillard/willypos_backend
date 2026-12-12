"""
Product-name validation and duplicate detection.

This module is the single place where product-name rules live. Serializers,
the model guard, the check-name endpoint, the bulk import and the audit command
all call it, so the rules cannot drift apart.

Rules
-----
* Names must not be empty, must be 2-255 characters, and must contain a letter
  or digit.
* Names must not begin or end with whitespace (they are rejected, never
  silently trimmed).
* Repeated internal whitespace is collapsed to a single space and the collapsed
  name is what gets saved.
* Two names refer to the same product when they have the same *name key*. The
  key ignores capitalisation, accents, punctuation, spacing and common
  singular/plural differences ("Plate" / "Plates", "Tomato" / "Tomatoes",
  "Box" / "Boxes", "Exercise Book" / "Exercise Books").
* Sizes and specifications are part of the key ("Sugar 500g" and "Sugar 1kg"
  differ; "500 g", "500g" and "500 gram" are the same size), so legitimate
  variations stay separate.
* Likely-but-uncertain matches (a typo, reordered words) are returned as a
  *warning*, never a rejection.

Severities returned by :func:`check_name`:

``error``    the name cannot be saved (invalid format or definite duplicate)
``warning``  the name can be saved, but the user should review ``match`` first
``ok``       nothing found
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Optional

from django.core.exceptions import ValidationError

MAX_NAME_LENGTH = 255
MIN_NAME_LENGTH = 2

# Result codes
OK = 'ok'
EMPTY = 'empty'
TOO_SHORT = 'too_short'
TOO_LONG = 'too_long'
EDGE_SPACES = 'edge_spaces'
INVALID_CHARACTERS = 'invalid_characters'
EXACT = 'exact_duplicate'
CASE = 'case_duplicate'
PLURAL = 'plural_duplicate'
REVIEW = 'potential_duplicate'
INACTIVE = 'inactive_match'

ERROR_CODES = frozenset({EMPTY, TOO_SHORT, TOO_LONG, EDGE_SPACES, INVALID_CHARACTERS, EXACT, CASE, PLURAL})
DUPLICATE_CODES = frozenset({EXACT, CASE, PLURAL})

FUZZY_THRESHOLD = 0.9
FUZZY_MIN_KEY_LENGTH = 5

# ---------------------------------------------------------------------------
# Messages (shown to users as-is by the app)
# ---------------------------------------------------------------------------
MSG_EDGE_SPACES = (
    'Invalid product name. Product names cannot begin or end with spaces. '
    'Please remove unnecessary spaces.'
)
MSG_EMPTY = 'Product name is required.'
MSG_TOO_SHORT = f'Product name must be at least {MIN_NAME_LENGTH} characters.'
MSG_TOO_LONG = f'Product name cannot exceed {MAX_NAME_LENGTH} characters.'
MSG_INVALID_CHARACTERS = 'Product name must contain at least one letter or number and no control characters.'
MSG_EXACT = (
    'This product already exists in your catalogue. '
    'Please select the existing product instead of creating another one.'
)
MSG_REVIEW = (
    'A similar product was found in your catalogue. '
    'Please review the existing product before continuing.'
)


def _msg_case(existing: str) -> str:
    return (
        f"This product already exists as '{existing}'. "
        'Changing capitalisation does not create a new product.'
    )


def _msg_plural(new: str, existing: str) -> str:
    return (
        f"A similar product already exists. '{new}' matches the existing product "
        f"'{existing}'. Please use the existing product record."
    )


def _msg_inactive(existing: str) -> str:
    return (
        f"An inactive product named '{existing}' already exists. "
        'Consider reactivating it instead of creating a new product.'
    )


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
_WHITESPACE_RUN = re.compile(r'\s+')
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_NUMBER = re.compile(r'^\d+(?:\.\d+)?$')
_NUMBER_UNIT = re.compile(r'^(\d+(?:\.\d+)?)([^\d.\s]+)$')

# Spelling variants of the same unit of measure.
_UNIT_ALIASES = {
    'g': 'g', 'gm': 'g', 'gms': 'g', 'gram': 'g', 'grams': 'g', 'gramme': 'g', 'grammes': 'g',
    'kg': 'kg', 'kgs': 'kg', 'kilo': 'kg', 'kilos': 'kg', 'kilogram': 'kg', 'kilograms': 'kg',
    'mg': 'mg',
    'ml': 'ml', 'mls': 'ml', 'millilitre': 'ml', 'millilitres': 'ml',
    'milliliter': 'ml', 'milliliters': 'ml',
    'cl': 'cl', 'dl': 'dl',
    'l': 'l', 'lt': 'l', 'ltr': 'l', 'ltrs': 'l', 'litre': 'l', 'litres': 'l',
    'liter': 'l', 'liters': 'l',
    'oz': 'oz', 'lb': 'lb', 'lbs': 'lb',
    'mm': 'mm', 'cm': 'cm', 'm': 'm', 'km': 'km',
    'pc': 'pc', 'pcs': 'pc', 'piece': 'pc', 'pieces': 'pc',
    'pk': 'pk', 'pack': 'pk', 'packs': 'pk',
}

# Words whose plural is not formed by a regular suffix rule.
_IRREGULAR = {
    'men': 'man', 'women': 'woman', 'children': 'child', 'people': 'person',
    'feet': 'foot', 'teeth': 'tooth', 'mice': 'mouse', 'geese': 'goose', 'oxen': 'ox',
    'knives': 'knife', 'leaves': 'leaf', 'loaves': 'loaf', 'shelves': 'shelf',
    'wolves': 'wolf', 'halves': 'half', 'lives': 'life', 'wives': 'wife',
    'thieves': 'thief', 'scarves': 'scarf', 'calves': 'calf', 'selves': 'self',
    'buses': 'bus', 'gases': 'gas', 'lenses': 'lens', 'quizzes': 'quiz',
}

# Words that look plural but are singular, or have the same singular and plural.
_UNCHANGED = frozenset({
    'lens', 'news', 'series', 'species', 'means', 'pants', 'jeans', 'shorts',
    'trousers', 'scissors', 'tongs', 'tights', 'leggings', 'pliers', 'clothes',
    'goods', 'molasses', 'canvas', 'atlas', 'gas', 'bias', 'alias', 'plus',
    'bonus', 'chaos', 'cosmos', 'sheep', 'fish', 'deer', 'rice', 'cattle',
    'always', 'perhaps', 'its', 'this', 'his', 'yes', 'was', 'has', 'does',
    'cheese',
})

# '-oes' words whose singular ends in 'oe' (so only the 's' is removed).
_OES_KEEP_E = frozenset({'shoes', 'toes', 'canoes', 'horseshoes', 'oboes', 'floes', 'foes', 'hoes', 'tiptoes'})

# '-ches'/'-shes'/'-xes'/'-sses' words whose singular ends in 'e' (only 's' removed).
_ES_KEEP_E = frozenset({
    'headaches', 'toothaches', 'aches', 'moustaches', 'mustaches', 'avalanches',
    'brioches', 'creches', 'psyches', 'niches', 'quiches', 'caches', 'apaches',
    'cloches', 'panaches', 'sashes', 'cashes',
})


def collapse_spaces(name: str) -> str:
    """Collapse every run of whitespace to a single space (does not trim ends)."""
    return _WHITESPACE_RUN.sub(' ', name)


def singularize(word: str) -> str:
    """Reduce an English word to a comparison form shared by its singular and plural.

    The result is only meant for comparison (``cookies`` -> ``cooky``); it is
    never shown to users. Words containing digits are left untouched.
    """
    if len(word) <= 3 or any(ch.isdigit() for ch in word):
        return word
    if word in _UNCHANGED:
        return word
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if word.endswith('ies') and len(word) >= 5:
        return word[:-3] + 'y'
    if word.endswith('ie') and len(word) >= 5:
        return word[:-2] + 'y'          # cookie -> cooky, matches cookies -> cooky
    if word.endswith('oes') and word not in _OES_KEEP_E:
        return word[:-2]                # tomatoes -> tomato
    if word not in _ES_KEEP_E and word.endswith(('ches', 'shes', 'xes', 'sses')):
        return word[:-2]                # boxes -> box, glasses -> glass
    if word.endswith(('ss', 'us', 'is')):
        return word                     # glass, bus, analysis
    if word.endswith('s') and len(word) > 3:
        return word[:-1]                # plates -> plate
    return word


def _tokenize(name: str) -> list[str]:
    text = unicodedata.normalize('NFKD', name).casefold()
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("'", '').replace('\u2019', '')
    text = text.replace('&', ' and ').replace('_', ' ')
    text = re.sub(r'[^\w.]+', ' ', text)
    # A '.' only matters between digits ("1.5l"); elsewhere it is punctuation.
    text = re.sub(r'(?<!\d)\.|\.(?!\d)', ' ', text)
    raw = text.split()

    tokens: list[str] = []
    i = 0
    while i < len(raw):
        token = raw[i]
        unit = None
        match = _NUMBER_UNIT.match(token)
        if match and match.group(2) in _UNIT_ALIASES:
            number, unit = match.group(1), _UNIT_ALIASES[match.group(2)]
        elif _NUMBER.match(token) and i + 1 < len(raw) and raw[i + 1] in _UNIT_ALIASES:
            number, unit = token, _UNIT_ALIASES[raw[i + 1]]
            i += 1
        if unit:
            if '.' in number:
                number = number.rstrip('0').rstrip('.')
            tokens.append(f'{number}{unit}')
        else:
            tokens.append(singularize(token))
        i += 1
    return tokens


def build_name_key(name: str) -> str:
    """Comparison key: equal keys mean "the same product name" (see module docs)."""
    return ' '.join(_tokenize(name or ''))


def _spec_tokens(tokens: Iterable[str]) -> list[str]:
    """Tokens carrying a size, quantity or model number; these must match exactly."""
    return sorted(t for t in tokens if any(ch.isdigit() for ch in t))


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
@dataclass
class NameCheck:
    code: str = OK
    message: str = ''
    name: str = ''                  # normalised name that would be saved
    name_key: str = ''
    match: Optional[dict] = None
    matches: list = field(default_factory=list)

    @property
    def severity(self) -> str:
        if self.code in ERROR_CODES:
            return 'error'
        if self.code in (REVIEW, INACTIVE):
            return 'warning'
        return 'ok'

    @property
    def valid(self) -> bool:
        """True when the name may be saved (warnings do not block saving)."""
        return self.severity != 'error'

    @property
    def is_duplicate(self) -> bool:
        return self.code in DUPLICATE_CODES

    def as_dict(self) -> dict:
        return {
            'valid': self.valid,
            'severity': self.severity,
            'code': self.code,
            'message': self.message,
            'normalized_name': self.name,
            'is_duplicate': self.is_duplicate,
            'match': self.match,
            'matches': self.matches,
        }


class DuplicateProductError(ValidationError):
    """Raised by the model guard when a product name fails validation."""

    def __init__(self, check: NameCheck):
        super().__init__({'name': [check.message]}, code=check.code)
        self.check = check


# ---------------------------------------------------------------------------
# Index of existing products
# ---------------------------------------------------------------------------
@dataclass
class _Entry:
    id: Optional[int]
    name: str
    key: str
    sku: str = ''
    barcode: Optional[str] = None
    is_active: bool = True
    tokens: tuple = ()

    def as_match(self) -> dict:
        return {
            'id': self.id,
            'name': self.name,
            'sku': self.sku,
            'barcode': self.barcode,
            'is_active': self.is_active,
        }


class NameIndex:
    """In-memory view of the catalogue's names, used for fast repeated checks.

    ``load()`` reads every product once; the bulk import then calls ``add()`` for
    each accepted row so later rows are compared with earlier ones too.
    """

    def __init__(self, entries: Iterable[_Entry] = ()):
        self._by_key: dict[str, list[_Entry]] = {}
        self._entries: list[_Entry] = []
        for entry in entries:
            self._insert(entry)

    @classmethod
    def load(cls, business_id=None) -> 'NameIndex':
        """The catalogue of one business (or of all rows when ``business_id`` is None)."""
        from .models import Product

        products = Product.objects.all()
        if business_id is not None:
            products = products.filter(business_id=business_id)
        rows = products.values_list('id', 'name', 'name_key', 'sku', 'barcode', 'is_active')
        return cls(
            _make_entry(pk, name, key, sku, barcode, is_active)
            for pk, name, key, sku, barcode, is_active in rows
        )

    def _insert(self, entry: _Entry) -> None:
        self._entries.append(entry)
        self._by_key.setdefault(entry.key, []).append(entry)

    def add(self, name: str, *, pk=None, sku: str = '', barcode=None, is_active: bool = True) -> None:
        self._insert(_make_entry(pk, name, '', sku, barcode, is_active))

    def with_key(self, key: str) -> list[_Entry]:
        return self._by_key.get(key, [])

    @property
    def entries(self) -> list[_Entry]:
        return self._entries


def _make_entry(pk, name, key, sku, barcode, is_active) -> _Entry:
    key = key or build_name_key(name)
    return _Entry(
        id=pk, name=name, key=key, sku=sku or '', barcode=barcode,
        is_active=is_active, tokens=tuple(key.split()),
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate_format(raw_name) -> NameCheck:
    """Format rules only (no catalogue lookup). Returns ``OK`` with the normalised name."""
    if raw_name is None or not isinstance(raw_name, str):
        return NameCheck(EMPTY, MSG_EMPTY)
    if not raw_name.strip():
        return NameCheck(EMPTY, MSG_EMPTY)
    if raw_name != raw_name.strip():
        return NameCheck(EDGE_SPACES, MSG_EDGE_SPACES)
    if _CONTROL_CHARS.search(raw_name):
        return NameCheck(INVALID_CHARACTERS, MSG_INVALID_CHARACTERS)

    name = collapse_spaces(raw_name)
    if len(name) < MIN_NAME_LENGTH:
        return NameCheck(TOO_SHORT, MSG_TOO_SHORT, name=name)
    if len(name) > MAX_NAME_LENGTH:
        return NameCheck(TOO_LONG, MSG_TOO_LONG, name=name)
    key = build_name_key(name)
    if not key:
        return NameCheck(INVALID_CHARACTERS, MSG_INVALID_CHARACTERS, name=name)
    return NameCheck(OK, '', name=name, name_key=key)


def _classify(name: str, entry: _Entry) -> str:
    if entry.name == name:
        return EXACT
    if entry.name.casefold() == name.casefold():
        return CASE
    return PLURAL


def _message_for(code: str, name: str, entry: _Entry) -> str:
    if code == EXACT:
        return MSG_EXACT
    if code == CASE:
        return _msg_case(entry.name)
    return _msg_plural(name, entry.name)


def _duplicate_result(result: NameCheck, entries: list, max_matches: int = 5) -> NameCheck:
    """Fill ``result`` from active entries sharing its name key (strongest evidence first)."""
    rank = {EXACT: 0, CASE: 1, PLURAL: 2}
    ordered = sorted(entries, key=lambda e: rank[_classify(result.name, e)])
    best = ordered[0]
    result.code = _classify(result.name, best)
    result.message = _message_for(result.code, result.name, best)
    result.match = best.as_match()
    result.matches = [e.as_match() for e in ordered[:max_matches]]
    return result


def _is_potential_duplicate(key: str, tokens: list[str], entry: _Entry) -> bool:
    """Uncertain match: same words in another order, or a near-identical spelling."""
    if entry.key == key:
        return False
    if _spec_tokens(tokens) != _spec_tokens(entry.tokens):
        return False        # different size / quantity / model => legitimate variation
    if len(tokens) > 1 and sorted(tokens) == sorted(entry.tokens):
        return True
    if len(key) < FUZZY_MIN_KEY_LENGTH or len(entry.key) < FUZZY_MIN_KEY_LENGTH:
        return False
    return difflib.SequenceMatcher(None, key, entry.key).ratio() >= FUZZY_THRESHOLD


def check_name(
    raw_name,
    index: Optional[NameIndex] = None,
    *,
    exclude_id=None,
    is_active: bool = True,
    max_matches: int = 5,
    business_id=None,
) -> NameCheck:
    """Validate ``raw_name`` and compare it with the catalogue.

    ``exclude_id`` leaves out the product being edited so it never conflicts with
    itself. Only active products conflict with an active name; an inactive
    product with the same name produces an ``inactive_match`` warning instead.
    ``is_active=False`` (saving an inactive product) skips duplicate comparison.
    """
    result = validate_format(raw_name)
    if result.code != OK:
        return result
    if not is_active:
        return result

    index = index or NameIndex.load(business_id)
    name, key = result.name, result.name_key
    tokens = key.split()

    same_key = [e for e in index.with_key(key) if exclude_id is None or e.id != exclude_id]
    active_same = [e for e in same_key if e.is_active]
    if active_same:
        return _duplicate_result(result, active_same, max_matches)

    if same_key:
        result.code = INACTIVE
        result.message = _msg_inactive(same_key[0].name)
        result.match = same_key[0].as_match()
        result.matches = [e.as_match() for e in same_key[:max_matches]]
        return result

    similar = [
        e for e in index.entries
        if e.is_active and (exclude_id is None or e.id != exclude_id)
        and _is_potential_duplicate(key, tokens, e)
    ]
    if similar:
        result.code = REVIEW
        result.message = MSG_REVIEW
        result.match = similar[0].as_match()
        result.matches = [e.as_match() for e in similar[:max_matches]]
    return result


def check_definite_duplicate(raw_name, *, exclude_id=None, is_active: bool = True, business_id=None) -> NameCheck:
    """Format check plus an indexed lookup for a definite duplicate.

    This is the lightweight check used by the model guard on every create or
    rename: one query against ``name_key``, no fuzzy matching.
    """
    result = validate_format(raw_name)
    if result.code != OK or not is_active:
        return result

    from .models import Product

    query = Product.objects.filter(name_key=result.name_key, is_active=True)
    if business_id is not None:
        # Names are unique per business (Phase 2, step 6).
        query = query.filter(business_id=business_id)
    if exclude_id is not None:
        query = query.exclude(pk=exclude_id)
    rows = list(query.values_list('id', 'name', 'name_key', 'sku', 'barcode', 'is_active')[:5])
    if not rows:
        return result

    entries = [_make_entry(*row) for row in rows]
    return _duplicate_result(result, entries)
