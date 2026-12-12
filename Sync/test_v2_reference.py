"""Sync v2: offline categories and suppliers (Option A)."""
import uuid

from Core.models import AuditLog
from Inventory.models import Category, Location, Supplier
from Sync.models import SyncOperation
from Sync.test_v2_documents import DocsBase


class RefBase(DocsBase):
    def cat_create(self, *, cid=None, name='Tools', description='', actor=None, op_id=None):
        return self._op('category.create', {
            'category': {'id': cid or str(uuid.uuid4()), 'name': name, 'description': description},
        }, actor or self.manager, op_id)

    def cat_update(self, cid, changes, base, actor=None, op_id=None):
        return self._op('category.update', {
            'edit': {'id': str(uuid.uuid4())}, 'category': {'id': cid},
            'changes': changes, 'base': base,
        }, actor or self.manager, op_id)

    def sup_create(self, *, sid=None, name='Acme Ltd', email='orders@acme.com', phone='0771234567',
                   address='1 Main St', contact='Jo', actor=None, op_id=None):
        return self._op('supplier.create', {
            'supplier': {'id': sid or str(uuid.uuid4()), 'name': name, 'email': email, 'phone': phone,
                         'address': address, 'contact_person': contact},
        }, actor or self.manager, op_id)

    def make_cat(self, **kw):
        cid = str(uuid.uuid4())
        res = self.one(self.cat_create(cid=cid, **kw))
        self.assertEqual(res['status'], 'ACKED', res)
        return cid


class CategoryCreateTests(RefBase):
    def test_category_is_created_with_the_phone_id(self):
        cid = str(uuid.uuid4())
        res = self.one(self.cat_create(cid=cid, name='Garden', description='Pots and soil'))
        self.assertEqual(res['status'], 'ACKED', res)
        c = Category.objects.get(pk=res['result']['server_id'])
        self.assertEqual(str(c.client_id), cid)
        self.assertEqual((c.name, c.description, c.is_active), ('Garden', 'Pots and soil', True))
        self.assertEqual((c.device_id, c.source_device, c.created_by), (self.code, 'mobile-pos', self.manager))

    def test_repeat_with_a_new_operation_returns_the_same_category(self):
        cid = str(uuid.uuid4())
        first = self.one(self.cat_create(cid=cid))
        second = self.one(self.cat_create(cid=cid))
        self.assertEqual(second['status'], 'ACKED', second)
        self.assertEqual(first['result']['server_id'], second['result']['server_id'])
        self.assertEqual(Category.objects.filter(name='Tools').count(), 1)

    def test_taken_name_is_quarantined_not_merged(self):
        Category.objects.create(name='Tools', created_by=self.manager, updated_by=self.manager)
        res = self.one(self.cat_create(name='tools'))
        self.assertEqual(res['status'], 'QUARANTINED', res)
        self.assertEqual(res['code'], 'name_taken')
        self.assertEqual(Category.objects.filter(name__iexact='tools').count(), 1)

    def test_user_without_inventory_write_is_refused(self):
        res = self.one(self.cat_create(actor=self.cashier))
        self.assertEqual(res['status'], 'QUARANTINED', res)
        self.assertEqual(res['code'], 'permission')
        self.assertFalse(Category.objects.filter(name='Tools').exists())

    def test_id_used_by_another_device_is_refused(self):
        cid = str(uuid.uuid4())
        Category.objects.create(
            name='Other', client_id=cid, device_id='SOMEONE-ELSE', created_by=self.manager, updated_by=self.manager)
        res = self.one(self.cat_create(cid=cid, name='Mine'))
        self.assertEqual(res['code'], 'category_id_clash')

    def test_malformed_input_is_quarantined(self):
        for payload in (
            {'category': {'id': 'nope', 'name': 'X'}},
            {'category': {'id': str(uuid.uuid4()), 'name': '   '}},
            {'category': {'id': str(uuid.uuid4()), 'name': 'x' * 101}},
            {'category': 'x'},
        ):
            res = self.one(self._op('category.create', payload, self.manager))
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), payload)

    def test_deactivated_actor_is_flagged_but_accepted(self):
        self.manager.is_active = False
        self.manager.save()
        res = self.one(self.cat_create())
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual([f['code'] for f in res['result']['flags']], ['inactive_actor'])
        self.assertTrue(AuditLog.objects.filter(model_label='Inventory.Category').exists())


class CategoryUpdateTests(RefBase):
    def test_edit_applies_to_the_server(self):
        cid = self.make_cat(name='Tools', description='old')
        res = self.one(self.cat_update(
            cid, {'name': 'Hand tools', 'is_active': False},
            {'name': 'Tools', 'is_active': True}))
        self.assertEqual(res['status'], 'ACKED', res)
        c = Category.objects.get(client_id=cid)
        self.assertEqual((c.name, c.description, c.is_active), ('Hand tools', 'old', False))
        self.assertEqual(res['result']['name'], 'Hand tools')
        self.assertEqual(c.updated_by, self.manager)

    def test_edit_of_a_field_changed_on_the_server_keeps_the_server_value(self):
        cid = self.make_cat(name='Tools')
        Category.objects.filter(client_id=cid).update(name='Hardware')
        res = self.one(self.cat_update(cid, {'name': 'Hand tools'}, {'name': 'Tools'}))
        self.assertEqual(res['status'], 'QUARANTINED', res)
        self.assertEqual(res['code'], 'changed_on_server')
        self.assertEqual(Category.objects.get(client_id=cid).name, 'Hardware')

    def test_a_clash_on_one_field_changes_none_of_them(self):
        cid = self.make_cat(name='Tools', description='a')
        Category.objects.filter(client_id=cid).update(description='b')
        res = self.one(self.cat_update(
            cid, {'name': 'Hand tools', 'description': 'c'}, {'name': 'Tools', 'description': 'a'}))
        self.assertEqual(res['code'], 'changed_on_server')
        c = Category.objects.get(client_id=cid)
        self.assertEqual((c.name, c.description), ('Tools', 'b'))

    def test_a_change_to_a_different_field_is_not_a_clash(self):
        cid = self.make_cat(name='Tools', description='a')
        Category.objects.filter(client_id=cid).update(description='b')
        res = self.one(self.cat_update(cid, {'name': 'Hand tools'}, {'name': 'Tools'}))
        self.assertEqual(res['status'], 'ACKED', res)
        c = Category.objects.get(client_id=cid)
        self.assertEqual((c.name, c.description), ('Hand tools', 'b'))

    def test_value_already_on_the_server_is_accepted(self):
        cid = self.make_cat(name='Tools')
        Category.objects.filter(client_id=cid).update(name='Hand tools')
        res = self.one(self.cat_update(cid, {'name': 'Hand tools'}, {'name': 'Tools'}))
        self.assertEqual(res['status'], 'ACKED', res)

    def test_rename_to_a_taken_name_is_quarantined(self):
        Category.objects.create(name='Paint', created_by=self.manager, updated_by=self.manager)
        cid = self.make_cat(name='Tools')
        res = self.one(self.cat_update(cid, {'name': 'PAINT'}, {'name': 'Tools'}))
        self.assertEqual(res['code'], 'name_taken')
        self.assertEqual(Category.objects.get(client_id=cid).name, 'Tools')

    def test_unknown_category_asks_to_retry_later(self):
        res = self.one(self.cat_update(str(uuid.uuid4()), {'name': 'X'}, {'name': 'Y'}))
        self.assertEqual(res['status'], 'RETRY', res)
        self.assertEqual(res['code'], 'category_not_synced')

    def test_user_without_inventory_write_is_refused(self):
        cid = self.make_cat()
        res = self.one(self.cat_update(cid, {'name': 'X'}, {'name': 'Tools'}, actor=self.cashier))
        self.assertEqual(res['code'], 'permission')
        self.assertEqual(Category.objects.get(client_id=cid).name, 'Tools')

    def test_malformed_edits_are_quarantined(self):
        cid = self.make_cat()
        for changes in ({}, {'colour': 'red'}, {'is_active': 'no'}, {'name': ''}):
            res = self.one(self.cat_update(cid, changes, {'name': 'Tools'}))
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), changes)

    def test_the_same_operation_sent_twice_is_a_duplicate(self):
        cid = self.make_cat(name='Tools')
        op = self.cat_update(cid, {'name': 'Hand tools'}, {'name': 'Tools'})
        self.one(op)
        again = self.one(op)
        self.assertEqual(again['status'], 'ACKED', again)
        self.assertTrue(again.get('duplicate'))
        self.assertEqual(SyncOperation.objects.filter(operation_id=op['op_id']).count(), 1)


class SupplierCreateTests(RefBase):
    def test_supplier_is_created_with_the_phone_id(self):
        sid = str(uuid.uuid4())
        res = self.one(self.sup_create(sid=sid))
        self.assertEqual(res['status'], 'ACKED', res)
        s = Supplier.objects.get(pk=res['result']['server_id'])
        self.assertEqual(str(s.client_id), sid)
        self.assertEqual((s.name, s.email, s.phone, s.address, s.contact_person, s.is_active),
                         ('Acme Ltd', 'orders@acme.com', '0771234567', '1 Main St', 'Jo', True))
        self.assertEqual((s.device_id, s.source_device, s.created_by), (self.code, 'mobile-pos', self.manager))

    def test_repeat_returns_the_same_supplier(self):
        sid = str(uuid.uuid4())
        first = self.one(self.sup_create(sid=sid))
        second = self.one(self.sup_create(sid=sid))
        self.assertEqual(first['result']['server_id'], second['result']['server_id'])
        self.assertEqual(Supplier.objects.filter(name='Acme Ltd').count(), 1)

    def test_same_name_is_allowed_like_on_the_web(self):
        self.one(self.sup_create())
        res = self.one(self.sup_create())
        self.assertEqual(res['status'], 'ACKED', res)
        self.assertEqual(Supplier.objects.filter(name='Acme Ltd').count(), 2)

    def test_user_without_inventory_write_is_refused(self):
        res = self.one(self.sup_create(actor=self.cashier))
        self.assertEqual(res['code'], 'permission')
        self.assertFalse(Supplier.objects.exists())

    def test_invalid_details_are_quarantined(self):
        for kw in ({'email': 'nope'}, {'phone': 'x' * 21}, {'name': ' '}, {'address': ''}):
            res = self.one(self.sup_create(**kw))
            self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'malformed'), kw)
        self.assertFalse(Supplier.objects.exists())


class SupplierUpdateTests(RefBase):
    def make_sup(self, **kw):
        sid = str(uuid.uuid4())
        self.assertEqual(self.one(self.sup_create(sid=sid, **kw))['status'], 'ACKED')
        return sid

    def sup_update(self, sid, changes, base, actor=None):
        return self._op('supplier.update', {'supplier': {'id': sid}, 'changes': changes, 'base': base},
                        actor or self.manager)

    def test_edit_and_deactivate_apply(self):
        sid = self.make_sup()
        res = self.one(self.sup_update(sid, {'phone': '0779999999', 'is_active': False},
                                       {'phone': '0771234567', 'is_active': True}))
        self.assertEqual(res['status'], 'ACKED', res)
        s = Supplier.objects.get(client_id=sid)
        self.assertEqual((s.phone, s.is_active, s.name), ('0779999999', False, 'Acme Ltd'))

    def test_server_change_wins(self):
        sid = self.make_sup()
        Supplier.objects.filter(client_id=sid).update(phone='111')
        res = self.one(self.sup_update(sid, {'phone': '222'}, {'phone': '0771234567'}))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'changed_on_server'))
        self.assertEqual(Supplier.objects.get(client_id=sid).phone, '111')

    def test_invalid_values_and_permission(self):
        sid = self.make_sup()
        res = self.one(self.sup_update(sid, {'email': 'bad'}, {'email': 'orders@acme.com'}))
        self.assertEqual(res['code'], 'malformed')
        res = self.one(self.sup_update(sid, {'name': 'X'}, {'name': 'Acme Ltd'}, actor=self.cashier))
        self.assertEqual(res['code'], 'permission')

    def test_unknown_supplier_retries(self):
        res = self.one(self.sup_update(str(uuid.uuid4()), {'name': 'X'}, {'name': 'Y'}))
        self.assertEqual((res['status'], res['code']), ('RETRY', 'supplier_not_synced'))


class LocationTests(RefBase):
    def loc_create(self, *, lid=None, name='Back room', actor=None):
        return self._op('location.create', {'location': {'id': lid or str(uuid.uuid4()), 'name': name}},
                        actor or self.manager)

    def loc_update(self, lid, changes, base, actor=None):
        return self._op('location.update', {'location': {'id': lid}, 'changes': changes, 'base': base},
                        actor or self.manager)

    def test_create_uses_the_device_branch(self):
        lid = str(uuid.uuid4())
        res = self.one(self.loc_create(lid=lid))
        self.assertEqual(res['status'], 'ACKED', res)
        loc = Location.objects.get(client_id=lid)
        self.assertEqual((loc.branch, loc.name, loc.is_active, loc.device_id), (self.branch, 'Back room', True, self.code))

    def test_repeat_returns_the_same_place(self):
        lid = str(uuid.uuid4())
        a = self.one(self.loc_create(lid=lid))
        b = self.one(self.loc_create(lid=lid))
        self.assertEqual(a['result']['server_id'], b['result']['server_id'])

    def test_same_name_in_the_branch_is_quarantined(self):
        res = self.one(self.loc_create(name='shop'))
        self.assertEqual((res['status'], res['code']), ('QUARANTINED', 'name_taken'))

    def test_same_name_in_another_branch_is_fine(self):
        res = self.one(self.loc_create(name='Elsewhere'))
        self.assertEqual(res['status'], 'ACKED', res)

    def test_rename_and_deactivate(self):
        lid = str(uuid.uuid4())
        self.one(self.loc_create(lid=lid))
        res = self.one(self.loc_update(lid, {'name': 'Store', 'is_active': False},
                                       {'name': 'Back room', 'is_active': True}))
        self.assertEqual(res['status'], 'ACKED', res)
        loc = Location.objects.get(client_id=lid)
        self.assertEqual((loc.name, loc.is_active), ('Store', False))

    def test_server_change_wins(self):
        lid = str(uuid.uuid4())
        self.one(self.loc_create(lid=lid))
        Location.objects.filter(client_id=lid).update(name='Depot')
        res = self.one(self.loc_update(lid, {'name': 'Store'}, {'name': 'Back room'}))
        self.assertEqual(res['code'], 'changed_on_server')

    def test_rename_to_a_name_in_use_is_quarantined(self):
        lid = str(uuid.uuid4())
        self.one(self.loc_create(lid=lid))
        res = self.one(self.loc_update(lid, {'name': 'SHOP'}, {'name': 'Back room'}))
        self.assertEqual(res['code'], 'name_taken')

    def test_another_branchs_place_cannot_be_edited(self):
        res = self.one(self.loc_update(str(self.other_loc.client_id), {'name': 'X'}, {'name': 'Elsewhere'}))
        self.assertEqual(res['code'], 'location_wrong_branch')
        self.assertEqual(Location.objects.get(pk=self.other_loc.pk).name, 'Elsewhere')

    def test_cashier_is_refused(self):
        res = self.one(self.loc_create(actor=self.cashier))
        self.assertEqual(res['code'], 'permission')


class DownloadFieldTests(RefBase):
    def test_snapshot_sends_description_and_contact_person(self):
        self.make_cat(name='Garden', description='Pots')
        self.one(self.sup_create())
        client = self.client_for(self.cashier, self.dev['device_id'], self.dev['device_token'])
        cats = client.get('/api/sync/v2/snapshot/?entity=categories').json()['rows']
        sups = client.get('/api/sync/v2/snapshot/?entity=suppliers').json()['rows']
        self.assertIn('Pots', [c['description'] for c in cats])
        self.assertEqual([s['contact_person'] for s in sups], ['Jo'])
