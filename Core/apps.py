from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'Core'

    def ready(self):
        import Core.audit  # noqa: F401
        import Core.checks  # noqa: F401
        import Core.memberships  # noqa: F401
        from Core.tenancy import install_drf_hook

        install_drf_hook()

        from Core import rls  # D13 rehearsal; does nothing unless RLS_REHEARSAL is on
        rls.install()