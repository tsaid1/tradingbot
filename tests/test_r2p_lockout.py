"""THE IDENTITY LOCKOUT on the runtime path (correction round 2, the review of 9b41e1f, before
merge item 2), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real
``ibapi``. No socket, no private file, invented data only.

The lead's decision with the reviewer: under ``LOCKED_OUT`` in paper mode the securing of the exits
stays allowed (a cancel adds no exposure, and the order session's own identity gate still binds
it). So the binding's ``watch`` (at the start of every cycle and between cycles) still reads,
cancels a sold exit's sibling and cancels an entry past its send deadline; NOTHING is placed or
amended by any path, no post is read and nothing is decided.
"""
from __future__ import annotations

import time

import pytest

pytest.importorskip("ibapi")

from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, STOP_MOVE_TEXT, PaperRun
from test_r2p_end_to_end import opened
from test_r2p_sibling import cancels, events, received
from test_r2p_timing import unfilled_entry

from tradingbot.runtime.operator_apply import LOCKED_OUT, session_state

# what the fake may be asked while locked out: reads, and the cancels of ``watch``
READS = {"REQ_ALL_OPEN_ORDERS", "REQ_COMPLETED_ORDERS", "REQ_EXECUTIONS", "REQ_POSITIONS",
         "CANCEL_POSITIONS"}


def lock_out(run: PaperRun) -> None:
    """The service's own lockout (another account identity), as its probe engages it."""
    run.service._lockout(run.clock(), "ACCOUNT_MISMATCH", "an invented other account")
    assert session_state(run.service.store)["state"] == LOCKED_OUT


def acting_calls(run: PaperRun) -> list[str]:
    """Every call that could place or amend, at the binding and at the order session, recorded
    from now on."""
    seen: list[str] = []
    for obj, names in ((run.broker, ("submit", "modify", "modify_condition")),
                       (run.session, ("place", "modify", "modify_condition"))):
        for name in names:
            real, label = getattr(obj, name), f"{type(obj).__name__}.{name}"

            def record(*a, _real=real, _name=label, **kw):
                seen.append(_name)
                return _real(*a, **kw)
            setattr(obj, name, record)
    return seen


def test_under_a_lockout_only_reads_and_the_cancels_of_watch_reach_the_broker(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        lock_out(run)
        acting = acting_calls(run)
        frames, seen = len(run.frames()), len(run.tws.requests)
        cursor, decided = run.service.source.cursor(), len(run.decisions())
        # instructions that would place, amend and close, written while locked out
        for text in (STOP_MOVE_TEXT, CLOSE_TEXT, ENTRY_TEXT):
            run.post(text)
        # the stop sells with the broker's group off: the target is a sold exit's sibling
        run.tws.oca_broker_cancels = False
        run.tws.set_index(6649.0)
        received(run, stop)
        for _ in range(2):
            run.advance(5)
            assert run.cycle().skipped == "identity_lockout"
        # the securing ran in the locked-out cycle itself (its look at the start of the cycle):
        # the target cancelled by the binding and confirmed by a read
        assert cancels(run) == [target] and run.tws.orders[target].status == "Cancelled"
        run.service._paper_wait(0.3, time.sleep)  # between two cycles: nothing more to do
        assert cancels(run) == [target]
        (rec,) = events(run, "PAPER_SIBLING_SECURED")
        assert rec["cancelled_by"] == "this binding" and rec["confirmed_by_read"] is True
        # and nothing else: no frame, no placement or amendment by any path, no post read
        assert len(run.frames()) == frames and acting == []
        asked = {n for n, _ in run.tws.requests[seen:]}
        assert asked <= READS | {"CANCEL_ORDER"}, asked
        assert run.service.source.cursor() == cursor and len(run.decisions()) == decided
        # the lockout's alert says what paper mode does and that it ends the session
        (alert,) = [a for a in run.service.store.alerts(open_only=True)
                    if a["key"] == "BROKER:IDENTITY"]
        assert "nothing is placed or amended" in alert["detail"]
        assert "cannot be cleared" in alert["detail"]


def test_under_a_lockout_an_entry_past_its_deadline_is_still_cancelled(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        entry = unfilled_entry(run)
        lock_out(run)
        acting = acting_calls(run)
        seen = len(run.tws.requests)
        run.advance((run.broker.next_deadline() - run.clock()).total_seconds() + 0.1)
        assert run.cycle().skipped == "identity_lockout"
        assert cancels(run) == [entry] and run.tws.orders[entry].status == "Cancelled"
        assert acting == []
        assert {n for n, _ in run.tws.requests[seen:]} <= READS | {"CANCEL_ORDER"}


def test_without_the_lockout_the_same_posts_would_have_acted(tmp_path):
    """The control: the same instructions, not locked out, are read and decided."""
    with PaperRun(tmp_path) as run:
        opened(run)
        run.post(STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(2)
        assert len(run.frames()) == 4 and run.decisions()[-1]["status"] == "EXECUTED"
