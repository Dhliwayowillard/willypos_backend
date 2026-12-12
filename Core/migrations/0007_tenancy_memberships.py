"""
Phase 2, step 8 (part 1): a membership of the existing business for every
existing user (D2, D18; approved 9 December 2026).

* Role: the user's current role. ADMIN stays ADMIN (D2); nobody becomes OWNER
  here. The OWNER is a new account (D1), created by
  ``manage.py create_business_owner``.
* ADMIN and MANAGER: all branches, so nothing changes for them (plan
  section 7). Everyone else: their current branch. AUDITOR is not widened
  automatically (D18 (b)): all-branch access is granted per person.
* Users with no branch who are not ADMIN or MANAGER get a membership with no
  branch, which grants no branch data (as since D11). ``tenancy_audit``-style
  listing: ``manage.py membership_report``.
* Platform administrators (``is_platform_admin``) get no membership (D3).
* Accounts keep ``role``, ``branch`` and superuser status unchanged; those stop
  being the source of truth only in Release D (step 10).

Reverse: every membership is deleted.
"""
from django.db import migrations

WIDE = {'ADMIN', 'MANAGER'}


def create_memberships(apps, schema_editor):
    CompanyProfile = apps.get_model('Core', 'CompanyProfile')
    Membership = apps.get_model('Core', 'BusinessMembership')
    User = apps.get_model('Accounts', 'User')
    ids = list(CompanyProfile.objects.order_by('pk').values_list('pk', flat=True))
    users = User.objects.filter(is_platform_admin=False)
    if not users.exists():
        return
    if len(ids) != 1:
        raise RuntimeError(
            f'Step 8 stopped: expected exactly one business, found {len(ids)}. '
            'Memberships are never assigned by guessing.'
        )
    business_id = ids[0]
    # bulk_create: no save signals, so no audit rows from the migration.
    rows = []
    for user in users.order_by('pk'):
        if Membership.objects.filter(user_id=user.pk, business_id=business_id).exists():
            continue
        rows.append(Membership(
            user_id=user.pk,
            business_id=business_id,
            role=user.role,
            all_branches=user.role in WIDE,
            employee_id=user.employee_id or '',
            is_active=user.is_active,
        ))
    Membership.objects.bulk_create(rows)
    Through = Membership.branches.through
    links = []
    for membership in Membership.objects.filter(business_id=business_id, all_branches=False):
        branch_id = User.objects.filter(pk=membership.user_id).values_list('branch_id', flat=True).first()
        if branch_id is not None:
            links.append(Through(businessmembership_id=membership.pk, branch_id=branch_id))
    Through.objects.bulk_create(links, ignore_conflicts=True)


def delete_memberships(apps, schema_editor):
    Membership = apps.get_model('Core', 'BusinessMembership')
    quote = schema_editor.quote_name
    schema_editor.execute(f'DELETE FROM {quote(Membership.branches.through._meta.db_table)}')
    schema_editor.execute(f'DELETE FROM {quote(Membership._meta.db_table)}')


class Migration(migrations.Migration):
    dependencies = [
        ('Core', '0006_tenancy_required'),
        ('Accounts', '0003_tenancy_expand'),
    ]

    operations = [migrations.RunPython(create_memberships, delete_memberships)]
