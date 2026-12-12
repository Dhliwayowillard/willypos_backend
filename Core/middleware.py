from .audit import set_current_user


class AuditUserMiddleware:
    """Expose the authenticated user to audit signal handlers."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        set_current_user(user if getattr(user, 'is_authenticated', False) else None)
        try:
            return self.get_response(request)
        finally:
            set_current_user(None)

class TenantContextMiddleware:
    """
    Start every request with no business (Phase 2 request scoping).

    API authentication then sets the caller's business (``Core.tenancy``).
    Until it does, business-data queries return nothing. The Django admin,
    which only platform staff can use, runs unscoped.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .tenancy import NO_BUSINESS, UNSET, set_current_business, reset_current_business
        unscoped = request.path.startswith('/admin/')
        token = set_current_business(UNSET if unscoped else NO_BUSINESS)
        request.business_id = None
        try:
            return self.get_response(request)
        finally:
            reset_current_business(token)
