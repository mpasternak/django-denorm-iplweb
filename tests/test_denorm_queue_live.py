"""denorm_queue against a real PostgreSQL, on whichever driver Django uses
(psycopg2 or psycopg 3).

The daemon runs in a background thread with flush_via_queue replaced by a
mock, so only its own work is checked: a NOTIFY wakes it and dispatches a
flush, and after its LISTEN backend is terminated it reconnects, LISTENs
again and keeps dispatching on NOTIFY.
"""

from __future__ import annotations

import logging
import threading
import time
from unittest.mock import patch

from django.db import connections

from denorm.db import const
from denorm.management.commands.denorm_queue import Command


def _listener_pids():
    with connections["default"].cursor() as c:
        c.execute(
            "SELECT pid FROM pg_stat_activity WHERE query ILIKE %s",
            [f"LISTEN {const.DENORM_QUEUE_NAME}%"],
        )
        return {row[0] for row in c.fetchall()}


def _notify():
    with connections["default"].cursor() as c:
        c.execute(f"NOTIFY {const.DENORM_QUEUE_NAME}")


def _wait_for(predicate, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def test_daemon_dispatches_on_notify_and_reconnects_after_backend_kill(transactional_db, caplog):
    cmd = Command()
    # Long enough that the keepalive redispatch cannot account for a dispatch
    # the test attributes to a NOTIFY; short enough for request_stop() to end
    # the thread quickly.
    cmd.select_timeout = 3.0
    errors = []

    with patch("denorm.management.commands.denorm_queue.flush_via_queue") as flush:

        def run():
            try:
                cmd.handle()
            except BaseException as exc:  # noqa: BLE001 - reported by the assertions below
                errors.append(exc)
            finally:
                connections["default"].close()

        thread = threading.Thread(target=run, daemon=True, name="denorm_queue_live")
        with caplog.at_level(logging.WARNING, logger="denorm.management.commands.denorm_queue"):
            thread.start()
            try:
                # 1. LISTEN registered; the on-connect backlog kick dispatched once.
                _wait_for(lambda: _listener_pids(), 10, "denorm_queue never issued LISTEN")
                _wait_for(lambda: flush.delay.call_count >= 1, 5, "no on-connect dispatch")
                (first_pid,) = _listener_pids()

                # 2. A NOTIFY wakes the daemon well before the keepalive timeout.
                before = flush.delay.call_count
                started = time.monotonic()
                _notify()
                _wait_for(lambda: flush.delay.call_count > before, 2, "NOTIFY did not dispatch a flush")
                assert time.monotonic() - started < cmd.select_timeout

                # 3. Kill the LISTEN backend: the daemon must notice, reconnect
                # (base backoff 1 s) and LISTEN on a new backend.
                with connections["default"].cursor() as c:
                    c.execute("SELECT pg_terminate_backend(%s)", [first_pid])
                _wait_for(
                    lambda: _listener_pids() - {first_pid},
                    15,
                    "denorm_queue did not LISTEN again after its backend was terminated",
                )
                assert thread.is_alive(), f"denorm_queue died: {errors!r}"

                # 4. And it still dispatches on NOTIFY over the new connection.
                _wait_for(lambda: flush.delay.call_count >= before + 2, 5, "no on-reconnect dispatch")
                before = flush.delay.call_count
                _notify()
                _wait_for(lambda: flush.delay.call_count > before, 2, "NOTIFY after reconnect did not dispatch")
            finally:
                cmd.request_stop()
                thread.join(timeout=10)

    assert not thread.is_alive(), "denorm_queue did not stop on request_stop()"
    assert not errors, f"denorm_queue raised: {errors!r}"

    # The drop was reported as a lost connection, and the reconnect as such.
    assert any("lost LISTEN connection" in r.getMessage() for r in caplog.records)
    assert any("connection restored" in r.getMessage() for r in caplog.records)
