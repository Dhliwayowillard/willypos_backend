"""
Keep each user's membership in step with ``User.role`` / ``User.branch``
during the transition (Phase 2 until Release D).

Today's screens still edit ``role`` and ``branch`` on the user. Until Release B
reads memberships, every save of a (non-platform) user mirrors those into the
user's membership of the single business, so memberships are complete when
request scoping switches over.

* Only when exactly one business exists; with several, nothing is guessed.
* An OWNER membership is never changed here except ``is_active`` (the OWNER
  is managed by ``create_business_owner`` and, later, ownership transfer).
* Platform administrators have no membership (D3).
"""
from django.db.models.signals import post_save
from django.dispatch import receiver

WIDE = {'ADMIN', 'MANAGER'}


def _single_business_id():
    from Core.models import CompanyProfile
    ids = list(CompanyProfile.objects.order_by().values_list('pk', flat=True)[:2])
    return ids[0] if len(ids) == 1 else None


def sync_membership(user):
    from Core.models import BusinessMembership
    if user.is_platform_admin or getattr(user, '_skip_membership_sync', False):
        return None
    from Core.tenancy import current_business_id
    # A user created by someone signed in to a business joins that business;
    # otherwise the single business (transition), never a guess.
    business_id = current_business_id() or _single_business_id()
    if business_id is None:
        return None
    membership = BusinessMembership.objects.filter(user=user, business_id=business_id).first()
    if membership is None:
        membership = BusinessMembership(user=user, business_id=business_id)
    elif membership.role == BusinessMembership.OWNER:
        if membership.is_active != user.is_active:
            membership.is_active = user.is_active
            membership.save(update_fields=['is_active'])
        return membership
    membership.role = user.role
    membership.all_branches = user.role in WIDE
    membership.is_active = user.is_active
    membership.employee_id = user.employee_id or ''
    membership.save()
    wanted = set() if membership.all_branches or not user.branch_id else {user.branch_id}
    if set(membership.branches.values_list('pk', flat=True)) != wanted:
        membership.branches.set(wanted)
    return membership


@receiver(post_save, dispatch_uid='Core.memberships.sync_on_user_save')
def _sync_on_user_save(sender, instance, raw=False, **kwargs):
    from django.conf import settings
    if raw or sender._meta.label != settings.AUTH_USER_MODEL:
        return
    sync_membership(instance)


def sync_missing_memberships():
    """
    Give every non-platform user without any membership one in the single
    business (transition). Called when the original business is first
    created, so later requests never have to create memberships themselves.
    """
    from django.contrib.auth import get_user_model
    if _single_business_id() is None:
        return 0
    User = get_user_model()
    count = 0
    for user in User.objects.filter(is_platform_admin=False, memberships__isnull=True):
        if sync_membership(user) is not None:
            count += 1
    return count
