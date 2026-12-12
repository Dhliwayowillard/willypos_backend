"""Sync v2 operations for reference data made on a phone: categories, suppliers
and locations (places).

Imported only by ``v2_ingest`` (which registers ``REFERENCE_HANDLERS``).

Rules (approved decisions)
- Idempotent on the record's ``client_id``: a repeated create returns the row
  that already exists.
- The user must have inventory write permission, as on the web.
- A category name that is already taken (case-insensitive), or a location name
  already used in the branch, is quarantined, never merged: the web refuses it
  the same way.
- An edit carries the values the phone saw (``base``) next to the new ones
  (``changes``). A field somebody changed on the server in the meantime is never
  overwritten: the server wins and the edit is quarantined with
  ``changed_on_server`` so a person can see it. Deactivating is an edit of
  ``is_active``.
- A location belongs to the device's branch; editing another branch's location
  is refused.
"""
from django.utils import timezone

from Inventory.models import Category, Location, Supplier

from .models import Device
from .v2_documents import _audit
from .v2_ingest import OpRejected, _obj, _text, _uuid


def _require_inventory_write(actor):
    if not actor.has_permission_for('inventory', 'write'):
        raise OpRejected('permission', 'This user may not change categories, suppliers or places.')


def _actor_flags(actor):
    if not actor.is_active:
        return [{'code': 'inactive_actor', 'detail': 'The user is deactivated on the server.'}]
    return []


def _answer(obj, flags, **extra):
    return {'server_id': obj.pk, 'client_id': str(obj.client_id), 'flags': flags, 'stock_after': [],
            'name': obj.name, 'is_active': obj.is_active, **extra}


def _bool(value, name):
    if not isinstance(value, bool):
        raise OpRejected('malformed', f'{name} must be true or false.')
    return value


def _email(value):
    email = _text(value, 'email', 254)
    if '@' not in email or '.' not in email:
        raise OpRejected('malformed', 'The supplier e-mail is not valid.')
    return email


# field -> validator for each entity that can be edited
CATEGORY_FIELDS = {
    'name': lambda v: _text(v, 'name', 100),
    'description': lambda v: _text(v, 'description', 5000, allow_blank=True),
    'is_active': lambda v: _bool(v, 'is_active'),
}
SUPPLIER_FIELDS = {
    'name': lambda v: _text(v, 'name', 255),
    'email': _email,
    'phone': lambda v: _text(v, 'phone', 20),
    'address': lambda v: _text(v, 'address', 5000),
    'contact_person': lambda v: _text(v, 'contact_person', 255, allow_blank=True),
    'is_active': lambda v: _bool(v, 'is_active'),
}
LOCATION_FIELDS = {
    'name': lambda v: _text(v, 'name', 100),
    'is_active': lambda v: _bool(v, 'is_active'),
}


def _check_category_name(name, exclude_pk=None):
    clash = Category.objects.filter(name__iexact=name)
    if exclude_pk is not None:
        clash = clash.exclude(pk=exclude_pk)
    if clash.exists():
        raise OpRejected('name_taken', f'A category named "{name}" already exists on the server.')


def _check_location_name(branch, name, exclude_pk=None):
    clash = Location.objects.filter(branch=branch, name__iexact=name)
    if exclude_pk is not None:
        clash = clash.exclude(pk=exclude_pk)
    if clash.exists():
        raise OpRejected('name_taken', f'A place named "{name}" already exists in this branch on the server.')


def _own_new_row(model, client_id, device, label):
    """The row this id already made, or None. Another device's row is refused."""
    existing = model.objects.filter(client_id=client_id).first()
    if existing is not None and existing.device_id != device.device_code:
        raise OpRejected(f'{label}_id_clash', f'This {label} id is already used by another device.')
    return existing


def _finish_create(model, obj, device, actor, label, flags):
    Device.objects.filter(pk=device.pk).update(last_sync_at=timezone.now())
    _audit(model, obj, f'Offline {label} "{obj.name}" accepted with flags', flags, device, actor)


# --- creates ----------------------------------------------------------------

def apply_category_create(device, op, actor):
    c = _obj(_obj(op.payload, 'payload').get('category'), 'category')
    client_id = _uuid(c.get('id'), 'category.id')
    name = CATEGORY_FIELDS['name'](c.get('name'))
    description = CATEGORY_FIELDS['description'](c.get('description', ''))
    _require_inventory_write(actor)
    existing = _own_new_row(Category, client_id, device, 'category')
    if existing is not None:
        return _answer(existing, [], description=existing.description)
    _check_category_name(name)
    flags = _actor_flags(actor)
    category = Category.objects.create(
        client_id=client_id, name=name, description=description, is_active=True,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    _finish_create(Category, category, device, actor, 'category', flags)
    return _answer(category, flags, description=category.description)


def apply_supplier_create(device, op, actor):
    s = _obj(_obj(op.payload, 'payload').get('supplier'), 'supplier')
    client_id = _uuid(s.get('id'), 'supplier.id')
    values = {f: SUPPLIER_FIELDS[f](s.get(f, '' if f == 'contact_person' else None))
              for f in ('name', 'email', 'phone', 'address', 'contact_person')}
    _require_inventory_write(actor)
    existing = _own_new_row(Supplier, client_id, device, 'supplier')
    if existing is not None:
        return _answer(existing, [])
    flags = _actor_flags(actor)
    supplier = Supplier.objects.create(
        client_id=client_id, is_active=True, device_id=device.device_code, source_device='mobile-pos',
        created_by=actor, updated_by=actor, **values,
    )
    _finish_create(Supplier, supplier, device, actor, 'supplier', flags)
    return _answer(supplier, flags)


def apply_location_create(device, op, actor):
    loc = _obj(_obj(op.payload, 'payload').get('location'), 'location')
    client_id = _uuid(loc.get('id'), 'location.id')
    name = LOCATION_FIELDS['name'](loc.get('name'))
    _require_inventory_write(actor)
    existing = _own_new_row(Location, client_id, device, 'location')
    if existing is not None:
        return _answer(existing, [])
    _check_location_name(device.branch, name)
    flags = _actor_flags(actor)
    location = Location.objects.create(
        client_id=client_id, branch=device.branch, name=name, is_active=True,
        device_id=device.device_code, source_device='mobile-pos', created_by=actor, updated_by=actor,
    )
    _finish_create(Location, location, device, actor, 'place', flags)
    return _answer(location, flags)


# --- edits ------------------------------------------------------------------

def _apply_edit(device, op, actor, *, key, model, fields, label, check_name):
    body = _obj(op.payload, 'payload')
    client_id = _uuid(_obj(body.get(key), key).get('id'), f'{key}.id')
    changes = _obj(body.get('changes'), 'changes')
    base = _obj(body.get('base'), 'base')
    unknown = set(changes) - set(fields)
    if unknown:
        raise OpRejected('malformed', f'Unknown {label} field: {sorted(unknown)[0]}.')
    if not changes:
        raise OpRejected('malformed', 'The edit changes nothing.')
    values = {field: fields[field](new) for field, new in changes.items()}
    _require_inventory_write(actor)

    obj = model.objects.select_for_update().filter(client_id=client_id).first()
    if obj is None:
        # Made on the phone and not uploaded yet: the create is sent first.
        raise OpRejected(f'{key}_not_synced', f'The {label} has not reached the server yet.', retry=True)
    if model is Location and obj.branch_id not in (None, device.branch_id):
        raise OpRejected('location_wrong_branch', 'This place belongs to a different branch.')

    clashes = [f for f, new in values.items() if getattr(obj, f) != new and (f not in base or getattr(obj, f) != base[f])]
    if clashes:
        raise OpRejected(
            'changed_on_server',
            f'The {label} "{obj.name}" was changed on the server ({", ".join(clashes)}) after this phone '
            'last downloaded it, so the server version was kept.',
        )
    changed = {f: v for f, v in values.items() if getattr(obj, f) != v}
    if 'name' in changed:
        check_name(obj, changed['name'])
    flags = _actor_flags(actor)
    if changed:
        for field, new in changed.items():
            setattr(obj, field, new)
        obj.updated_by = actor
        obj.save()
    Device.objects.filter(pk=device.pk).update(last_sync_at=timezone.now())
    _audit(model, obj, f'Offline edit of {label} "{obj.name}" accepted with flags', flags, device, actor)
    return _answer(obj, flags)


def apply_category_update(device, op, actor):
    return _apply_edit(
        device, op, actor, key='category', model=Category, fields=CATEGORY_FIELDS, label='category',
        check_name=lambda obj, name: _check_category_name(name, obj.pk),
    )


def apply_supplier_update(device, op, actor):
    return _apply_edit(
        device, op, actor, key='supplier', model=Supplier, fields=SUPPLIER_FIELDS, label='supplier',
        check_name=lambda obj, name: None,
    )


def apply_location_update(device, op, actor):
    return _apply_edit(
        device, op, actor, key='location', model=Location, fields=LOCATION_FIELDS, label='place',
        check_name=lambda obj, name: _check_location_name(obj.branch, name, obj.pk),
    )


REFERENCE_HANDLERS = {
    'category.create': apply_category_create,
    'category.update': apply_category_update,
    'supplier.create': apply_supplier_create,
    'supplier.update': apply_supplier_update,
    'location.create': apply_location_create,
    'location.update': apply_location_update,
}
