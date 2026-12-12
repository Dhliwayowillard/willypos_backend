"""
D13 rehearsal: PostgreSQL row-level security as a second layer under the
application's business scoping (Core/tenancy.py). STAGING ONLY. Owner decision
2026-12-10: rehearse on staging now; production is decided after Release D.

Off unless ``RLS_REHEARSAL=True``. When on:

- Each business table gets a policy, forced even for the table owner:
      visible / writable  <=>  bypass is on  OR  business_id = the connection's business
- Before every query the connection is told the current business, from the
  same context the application uses:
      no context (UNSET: commands, migrations, signals outside requests) -> bypass on
      NO_BUSINESS (a signed-in user without a business)                  -> nothing visible
      a business id                                                      -> that business only
- A superuser ignores row-level security, so the rehearsal must connect as an
  ordinary role (scripts/staging/rls_rehearsal.sh creates one).

Code that deliberately reads across businesses during a request (platform
screens, ``.unscoped`` lookups) must say so with ``platform_access()``; the
rehearsal finds every place that needs it.
"""
import contextlib
import contextvars

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.backends.signals import connection_created
from django.db.models.signals import post_migrate

POLICY = 'willypos_business_isolation'
_platform = contextvars.ContextVar('willypos_rls_platform', default=False)


def enabled():
    return bool(getattr(settings, 'RLS_REHEARSAL', False))


@contextlib.contextmanager
def platform_access():
    """Mark a deliberate cross-business read or write (platform level)."""
    token = _platform.set(True)
    try:
        yield
    finally:
        _platform.reset(token)


def platform_function(fn):
    """Decorator form of ``platform_access()`` for code that is cross-business by design."""
    import functools

    @functools.wraps(fn)
    def inner(*args, **kwargs):
        with platform_access():
            return fn(*args, **kwargs)
    return inner


def business_tables():
    from .tenancy import TENANT_PARENTS
    labels = list(TENANT_PARENTS) + ['Sync.ChangeLog']
    tables = []
    for label in labels:
        model = apps.get_model(label)
        if 'business' in {f.name for f in model._meta.fields}:
            tables.append(model._meta.db_table)
    return sorted(set(tables))


def policy_sql():
    rule = ("current_setting('willypos.bypass', true) = 'on' OR "
            "business_id = NULLIF(current_setting('willypos.business_id', true), '')::bigint")
    statements = []
    for table in business_tables():
        q = f'"{table}"'
        statements += [
            f'ALTER TABLE {q} ENABLE ROW LEVEL SECURITY',
            f'ALTER TABLE {q} FORCE ROW LEVEL SECURITY',
            f'DROP POLICY IF EXISTS {POLICY} ON {q}',
            f'CREATE POLICY {POLICY} ON {q} USING ({rule}) WITH CHECK ({rule})',
        ]
    return statements


def remove_sql():
    statements = []
    for table in business_tables():
        q = f'"{table}"'
        statements += [f'DROP POLICY IF EXISTS {POLICY} ON {q}',
                       f'ALTER TABLE {q} NO FORCE ROW LEVEL SECURITY',
                       f'ALTER TABLE {q} DISABLE ROW LEVEL SECURITY']
    return statements


def _wanted():
    from .tenancy import NO_BUSINESS, UNSET, _current_business
    if _platform.get():
        return ('', 'on')
    state = _current_business.get()
    if state is UNSET:
        return ('', 'on')
    if state is NO_BUSINESS:
        return ('', 'off')
    return (str(int(state)), 'off')


def _wrapper(execute, sql, params, many, context):
    conn = context['connection']
    wanted = _wanted()
    if getattr(conn, '_willypos_rls_state', None) != wanted:
        # A separate plain driver cursor: no recursion into this wrapper, and it also
        # works when the query itself uses a named (server-side) cursor.
        with conn.connection.cursor() as raw:
            raw.execute("SELECT set_config('willypos.business_id', %s, false), "
                        "set_config('willypos.bypass', %s, false)", wanted)
        conn._willypos_rls_state = wanted
    return execute(sql, params, many, context)


def _on_connection(sender, connection, **kwargs):
    connection._willypos_rls_state = None
    if _wrapper not in connection.execute_wrappers:
        connection.execute_wrappers.append(_wrapper)


def _install_policies(sender, using='default', **kwargs):
    if sender.label != 'Core':
        return
    from django.db import connections
    with connections[using].cursor() as cursor:
        for statement in policy_sql():
            cursor.execute(statement)


def install():
    """Called from CoreConfig.ready()."""
    if not enabled():
        return
    connection_created.connect(_on_connection, dispatch_uid='willypos_rls_connection')
    post_migrate.connect(_install_policies, dispatch_uid='willypos_rls_policies')
    if connection.connection is not None:  # already open (e.g. shell)
        _on_connection(None, connection)
