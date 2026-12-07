"""The few places where denorm talks to the PostgreSQL driver directly.

Django's PostgreSQL backend works with either psycopg (3) or psycopg2: it
imports psycopg when it is installed and falls back to psycopg2 otherwise.
denorm follows whatever Django picked, so neither driver is a hard
dependency and nothing here imports a driver that may not be installed.

Almost everything goes through Django's connection; the driver is touched
only by the ``denorm_queue`` LISTEN loop (autocommit, reading notifications
off the raw connection) and by ``denorm.retry`` (telling a lost connection
apart from other errors).
"""

from __future__ import annotations


def _import_driver_errors():
    operational = []
    interface = []
    try:
        import psycopg
    except ImportError:
        pass  # psycopg (3) not installed; psycopg2 may be
    else:
        operational.append(psycopg.OperationalError)
        interface.append(psycopg.InterfaceError)
    try:
        import psycopg2
    except ImportError:
        pass  # psycopg2 not installed; psycopg (3) may be
    else:
        operational.append(psycopg2.OperationalError)
        interface.append(psycopg2.InterfaceError)
    return tuple(operational), tuple(interface)


# Driver-level exception classes of every installed driver. Django wraps
# driver errors raised through its cursors in django.db.OperationalError /
# InterfaceError, but code working on the raw connection (the LISTEN loop)
# sees the driver's own classes.
DRIVER_OPERATIONAL_ERRORS, DRIVER_INTERFACE_ERRORS = _import_driver_errors()


def is_psycopg3():
    """True if Django's PostgreSQL backend uses psycopg (3), False for psycopg2."""
    from django.db.backends.postgresql.psycopg_any import is_psycopg3 as _is_psycopg3

    return _is_psycopg3


def set_autocommit(pg_con):
    """Switch a raw driver connection to autocommit, so NOTIFYs are delivered
    without waiting for a transaction to end.

    This bypasses Django's bookkeeping on purpose: the connection is used
    only for LISTEN until it is closed.
    """
    if is_psycopg3():
        if not pg_con.autocommit:
            pg_con.autocommit = True
    else:
        import psycopg2.extensions

        pg_con.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)


def drain_notifies(pg_con):
    """Read whatever the server sent on a LISTEN connection and discard the
    notifications; return how many there were.

    Call it after select() reports the socket readable or times out. It
    raises the driver's OperationalError (or InterfaceError) when the
    connection is dead, which is how a connection that died silently between
    NOTIFYs is noticed.

    The notifications must be removed, not only read: psycopg2 appends each
    one to ``connection.notifies`` and never removes them, so a daemon that
    only polls leaks memory under sustained write traffic.

    psycopg (3) is read through its libpq wrapper (``connection.pgconn``):
    ``consume_input()`` is the equivalent of psycopg2's ``poll()``, and
    taking notifications with ``pgconn.notifies()`` bypasses the
    connection's notify handler, so they never pile up in psycopg's own
    backlog of notifications received outside ``Connection.notifies()``.
    This works the same on every psycopg 3 release Django supports
    (``Connection.notifies(timeout=...)`` exists only since 3.2).
    """
    if is_psycopg3():
        pgconn = pg_con.pgconn
        pgconn.consume_input()
        count = 0
        while pgconn.notifies() is not None:
            count += 1
        return count

    pg_con.poll()
    count = len(pg_con.notifies)
    del pg_con.notifies[:]
    return count
