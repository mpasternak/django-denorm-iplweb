import logging
import select
import sys
import time

from django.core.management.base import BaseCommand
from django.db import InterfaceError, OperationalError, connection, connections

from denorm.conf import settings as denorm_settings
from denorm import pgdriver
from denorm.db import const
from denorm.tasks import flush_via_queue

logger = logging.getLogger(__name__)

# Errors that mean "the LISTEN connection is dead, reconnect": the driver's
# own classes (psycopg or psycopg2, whichever is installed) raised on the raw
# connection, plus Django's wrappers raised through its cursor.
_CONNECTION_ERRORS = (
    *pgdriver.DRIVER_OPERATIONAL_ERRORS,
    *pgdriver.DRIVER_INTERFACE_ERRORS,
    OperationalError,
    InterfaceError,
    # On hard backend termination the cursor's reply is empty and psycopg2
    # raises AttributeError on a NoneType inside its result parsing path.
    AttributeError,
)


class Command(BaseCommand):

    help = (
        "Runs a process that checks for dirty fields and updates them in regular intervals. "
        "Survives transient DB connection drops (failover, pg_terminate_backend, "
        "pooler reconnect) by re-establishing the LISTEN with exponential backoff."
    )

    # Base/cap for the reconnect backoff; reset to the base on every successful
    # (re)connection so a flapping DB never accumulates an ever-growing wait.
    base_backoff = 1.0
    max_backoff = 30.0

    # Finite select() timeout (seconds). A blocking (None) wait could never
    # notice a silently dead connection between NOTIFYs, nor wake to shut down;
    # a periodic keepalive poll surfaces a dead connection so handle() reconnects.
    select_timeout = 30.0

    # Live reconnect backoff, re-read by handle() after each loop so a reset
    # performed by _listen_loop on connect takes effect.
    _backoff = base_backoff

    # Outage tracking (time.monotonic() values). _outage_started is set on the
    # first failed connection and cleared once LISTEN succeeds again;
    # _last_outage_error rate-limits the ERROR (see _report_connection_loss).
    _outage_started = None
    _last_outage_error = None

    # Set by request_stop() (from another thread) to end handle() at the next
    # select() wakeup or reconnect attempt. Used by tests that run the daemon
    # in a background thread and must not leave it running.
    _stop_requested = False

    def request_stop(self):
        self._stop_requested = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--run-once",
            action="store_true",
            help="Used for testing. Causes event loop to run once. ",
        )

    def handle(self, run_once=False, **options):
        self._backoff = self.base_backoff
        while True:
            try:
                self._listen_loop(run_once=run_once)
            except KeyboardInterrupt:
                sys.exit()
            except _CONNECTION_ERRORS as e:
                self._report_connection_loss(e)
                # Drop Django's cached connection so the next .cursor() call
                # establishes a fresh driver connection.
                try:
                    connections["default"].close()
                except Exception:
                    logger.exception("denorm_queue: error closing stale connection")
                time.sleep(self._backoff)
                self._backoff = min(self.max_backoff, self._backoff * 2)
                if run_once or self._stop_requested:
                    return
                continue
            else:
                # Clean exit (run_once=True path) — don't loop forever.
                return

    def _report_connection_loss(self, exc):
        """Log a failed (re)connection: WARNING during the grace period, then
        an ERROR at most every DENORM_QUEUE_OUTAGE_REPEAT seconds.

        The ERROR message is deliberately constant (no elapsed time, no error
        text) so error trackers that group by message, such as Rollbar, fold a
        whole outage into one item; the details are in the WARNING logged on
        every attempt.
        """
        now = time.monotonic()
        if self._outage_started is None:
            self._outage_started = now
        down_for = now - self._outage_started

        logger.warning(
            "denorm_queue: lost LISTEN connection (%s: %s); database unreachable "
            "for %.0fs; reconnecting in %.1fs",
            type(exc).__name__,
            exc,
            down_for,
            self._backoff,
        )

        grace = denorm_settings.DENORM_QUEUE_OUTAGE_GRACE
        repeat = denorm_settings.DENORM_QUEUE_OUTAGE_REPEAT
        if down_for < grace:
            return
        if self._last_outage_error is not None and now - self._last_outage_error < repeat:
            return
        self._last_outage_error = now
        logger.error(
            "denorm_queue: database unreachable for longer than %ds (%s); "
            "denormalized fields are not being recomputed until it is back",
            grace,
            type(exc).__name__,
        )

    def _listen_loop(self, run_once=False):
        """Inner loop. Raises on connection loss; caller reconnects."""
        # The cursor is only needed to issue LISTEN; close it promptly (a
        # long-lived daemon must not leak one cursor per reconnect). LISTEN is
        # registered on the connection itself and outlives the cursor.
        with connection.cursor() as crs:
            pg_con = connection.connection
            pgdriver.set_autocommit(pg_con)
            crs.execute(f"LISTEN {const.DENORM_QUEUE_NAME}")

        # We connected: clear any accumulated reconnect backoff so the next drop
        # starts waiting from the base again.
        self._backoff = self.base_backoff

        if self._outage_started is not None:
            logger.warning(
                "denorm_queue: database connection restored after %.0fs",
                time.monotonic() - self._outage_started,
            )
            self._outage_started = None
            self._last_outage_error = None

        logger.info("denorm_queue: listening on channel '%s'", const.DENORM_QUEUE_NAME)

        # Spec 1.2: PostgreSQL does not queue NOTIFYs for disconnected
        # listeners. Dirty rows accumulated while we were down (deploy,
        # failover) would otherwise sit until the next unrelated write —
        # kick one flush for the backlog. Singleton dedups if one is queued.
        flush_via_queue.delay()

        ran_once = False
        while True:
            if (ran_once and run_once) or self._stop_requested:
                return
            ran_once = True

            try:
                # Return value is ignored: we redispatch on both readiness and
                # keepalive timeout (see below); select() is only the wait.
                select.select([pg_con], [], [], self.select_timeout)
            except InterruptedError:
                # A signal (e.g. SIGTERM during graceful shutdown) interrupted
                # the wait. Loop again; KeyboardInterrupt still propagates to
                # handle() for a clean exit.
                continue
            # Reading the connection raises on a dead connection — propagate so
            # handle() can reconnect with backoff. On a keepalive timeout we
            # still read, so a connection that died silently between NOTIFYs is
            # surfaced. Spec 1.1: the notifications are discarded, not kept, or
            # this daemon leaks memory under sustained write traffic (see
            # pgdriver.drain_notifies). The payload is empty; arrival is the
            # only signal.
            pgdriver.drain_notifies(pg_con)
            # Dispatch on BOTH a NOTIFY and a pure keepalive timeout. The
            # keepalive dispatch is a bounded lost-wakeup backstop: a marker can
            # be committed while a flush_via_queue is mid-run and have its NOTIFY
            # deduped by the Singleton lock — or land in an empty-snapshot run
            # that schedules no chord — leaving the marker with no pending task
            # and no future NOTIFY (Postgres does not re-deliver it). Without a
            # periodic redispatch it would sit until the next unrelated write.
            # flush_via_queue is a Singleton whose empty-snapshot path returns
            # immediately, so an idle redispatch every select_timeout is cheap.
            flush_via_queue.delay()
