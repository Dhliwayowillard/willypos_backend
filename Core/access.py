def is_privileged_user(user):
    if not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_superuser', False):
        return True
    return getattr(user, 'role', None) in {'ADMIN', 'MANAGER'}


def has_business_wide_access(user):
    """
    Roles that may see every branch of the business: ADMIN, MANAGER and the
    superuser (until Phase 2 replaces these with OWNER memberships and an
    explicit platform role).
    """
    return is_privileged_user(user)


def branch_scoped_queryset(queryset, user, branch_lookup='branch'):
    """
    Deny by default. Business-wide roles see every branch; anyone else sees
    only their own branch, and a user with no branch sees nothing.

    (Before D11 a non-privileged user without a branch saw every branch.)
    """
    if not getattr(user, 'is_authenticated', False):
        return queryset.none()
    if has_business_wide_access(user):
        return queryset

    branch_id = getattr(user, 'branch_id', None)
    if not branch_id:
        return queryset.none()

    return queryset.filter(**{f'{branch_lookup}_id': branch_id})