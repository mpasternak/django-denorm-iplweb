"""Queue self-convergence + flush-internal NOTIFY suppression (audit #2).

These tests prove:

A. ``flush_via_queue`` self-converges across a CROSS-OBJECT cascade using a
   Celery chord whose callback re-dispatches the flush until the dirty table
   is empty — WITHOUT relying on the (now suppressed) flush-internal NOTIFY.
B. flush-internal marker INSERTs no longer NOTIFY the queue channel (a session
   GUC ``denorm.flushing`` set with SET LOCAL guards the trigger), while genuine
   ORM writes still NOTIFY.
C. ``flush_batch`` isolates per-pair failures: one bad object cannot stall the
   whole round (the chord callback still fires) and its marker persists for the
   next convergence round.

Run with:
    uv run pytest tests/test_queue_convergence.py -v
"""

from __future__ import annotations

import logging
import select
import time

import pytest
from django.contrib.contenttypes.models import ContentType

from denorm.db import const

# ---------------------------------------------------------------------------
# 1. Queue self-converges across a CROSS-OBJECT cascade, NOTIFY suppressed.
# ---------------------------------------------------------------------------


def test_flush_via_queue_self_converges_cross_object_cascade(
    transactional_db, denorm_triggers, live_worker
):
    """The critical test.

    Post.response_count @depend_on_related("self", type="backward"): a child
    Post's recompute cascades to its PARENT (a DIFFERENT object) via the
    backward dependency trigger. We dirty ONLY the child so the parent is NOT
    in the initial flush_via_queue snapshot. With a real worker (eager OFF) we
    submit ONE flush_via_queue. The chord callback must re-discover the parent
    marker created during the child's flush and re-dispatch until the dirty
    table drains — proving self-convergence WITHOUT relying on flush-internal
    NOTIFY (which is suppressed by the GUC).
    """
    from test_app.models import Forum, Post

    from denorm import denorms, tasks
    from denorm.models import DirtyInstance

    forum = Forum.objects.create(title="conv")
    parent = Post.objects.create(forum=forum, title="parent")
    child = Post.objects.create(forum=forum, title="child", response_to=parent)
    # Settle setup, then start from a clean dirty table.
    denorms.flush()
    DirtyInstance.objects.all().delete()
    assert not DirtyInstance.objects.exists()

    parent.refresh_from_db()
    assert parent.response_count == 1  # one direct response

    # Add a grandchild so the parent's response_count must become 2. Dirty
    # ONLY the child (the grandchild's direct parent). The child's recompute
    # cascades UP to the (grand)parent — a cross-object marker that is NOT in
    # the initial snapshot and (with NOTIFY suppressed) is ONLY drained by the
    # chord re-dispatch.
    Post.objects.create(forum=forum, title="grandchild", response_to=child)
    DirtyInstance.objects.all().delete()  # clear markers from the create
    post_ct = ContentType.objects.get_for_model(Post)
    DirtyInstance.objects.create(
        content_type=post_ct, object_id=child.pk, func_name="response_count"
    )
    assert list(
        DirtyInstance.objects.values_list("content_type_id", "object_id").distinct()
    ) == [(post_ct.pk, child.pk)], "only the child must be in the initial snapshot"

    # ONE dispatch over the real broker. Self-convergence (chord re-dispatch)
    # must drain the cascade to the parent without any further kick from us.
    result = tasks.flush_via_queue.delay()
    assert type(result).__name__ != "EagerResult", (
        "expected a real (non-eager) dispatch under live_worker; got EagerResult"
    )

    deadline = time.time() + 30
    while DirtyInstance.objects.exists() and time.time() < deadline:
        time.sleep(0.2)

    assert not DirtyInstance.objects.exists(), (
        "flush_via_queue did NOT self-converge: cross-object cascade markers "
        "remain. The chord callback must re-dispatch until the dirty table is "
        "empty (NOTIFY is suppressed during flush, so the queue cannot rely on "
        "it to rediscover cross-object cascades)."
    )

    parent.refresh_from_db()
    child.refresh_from_db()
    assert child.response_count == 1, f"child.response_count={child.response_count}"
    assert parent.response_count == 2, (
        f"parent.response_count={parent.response_count}; the grandchild cascade "
        "did not reach the parent — queue did not drain the cross-object chain."
    )


# ---------------------------------------------------------------------------
# 2. Pass cap: a non-convergent flush stops at DENORM_MAX_QUEUE_PASSES.
# ---------------------------------------------------------------------------


def test_flush_via_queue_pass_cap(transactional_db, denorm_triggers, live_worker):
    """Simulate a non-convergent denorm: every flush_batch round re-inserts a
    marker. The chord loop must stop at DENORM_MAX_QUEUE_PASSES — no infinite
    chord — and log an error. Deterministic: we patch the batch unit to leave
    exactly one fresh marker each round.
    """
    from unittest.mock import patch

    from test_app.models import Forum

    from denorm import tasks
    from denorm.models import DirtyInstance

    forum = Forum.objects.create(title="cap")
    forum_ct = ContentType.objects.get_for_model(Forum)
    DirtyInstance.objects.all().delete()
    DirtyInstance.objects.create(content_type=forum_ct, object_id=forum.pk)

    call_count = {"n": 0}

    def fake_flush_single(content_type_id, object_id, *a, **kw):
        # Always-dirty: delete the claimed marker, then re-insert one so the
        # table is never empty -> the chord must re-dispatch every pass.
        call_count["n"] += 1
        DirtyInstance.objects.filter(
            content_type_id=content_type_id, object_id=object_id
        ).delete()
        DirtyInstance.objects.create(
            content_type_id=content_type_id, object_id=object_id
        )

    cap = 4
    with (
        patch("denorm.denorms.flush_single", side_effect=fake_flush_single),
        patch("denorm.conf.settings.DENORM_MAX_QUEUE_PASSES", cap),
    ):
        tasks.flush_via_queue.delay()
        # Let the bounded chord loop run to exhaustion.
        deadline = time.time() + 30
        # Once the cap is hit, no further dispatch happens, so call_count
        # stabilises. Wait until it stops growing for a short quiet period.
        last = -1
        stable_since = None
        while time.time() < deadline:
            now = call_count["n"]
            if now == last:
                if stable_since is None:
                    stable_since = time.time()
                elif time.time() - stable_since > 2.0:
                    break
            else:
                last = now
                stable_since = None
            time.sleep(0.2)

    # The chord must have stopped: bounded by the pass cap, not infinite.
    # _pass starts at 0; passes 0..cap-1 each run one flush_batch -> cap calls,
    # the pass==cap dispatch aborts. Allow a small margin for timing.
    assert call_count["n"] <= cap + 1, (
        f"flush_via_queue ran flush_single {call_count['n']} times; the chord "
        f"loop must stop at DENORM_MAX_QUEUE_PASSES={cap}."
    )
    assert call_count["n"] >= cap, (
        f"flush_via_queue only ran {call_count['n']} times; expected ~{cap} "
        "passes before the cap aborts."
    )
    # Markers remain (non-convergent) — proves it stopped, did not drain.
    assert DirtyInstance.objects.exists()


# ---------------------------------------------------------------------------
# 3. NOTIFY suppressed during flush (Part B GUC guard).
# ---------------------------------------------------------------------------


def _drain_notifies(pg_con, timeout=2.0):
    """Wait on a raw LISTEN connection (psycopg2 or psycopg 3) for NOTIFY
    messages, the way denorm_queue does; return how many arrived."""
    from denorm import pgdriver

    deadline = time.time() + timeout
    received = 0
    while time.time() < deadline:
        if select.select([pg_con], [], [], 0.2) != ([], [], []):
            received += pgdriver.drain_notifies(pg_con)
            if received:
                break
    return received


def test_notify_suppressed_during_flush_but_not_genuine_write(
    transactional_db, denorm_triggers
):
    """A genuine ORM write fires a NOTIFY on the denorm queue channel; a
    denorms.flush() (its marker INSERTs) fires NO NOTIFY. Proves the
    ``denorm.flushing`` GUC guard in the trigger function.
    """
    from test_app.models import Forum, Post

    from denorm import denorms
    from denorm.models import DirtyInstance

    # Raw LISTEN connection on a SECOND backend (mirror the deadlock-suite
    # reconnect test). Must be its own driver connection (psycopg2 or psycopg
    # 3, whichever Django uses) in autocommit.
    from django.db import connections

    from denorm import pgdriver

    listen_wrapper = connections.create_connection("default")
    listen_wrapper.ensure_connection()
    listen_conn = listen_wrapper.connection
    pgdriver.set_autocommit(listen_conn)
    try:
        with listen_conn.cursor() as cur:
            cur.execute(f"LISTEN {const.DENORM_QUEUE_NAME};")

        # A cross-object cascade so the FLUSH itself inserts markers (for a
        # different object) — that is the marker-INSERT-during-flush whose
        # NOTIFY we must suppress. response_count: a child's recompute marks
        # its parent.
        forum = Forum.objects.create(title="notify")
        parent = Post.objects.create(forum=forum, title="parent")
        child = Post.objects.create(forum=forum, title="child", response_to=parent)
        denorms.flush()
        DirtyInstance.objects.all().delete()
        _drain_notifies(listen_conn, timeout=1.0)  # clear setup notifies

        # (a) Genuine write: creating a Post fires triggers -> marker INSERTs
        # -> NOTIFY must fire.
        Post.objects.create(forum=forum, title="gc", response_to=child)
        genuine = _drain_notifies(listen_conn, timeout=3.0)
        assert genuine, (
            "a genuine ORM write did NOT NOTIFY the denorm queue channel — "
            "the trigger must still notify for real writes."
        )

        # (b) flush(): marker INSERTs happen inside flush_single's transaction
        # with denorm.flushing='on' -> NO NOTIFY. The cross-object cascade
        # (child -> parent response_count) guarantees flush_single's own saves
        # insert fresh markers — without the GUC guard these would NOTIFY.
        assert DirtyInstance.objects.exists(), "expected markers to flush"
        denorms.flush()
        assert not DirtyInstance.objects.exists(), "flush did not drain"
        suppressed = _drain_notifies(listen_conn, timeout=3.0)
        assert suppressed == 0, (
            "denorms.flush() fired a NOTIFY on the denorm queue channel; "
            "flush-internal marker INSERTs must be suppressed via the "
            "denorm.flushing GUC."
        )
    finally:
        listen_wrapper.close()


# ---------------------------------------------------------------------------
# 4. Inline flush() still converges and settles values (regression).
# ---------------------------------------------------------------------------


def test_inline_flush_still_converges(transactional_db, denorm_triggers):
    """Suppressing flush-internal NOTIFY must not affect inline flush(): it
    self-converges via its own outer loop and settles denorm values.
    """
    from test_app.models import Forum, Post

    from denorm import denorms
    from denorm.models import DirtyInstance

    forum = Forum.objects.create(title="inline")
    parent = Post.objects.create(forum=forum, title="parent")
    child = Post.objects.create(forum=forum, title="child", response_to=parent)
    grandchild = Post.objects.create(  # noqa: F841
        forum=forum, title="grandchild", response_to=child
    )

    denorms.flush()
    assert not DirtyInstance.objects.exists(), "inline flush did not drain"

    forum.refresh_from_db()
    parent.refresh_from_db()
    child.refresh_from_db()
    assert forum.post_count == 3
    assert parent.response_count == 2
    assert child.response_count == 1


# ---------------------------------------------------------------------------
# 5. Migration 0019 applies forward + reverse cleanly; trigger still works.
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_migration_0019_forward_and_reverse():
    """0019 (conditional NOTIFY) applies forward and reverses to the
    unconditional 0016 version; the notify function exists after each.
    """
    from django.db import connection as conn

    def func_src():
        with conn.cursor() as c:
            c.execute(
                "SELECT pg_get_functiondef(oid) FROM pg_proc "
                "WHERE proname = 'notify_django_denorm_queue'"
            )
            row = c.fetchone()
            return row[0] if row else None

    from django.db.migrations.executor import MigrationExecutor

    # Forward to 0019 (current head): the guard must be present.
    executor = MigrationExecutor(conn)
    executor.migrate([("denorm", "0019_conditional_notify_during_flush")])
    src = func_src()
    assert src is not None
    assert "denorm.flushing" in src, (
        "0019 forward did not install the conditional NOTIFY guard"
    )

    # Reverse to 0018: unconditional NOTIFY restored, no guard.
    executor = MigrationExecutor(conn)
    executor.migrate([("denorm", "0018_alter_dirtyinstance_content_type_and_more")])
    src = func_src()
    assert src is not None
    assert "denorm.flushing" not in src, (
        "0019 reverse did not restore the unconditional NOTIFY function"
    )

    # Migrate forward again so we leave the DB at head for other tests.
    executor = MigrationExecutor(conn)
    executor.migrate([("denorm", "0019_conditional_notify_during_flush")])
    assert "denorm.flushing" in func_src()


# ---------------------------------------------------------------------------
# 6. flush_batch isolates per-pair failures (audit #2 hardening).
# ---------------------------------------------------------------------------


def test_flush_batch_per_pair_isolation(transactional_db, denorm_triggers, caplog):
    """One bad object in a batch must not prevent the other pairs in the same
    flush_batch call from being processed, must not raise (so the chord
    callback fires), must log the error with the failing (ct, oid) pair, and
    must leave the failing object's DirtyInstance marker in place (it was
    never claimed/deleted because flush_single's transaction rolled back, so
    the next convergence round will retry it).

    RED scenario (pre-fix): flush_batch propagates the exception from the bad
    pair, so the two good pairs after/before it are NOT processed and the
    task itself raises — preventing the chord callback from running.

    GREEN (post-fix): the exception is caught, logged at ERROR/EXCEPTION
    level, iteration continues, and the task returns normally.
    """
    from unittest.mock import patch

    from test_app.models import Forum

    from denorm import denorms, tasks
    from denorm.models import DirtyInstance

    # Create three Forum objects so we have three distinct (ct, oid) pairs.
    f_good1 = Forum.objects.create(title="good1")
    f_bad = Forum.objects.create(title="bad")
    f_good2 = Forum.objects.create(title="good2")

    forum_ct = ContentType.objects.get_for_model(Forum)
    ct_id = forum_ct.pk

    # Flush/settle denorm state, then start from a clean dirty table.
    denorms.flush()
    DirtyInstance.objects.all().delete()

    # Insert a DirtyInstance marker for the bad object only; the good
    # objects do NOT have markers (flush_single for them is a no-op / they
    # get claimed cleanly).  We only care that the bad object's marker is NOT
    # removed (it was never claimed) and the other pairs don't raise.
    # For isolation clarity, give all three a marker.
    DirtyInstance.objects.create(content_type=forum_ct, object_id=f_good1.pk)
    DirtyInstance.objects.create(content_type=forum_ct, object_id=f_bad.pk)
    DirtyInstance.objects.create(content_type=forum_ct, object_id=f_good2.pk)

    pairs = [(ct_id, f_good1.pk), (ct_id, f_bad.pk), (ct_id, f_good2.pk)]

    boom = RuntimeError("synthetic non-transient failure for bad object")

    # Save a reference to the real flush_single BEFORE patching so we can call
    # it for the good objects without recursing into the mock.
    _real_flush_single = denorms.flush_single

    def selective_flush_single(content_type_id, object_id, **kw):
        if object_id == f_bad.pk:
            raise boom
        # Call the pre-patch flush_single for good objects.
        return _real_flush_single(content_type_id, object_id, **kw)

    with (
        patch("denorm.denorms.flush_single", side_effect=selective_flush_single),
        caplog.at_level(logging.ERROR, logger="denorm.tasks"),
    ):
        # .run() bypasses Celery serialization/Singleton and executes the
        # task body directly — ideal for unit-testing the body logic.
        # If the task raises, this line is never reached and the test fails.
        tasks.flush_batch.run(pairs=pairs)

    # 1. Task must NOT raise — the chord callback depends on this.
    # (If flush_batch raised, this line would not be reached.)

    # 2. The good objects' markers must have been deleted (flush_single ran).
    assert not DirtyInstance.objects.filter(
        content_type=forum_ct, object_id=f_good1.pk
    ).exists(), "good1's DirtyInstance marker was not cleaned up"
    assert not DirtyInstance.objects.filter(
        content_type=forum_ct, object_id=f_good2.pk
    ).exists(), "good2's DirtyInstance marker was not cleaned up"

    # 3. The bad object's marker MUST still exist: flush_single's transaction
    #    rolled back (it raised), so the marker was never deleted.
    assert DirtyInstance.objects.filter(
        content_type=forum_ct, object_id=f_bad.pk
    ).exists(), (
        "bad object's DirtyInstance marker was removed even though flush_single "
        "raised — the marker must persist for retry on the next round"
    )

    # 4. The error must have been logged with the failing pair visible.
    error_records = [
        r for r in caplog.records if r.levelno >= logging.ERROR
    ]
    assert error_records, (
        "flush_batch did not log any ERROR/EXCEPTION for the failing pair; "
        "silent swallow is forbidden — the error must be logged with context"
    )
    # At least one record should mention the content_type_id and object_id.
    combined = " ".join(r.getMessage() for r in error_records)
    assert str(ct_id) in combined or str(f_bad.pk) in combined, (
        f"logged error does not mention the failing pair "
        f"(ct={ct_id}, oid={f_bad.pk}): {combined!r}"
    )
