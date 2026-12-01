"""Default exit mode, review R2-1 / R2-4 / R2-6 / S1 / N1: one inconsistent broker read must not
remove the stop that came back after an exit ended unfilled, and a live exit must never combine
with a stop placed again to reverse the position.

Before: an exit that had ended (its stop placed again) and was then shown working at the broker
(a stale open-orders read, or a broker that flips) was revived and its restored stop cancelled;
when the broker showed it ended again, the once-per-exit gate never placed the stop again.

The rule (``_revived_exits_ended``, ``_cancel_revived_exits``, ``_ExitMarks.may_restore``): a
revived exit shown ended (absent from the open orders, its intent ended by its completed row) on
``exit_no_trace_lookups`` reads counted by time (spread over ``settle_seconds``; nested syncs at
one moment are one read) is cancelled and the cancel confirmed. Only a confirmed cancel, or its
own fill, ends it again (EXIT_ENDED_AGAIN, its EXIT_SEEN_AFTER_ITS_END record resolved); then the
stop it is owed may come back under the unchanged evidence rule, at most
STOP_RESTORES_AFTER_REVIVAL times per exit. An unconfirmed cancel opens EXIT_CANCEL_UNCONFIRMED and
places nothing; the cancel is asked again after a new run of reads, at most
REVIVED_EXIT_CANCEL_ATTEMPTS times.

SimBroker (strict), invented data only: the invented ticker of execution_harness and invented,
deliberately odd levels.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import SYMBOL, Harness, action, open_action

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution.broker import AckLost, BrokerError, OrderSide, OrderStatus, OrderType
from tradingbot.execution.coordinator import (
    EXIT_CANCEL_UNCONFIRMED,
    EXIT_CANCELLED_TO_CONFIRM_END,
    EXIT_ENDED_AGAIN,
    EXIT_REVIVED_CANCEL_REQUESTED,
    EXIT_SEEN_AFTER_ITS_END,
    REVIVED_EXIT_CANCEL_ATTEMPTS,
    STOP_RESTORES_AFTER_REVIVAL,
    UNPROTECTED_POSITION,
)
from tradingbot.execution.store import IntentState
from tradingbot.models import Action, MockPolicy

STOP, TARGET = "47.63", "56.29"
FALLEN = ("46.91", "46.95")
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}
READS = 3  # ExecutionConfig.exit_no_trace_lookups by default; settle_seconds 10: one per 5 s


def harness(tmp_path, qty: int = 2, **config) -> Harness:
    return Harness(tmp_path, policy=MockPolicy(quantity=qty, quantity_per_add=2,
                                               max_notional_usd=Decimal(1000)), **config)


def opened(h: Harness, n: str = "1", qty: int = 2) -> str:
    out = h.execute(f"p{n}", open_action(f"open{n}", entry="50.02", stop=STOP, target=TARGET))
    assert out.filled_quantity == qty
    return out.idea_id


def close(h: Harness, behaviour: str, idea: str = "p1:open1", n: str = "1"):
    h.broker.script_next_submit(behaviour)
    return h.execute(f"c{n}", action(f"close{n}", Action.CLOSE, idea=idea))


def stops(h: Harness, idea: str | None = None) -> list:
    refs = None
    if idea is not None:
        refs = {r.order_ref for r in h.coord.store.orders() if r.idea_id == idea}
    return [o for o in h.broker.open_orders() if o.order_type == OrderType.STP
            and (refs is None or o.order_ref in refs)]


def kinds(h: Harness) -> list[str]:
    return [e.kind for e in h.coord.store.exceptions(open_only=True)]


def record(h: Harness, kind: str):
    [e] = [e for e in h.coord.store.exceptions(open_only=True) if e.kind == kind]
    return e


def held(h: Harness) -> int:
    return sum(p.quantity for p in h.broker.positions() if p.contract.symbol == SYMBOL)


def beyond_position(h: Harness) -> int:
    """Exit-side working quantity (one-cancels-other siblings once) less what the broker holds,
    from the broker's true state (the SimBroker's own rows, whatever a test's view hides)."""
    have = held(h)
    groups: dict[tuple, int] = {}
    for o in h.broker.__class__.open_orders(h.broker):
        if o.reduce_only:
            k = (o.side, o.parent_ref or o.order_ref)
            groups[k] = max(groups.get(k, 0), o.remaining)
    sells = sum(q for (side, _), q in groups.items() if side == OrderSide.SELL)
    buys = sum(q for (side, _), q in groups.items() if side == OrderSide.BUY)
    return max(sells - max(have, 0), buys - max(-have, 0))


def count(h: Harness, event: str, ref: str | None = None) -> int:
    return h.events(ref).count(event)


def marks_equal_journal(h: Harness) -> None:
    """The in-memory exit record equals a fresh pass over the journal (every slot)."""
    mem = h.coord._refresh_exit_marks()
    fresh: dict[str, C._ExitMarks] = {}
    for e in h.coord.store.journal():
        if e.event in C._ExitMarks.EVENTS and e.order_ref:
            fresh.setdefault(e.order_ref, C._ExitMarks(e.idea_id)).add(e)

    def tup(m):
        return tuple(getattr(m, k) for k in C._ExitMarks.__slots__ if k != "idea")
    assert set(mem) == set(fresh)
    for ref, m in fresh.items():
        assert tup(mem[ref]) == tup(m), ref
    revived = {r for r, m in fresh.items() if m.revived > m.ended_again}
    assert h.coord._revived_refs == revived


def flip(h: Harness, ref: str, status: str) -> None:
    """Test control: the broker shows the order working ('Submitted') or Rejected again."""
    with h.broker._tx() as c:
        if status == "Rejected":
            c.execute("UPDATE sim_orders SET status='Rejected', updated_at=? WHERE order_ref=? "
                      "AND status IN ('Submitted','PartiallyFilled')",
                      (h.clock.now().isoformat(), ref))
        else:
            c.execute("UPDATE sim_orders SET status=?, held=1, updated_at=? WHERE order_ref=? "
                      "AND status='Rejected'", (status, h.clock.now().isoformat(), ref))


def reject_working(h: Harness, ref: str) -> None:
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Rejected', reason='INVENTED_REST_REFUSED_0719', "
                  "updated_at=? WHERE order_ref=? AND status IN "
                  "('PendingSubmit','PreSubmitted','Submitted','PartiallyFilled')",
                  (h.clock.now().isoformat(), ref))


class Views:
    """Broker views for one sync at a time, installed again after every restart.
    'working': the ref is also listed working (Submitted) and not among the completed orders (a
    stale read of an ended order). 'ended': the ref is left out of the open orders and, while it
    is live at the broker, also listed Rejected among the completed orders (a live order hidden,
    its earlier rejection still listed). ``persist`` keeps a mode for every read until changed."""

    def __init__(self, h: Harness, ref: str):
        self.h, self.ref, self.mode, self.persist = h, ref, None, None
        self.install()

    def current(self):
        return self.mode or self.persist

    def install(self) -> None:
        b = self.h.broker
        real_open, real_done = b.open_orders, b.completed_orders

        def open_orders():
            got = real_open()
            if self.current() == "working" and self.ref not in {o.order_ref for o in got}:
                got = got + [o.model_copy(update={"status": OrderStatus.SUBMITTED})
                             for o in real_done() if o.order_ref == self.ref]
            elif self.current() == "ended":
                got = [o for o in got if o.order_ref != self.ref]
            return got

        def completed_orders(since=None):
            got = real_done(since)
            if self.current() == "working":
                got = [o for o in got if o.order_ref != self.ref]
            elif self.current() == "ended":
                got = got + [o.model_copy(update={"status": OrderStatus.REJECTED})
                             for o in real_open() if o.order_ref == self.ref]
            return got
        b.open_orders, b.completed_orders = open_orders, completed_orders

    def sync(self, mode: str | None, seconds: float = 5) -> None:
        self.mode = mode
        try:
            self.h.clock.advance(seconds)
            assert self.h.coord.sync() is True
        finally:
            self.mode = None

    def restart(self) -> None:
        self.h.restart()
        self.install()
        self.h.clock.advance(5)
        self.h.coord.recover()


def step(h: Harness, seconds: float = 5) -> None:
    h.clock.advance(seconds)
    assert h.coord.sync() is True


def confirm_reads(h: Harness, n: int = READS) -> None:
    for _ in range(n):
        step(h)
        assert beyond_position(h) <= 0
        marks_equal_journal(h)


# ---------------------------------------------------------------- P2: one stale read (g01, b01)


def test_one_stale_read_then_the_stop_comes_back_once_the_end_is_confirmed(tmp_path):
    h = harness(tmp_path)
    idea = opened(h)
    out = close(h, "REJECT")
    [first] = stops(h)
    assert first.remaining == 2
    v = Views(h, out.order_ref)

    v.sync("working")  # one stale read lists the rejected close as working
    assert h.coord.intent(out.order_ref).state == IntentState.WORKING
    assert not stops(h) and EXIT_SEEN_AFTER_ITS_END in kinds(h)
    marks_equal_journal(h)

    v.sync(None)  # read 1 shows it ended: counted, nothing more
    assert h.coord.intent(out.order_ref).state == IntentState.REJECTED
    assert count(h, EXIT_ENDED_AGAIN) == 0 and count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    rec = record(h, EXIT_SEEN_AFTER_ITS_END)  # true in this state too
    assert "then the broker showed it working" in rec.detail
    assert "until its end is confirmed" in rec.detail and "now shows" not in rec.detail
    v.sync(None)  # read 2
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0 and not stops(h)
    marks_equal_journal(h)

    v.sync(None)  # read 3, 10 s after read 1: cancel (a no-op here), confirmed, the stop back
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED, out.order_ref) == 1
    assert count(h, "CANCEL_CONFIRMED", out.order_ref) == 1
    [ended] = [e for e in h.coord.store.journal(out.order_ref) if e.event == EXIT_ENDED_AGAIN]
    assert ended.detail["evidence"] == "cancel confirmed" and ended.detail["state"] == "REJECTED"
    assert EXIT_SEEN_AFTER_ITS_END not in kinds(h)  # review R2-4
    [again] = stops(h)
    assert again.remaining == 2 and again.stop_price == Decimal(STOP)
    assert again.order_ref != first.order_ref and again.side == OrderSide.SELL
    assert UNPROTECTED_POSITION not in kinds(h)
    assert h.coord._protection(idea) == "CONFIRMED"
    note = record(h, EXIT_CANCELLED_TO_CONFIRM_END)
    assert "it did not execute" in note.detail and "normal path" in note.detail
    assert EXIT_CANCELLED_TO_CONFIRM_END in h.coord.intent(out.order_ref).reasons
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT", out.order_ref) == 2
    calls = h.broker.submit_calls
    confirm_reads(h, 4)
    assert h.broker.submit_calls == calls and count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
    v.restart()
    step(h)
    assert h.broker.submit_calls == 0 and len(stops(h)) == 1
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


@pytest.mark.parametrize("at", ["before", "between", "between_reads", "after_stop", "each"])
def test_a_restart_at_any_step_reaches_the_same_end_state(tmp_path, at):
    """A restart breaks the run of reads (in memory): the stop comes back READS reads after the
    last restart, the first of them the new process's own recovery sync."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    v = Views(h, out.order_ref)

    def maybe(here: str) -> bool:
        hit = at in (here, "each")
        if hit:
            v.restart()
        marks_equal_journal(h)
        return hit

    maybe("before")
    v.sync("working")
    assert not stops(h)
    if maybe("between"):
        for _ in range(READS - 1):
            assert not stops(h)
            v.sync(None)
    else:
        for _ in range(READS):
            v.sync(None)
    if at in ("between_reads", "each"):
        flip_back = h.coord.intent(out.order_ref)
        assert flip_back.state == IntentState.REJECTED
    maybe("between_reads")
    for _ in range(READS):
        v.sync(None)
    maybe("after_stop")
    v.sync(None)
    assert [s.remaining for s in stops(h)] == [2]
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert count(h, EXIT_ENDED_AGAIN) == 1 and count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 2
    v.restart()
    assert [s.remaining for s in stops(h)] == [2]
    marks_equal_journal(h)
    h.coord.close()


def test_after_a_restart_the_recovery_sync_is_the_first_counted_read(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    v = Views(h, out.order_ref)
    v.sync("working")
    v.restart()  # read 1 (rebuilds the revived set before reading)
    v.sync(None)  # read 2
    assert not stops(h)
    v.sync(None)  # read 3
    assert [s.remaining for s in stops(h)] == [2]
    h.coord.close()


# ---------------------------------------------------------------- P2: a broker that flips (a02b)


@pytest.mark.parametrize("restart", [False, True])
def test_three_held_one_filled_flip_working_and_rejected_again_gets_a_stop_for_two(
        tmp_path, restart):
    h = harness(tmp_path, qty=3)
    opened(h, qty=3)
    out = close(h, "REST")
    h.broker.fill(out.order_ref, quantity=1)
    reject_working(h, out.order_ref)
    step(h)
    assert [s.remaining for s in stops(h)] == [2]

    def again():
        if restart:
            h.restart()
            h.clock.advance(5)
            h.coord.recover()
        else:
            step(h)
        marks_equal_journal(h)

    flip(h, out.order_ref, "PartiallyFilled")
    again()
    assert not stops(h) and beyond_position(h) <= 0
    flip(h, out.order_ref, "Rejected")
    again()
    assert h.coord.intent(out.order_ref).state == IntentState.CANCELLED  # 1 of 3 filled
    assert not stops(h)
    confirm_reads(h)  # READS reads after the last restart
    assert [s.remaining for s in stops(h)] == [2]
    assert h.coord.ledger()[0].quantity == 2 and held(h) == 2
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert "executed 1 of 3" in record(h, EXIT_CANCELLED_TO_CONFIRM_END).detail
    h.broker.set_quote(SYMBOL, *FALLEN)
    step(h)
    assert held(h) == 0  # the stop protected the remaining two; never beyond flat
    h.coord.close()


def test_two_ideas_one_contract_the_other_idea_is_untouched(tmp_path):
    h = harness(tmp_path)
    p1 = opened(h, "1")
    p2 = opened(h, "2")

    def p2_orders():
        mine = {r.order_ref for r in h.coord.store.orders() if r.idea_id == p2}
        return sorted((o.order_ref, o.remaining, o.order_type.value)
                      for o in h.broker.open_orders() if o.order_ref in mine)
    other = p2_orders()
    h.broker.script_next_submit("REST")
    out = h.execute("c1", action("close1", Action.CLOSE, idea=p1))
    h.broker.fill(out.order_ref, quantity=1)
    reject_working(h, out.order_ref)
    step(h)
    assert [s.remaining for s in stops(h, p1)] == [1]
    flip(h, out.order_ref, "PartiallyFilled")
    step(h)
    assert not stops(h, p1)
    flip(h, out.order_ref, "Rejected")
    confirm_reads(h)
    assert [s.remaining for s in stops(h, p1)] == [1]
    h.restart()
    h.coord.recover()
    assert [s.remaining for s in stops(h, p1)] == [1]
    assert p2_orders() == other and h.coord._protection(p2) == "CONFIRMED"
    assert beyond_position(h) <= 0 and held(h) == 3
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- P1: the live case


@pytest.mark.parametrize("restart", [False, True])
def test_a_genuinely_live_revived_exit_that_fills_never_reverses(tmp_path, restart):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")

    def again():
        if restart:
            h.restart()
            h.clock.advance(5)
            h.coord.recover()
        else:
            step(h)
        marks_equal_journal(h)

    flip(h, out.order_ref, "Submitted")
    again()  # first seen working: the restored stop is cancelled in this same sync
    assert not stops(h) and beyond_position(h) <= 0
    again()
    assert not stops(h)
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    again()
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert set(kinds(h)) <= {"PROTECTIVE_TARGET_NOT_REPLACED"}
    [ended] = [e for e in h.coord.store.journal(out.order_ref) if e.event == EXIT_ENDED_AGAIN]
    assert ended.detail["evidence"] == "filled" and ended.detail["state"] == "FILLED"
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0  # its own fill ends it: no cancel
    h.coord.close()


@pytest.mark.parametrize("hidden", [1, 2])
@pytest.mark.parametrize("restart", [False, True])
def test_a_live_revived_exit_hidden_on_fewer_reads_than_needed_gets_no_stop_beside_it(
        tmp_path, hidden, restart):
    """a11 / a12 / a12c: the revived close is genuinely working; one or two reads hide it (left out
    of the open orders, its earlier rejection still listed). Nothing is cancelled and nothing is
    placed; it fills and the price falls: flat, never beyond."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    for _ in range(hidden):
        v.sync("ended")
        assert not stops(h) and beyond_position(h) <= 0
        if restart:
            v.restart()  # its recovery sync is a true read: the close is working
    v.sync(None)
    assert h.coord.intent(out.order_ref).state == IntentState.WORKING
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0 and count(h, EXIT_ENDED_AGAIN) == 0
    assert not stops(h) and count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    v.sync(None)
    assert held(h) == 0
    marks_equal_journal(h)
    h.coord.close()


def test_two_ended_reads_zero_seconds_apart_count_once(tmp_path):
    """a12b: reads 0 s apart are one read; even many of them never reach the cancel."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for _ in range(6):
        v.sync(None, seconds=0)
    assert h.coord._ended_reads[out.order_ref] and len(h.coord._ended_reads[out.order_ref]) == 1
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0 and not stops(h)
    assert beyond_position(h) <= 0
    v.persist = None
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    v.sync(None)
    assert held(h) == 0
    h.coord.close()


def test_nested_syncs_inside_one_execute_are_one_read(tmp_path):
    """a12f: one wrong 'ended' read, then a publisher post for another idea 1 s later: the syncs
    inside that execute() are not further reads; no stop comes back beside the live close."""
    h = harness(tmp_path)
    opened(h, "1")
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    step(h)
    h.clock.advance(1)
    syncs = {"n": 0}
    real_sync = h.coord.sync

    def counted(*a, **k):
        syncs["n"] += 1
        return real_sync(*a, **k)
    h.coord.sync = counted
    h.execute("p2", open_action("open2", entry="50.02", stop=STOP, target=TARGET))
    h.coord.sync = real_sync
    assert syncs["n"] >= 1
    h.coord.sync()  # and one more at the same moment
    assert len(h.coord._ended_reads[out.order_ref]) == 1  # one read, 1 s after the first
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    assert not stops(h, "p1:open1") and beyond_position(h) <= 0
    v.persist = None
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    step(h)
    assert held(h) >= 0 and h.coord.ledger()[0].quantity == 0
    h.coord.close()


@pytest.mark.parametrize("hidden", [3, 5, 20])
def test_a_live_revived_exit_hidden_long_enough_is_cancelled_before_any_stop(tmp_path, hidden):
    """The close is live but hidden for 3, 5 or 20 spread reads: the cancel really ends it at the
    broker, then (and only then) the stop comes back for what is held. Stop and exit never
    exceed what is held at any read."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for k in range(hidden):
        step(h)
        assert beyond_position(h) <= 0
        live = any(o.order_ref == out.order_ref
                   for o in h.broker.__class__.open_orders(h.broker))
        assert live == (k < READS - 1)  # cancelled at the broker at the READS-th read
        marks_equal_journal(h)
    v.persist = None
    step(h)
    assert held(h) == 2 and [s.remaining for s in stops(h)] == [2]
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1 and count(h, EXIT_ENDED_AGAIN) == 1
    note = record(h, EXIT_CANCELLED_TO_CONFIRM_END)
    assert "it did not execute" in note.detail and "Cancelled" in note.detail
    assert h.coord.intent(out.order_ref).state == IntentState.CANCELLED
    h.broker.set_quote(SYMBOL, *FALLEN)
    step(h)
    assert held(h) == 0  # the stop alone sold what was held
    h.coord.close()


def test_a_live_hidden_exit_restart_after_every_read_is_never_cancelled_nor_stopped(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for _ in range(6):
        v.restart()  # each new process counts its own reads from 1
        assert not stops(h) and beyond_position(h) <= 0
        marks_equal_journal(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    v.persist = None
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    v.restart()
    assert held(h) == 0
    h.coord.close()


# ---------------------------------------------------------------- P4: a fill beats the cancel


def test_a_fill_that_beats_the_cancel_is_applied_and_no_stop_follows(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    h.broker.script_next_cancel("FILL_FIRST")
    for _ in range(READS):
        step(h)
        assert beyond_position(h) <= 0
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert h.coord.intent(out.order_ref).state == IntentState.FILLED
    assert not stops(h) and count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    note = record(h, EXIT_CANCELLED_TO_CONFIRM_END) if EXIT_CANCELLED_TO_CONFIRM_END in kinds(h) \
        else None
    assert note is None  # resolved: the idea is flat
    [ended] = [e for e in h.coord.store.journal(out.order_ref) if e.event == EXIT_ENDED_AGAIN]
    assert ended.detail["state"] == "FILLED"
    h.coord.close()


def test_a_part_fill_before_the_cancel_gets_a_stop_for_what_is_still_held(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    step(h)
    h.broker.fill(out.order_ref, quantity=1)  # the hidden live close fills 1 of 2
    for _ in range(READS - 1):
        step(h)
        assert beyond_position(h) <= 0
    v.persist = None
    step(h)
    assert held(h) == 1 and h.coord.ledger()[0].quantity == 1
    assert [s.remaining for s in stops(h)] == [1]
    assert h.coord.intent(out.order_ref).state == IntentState.CANCELLED
    assert "executed 1 of 2" in record(h, EXIT_CANCELLED_TO_CONFIRM_END).detail
    h.broker.set_quote(SYMBOL, *FALLEN)  # the stop sells the last share: the idea is flat
    step(h)
    assert held(h) == 0 and EXIT_CANCELLED_TO_CONFIRM_END not in kinds(h)
    h.coord.close()


# ---------------------------------------------------------------- P3: an unconfirmed cancel


@pytest.mark.parametrize("failure", ["refused", "ack_lost", "still_listed", "unreadable"])
def test_an_unconfirmed_cancel_places_nothing_and_is_asked_again_later(tmp_path, failure):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    b = h.broker
    real_cancel, real_open = b.cancel, b.open_orders
    if failure == "refused":
        b.script_next_cancel("REJECT")
    elif failure == "ack_lost":
        def cancel(ref):
            b.cancel = real_cancel
            raise AckLost("invented: the cancel acknowledgement was lost")
        b.cancel = cancel
    elif failure == "still_listed":  # accepted, not applied, and the order shows up again
        def cancel(ref):
            b.cancel = real_cancel
            v.persist = None
        b.cancel = cancel
    else:
        def cancel(ref):
            b.cancel = real_cancel
            real_cancel(ref)

            left = {"n": h.coord.config.confirm_attempts}  # every confirming read fails

            def unreadable():
                left["n"] -= 1
                if left["n"] <= 0:
                    b.open_orders = real_open
                raise BrokerError("invented: the broker could not be read")
            b.open_orders = unreadable
        b.cancel = cancel
    for _ in range(READS):
        step(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
    assert count(h, EXIT_ENDED_AGAIN) == 0
    rec = record(h, EXIT_CANCEL_UNCONFIRMED)
    assert "not confirmed" in rec.detail and f"at most {REVIVED_EXIT_CANCEL_ATTEMPTS}" in rec.detail
    assert not stops(h) and beyond_position(h) <= 0
    rows = count(h, EXIT_CANCEL_UNCONFIRMED)
    assert rows == 1
    if failure == "still_listed":  # shown working: no run, no further cancel
        confirm_reads(h)
        assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
        assert h.coord.intent(out.order_ref).state == IntentState.WORKING
        assert EXIT_CANCEL_UNCONFIRMED in kinds(h)
        h.broker.fill(out.order_ref)
        h.broker.set_quote(SYMBOL, *FALLEN)
        step(h)
        assert held(h) == 0
        assert EXIT_CANCEL_UNCONFIRMED not in kinds(h)  # resolved by the order's own fill
        h.coord.close()
        return
    h.restart()  # the attempt count and the record survive a restart
    v.install()
    h.clock.advance(5)
    h.coord.recover()
    for _ in range(READS - 1):
        step(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 2
    assert count(h, EXIT_CANCEL_UNCONFIRMED) == rows  # not repeated
    assert EXIT_CANCEL_UNCONFIRMED not in kinds(h) and count(h, "EXIT_CANCEL_SETTLED") == 1
    v.persist = None
    step(h)
    assert [s.remaining for s in stops(h)] == [2] and beyond_position(h) <= 0
    marks_equal_journal(h)
    h.coord.close()


def test_the_cancel_is_asked_at_most_the_bound_then_left_to_a_human(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for _ in range(REVIVED_EXIT_CANCEL_ATTEMPTS + 2):
        h.broker.script_next_cancel("REJECT")
        for _ in range(READS):
            step(h)
            assert not stops(h)
    h.broker._cancel_script.clear()
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == REVIVED_EXIT_CANCEL_ATTEMPTS
    assert count(h, EXIT_CANCEL_UNCONFIRMED) == 1
    rec = record(h, EXIT_CANCEL_UNCONFIRMED)
    assert f"at most {REVIVED_EXIT_CANCEL_ATTEMPTS} times in all" in rec.detail
    assert UNPROTECTED_POSITION in kinds(h)
    h.restart()
    v.install()
    for _ in range(2 * READS):
        step(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == REVIVED_EXIT_CANCEL_ATTEMPTS
    assert not stops(h)
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- P5: the bound


def _flips(h: Harness, ref: str, n: int) -> None:
    for _ in range(n):
        flip(h, ref, "Submitted")
        step(h)
        assert not stops(h) and beyond_position(h) <= 0
        flip(h, ref, "Rejected")
        confirm_reads(h)


@pytest.mark.parametrize("n", [1, 2, 3, 4, 6])
def test_repeated_flips_are_followed_up_to_the_bound_then_left_to_a_human(tmp_path, n):
    assert STOP_RESTORES_AFTER_REVIVAL == 2
    h = harness(tmp_path)
    idea = opened(h)
    out = close(h, "REJECT")
    _flips(h, out.order_ref, n)
    followed = min(n, STOP_RESTORES_AFTER_REVIVAL + 1)
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == followed
    assert count(h, EXIT_ENDED_AGAIN) == followed
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == followed
    placed = count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT")
    assert placed == 1 + min(n, STOP_RESTORES_AFTER_REVIVAL)
    if n <= STOP_RESTORES_AFTER_REVIVAL:
        assert [s.remaining for s in stops(h)] == [2]
        assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    else:
        assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
        rec = record(h, EXIT_SEEN_AFTER_ITS_END)
        assert rec.idea_id == idea and rec.order_ref == out.order_ref
        assert "is not placed again any more" in rec.detail
        assert f"ended again, {STOP_RESTORES_AFTER_REVIVAL + 1} times" in rec.detail
        skips = [e.detail["reason"] for e in h.coord.store.journal(out.order_ref)
                 if e.event == "PROTECTIVE_STOP_NOT_REPLACED"]
        assert len(skips) == 1 and "not placed again beyond 2 times" in skips[0]
        # Beyond the bound: a further flip sends, cancels and raises nothing, and journals only
        # the intent's own state change (as before this change).
        calls, rows = h.broker.submit_calls, len(h.coord.store.journal())
        records = len(h.coord.store.exceptions())
        _flips(h, out.order_ref, 2)
        assert h.broker.submit_calls == calls and len(h.coord.store.exceptions()) == records
        new = [e.event for e in h.coord.store.journal()[rows:]]
        assert set(new) <= {"INTENT_REJECTED"} and len(new) == 2
        assert h.coord.intent(out.order_ref).reasons.count(EXIT_SEEN_AFTER_ITS_END) == 1
        h.restart()
        h.coord.recover()
        assert not stops(h) and EXIT_SEEN_AFTER_ITS_END in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


def test_a_broker_flipping_on_every_read_never_gets_a_stop_nor_a_cancel(tmp_path):
    """Never READS ended reads in a row: nothing is cancelled, nothing placed, no end recorded;
    the revival record (worded for every state) and UNPROTECTED_POSITION stay open."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    for k in range(16):
        flip(h, out.order_ref, "Submitted" if k % 2 == 0 else "Rejected")
        step(h)
        assert beyond_position(h) <= 0
        marks_equal_journal(h)
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0 and count(h, EXIT_ENDED_AGAIN) == 0
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1  # journaled once, not per flip
    assert EXIT_SEEN_AFTER_ITS_END in kinds(h) and UNPROTECTED_POSITION in kinds(h)
    h.coord.close()


def test_after_the_bound_a_genuinely_live_exit_that_fills_ends_flat(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    _flips(h, out.order_ref, STOP_RESTORES_AFTER_REVIVAL + 2)
    flip(h, out.order_ref, "Submitted")
    step(h)
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    step(h)
    assert held(h) == 0 and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert UNPROTECTED_POSITION not in kinds(h)
    # The broker keeps flipping the filled close: nothing is journaled or raised for it any more.
    rows, records = len(h.coord.store.journal()), len(h.coord.store.exceptions())
    for status in ("Submitted", "Rejected", "Submitted", "Rejected"):
        with h.broker._tx() as c:
            c.execute("UPDATE sim_orders SET status=?, updated_at=? WHERE order_ref=?",
                      (status, h.clock.now().isoformat(), out.order_ref))
        step(h)
    assert held(h) == 0 and not stops(h)
    assert len(h.coord.store.exceptions()) == records
    assert not {e.event for e in h.coord.store.journal()[rows:]} & {
        EXIT_SEEN_AFTER_ITS_END, EXIT_ENDED_AGAIN, "PROTECTIVE_STOP_REPLACE_SUBMIT",
        EXIT_REVIVED_CANCEL_REQUESTED}
    h.coord.close()


def test_a_restored_stop_the_broker_rejected_is_not_sent_again_after_a_flip(tmp_path):
    """Only a stop the revival itself cancelled is owed back: a restored stop that never worked
    (rejected) is not retried after the exit flips (never resent, as before)."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.broker.script_next_submit("REJECT")  # the close, then the stop placed again
    out = h.execute("c1", action("close1", Action.CLOSE, idea="p1:open1"))
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    calls = h.broker.submit_calls
    flip(h, out.order_ref, "Submitted")
    step(h)
    flip(h, out.order_ref, "Rejected")
    confirm_reads(h)
    assert count(h, EXIT_ENDED_AGAIN) == 1 and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    tried = []
    real_restore = h.coord._restore_stop
    h.coord._restore_stop = lambda intent: (tried.append(intent.order_ref), real_restore(intent))
    for _ in range(3):
        step(h)
    assert tried == []  # nothing owed: the exit is not even looked at again (no broker reads)
    assert h.broker.submit_calls == calls and not stops(h)
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1 and UNPROTECTED_POSITION in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- R2-4, evidence, mode, cost


def test_the_revived_record_is_resolved_when_the_end_is_confirmed(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    rec = record(h, EXIT_SEEN_AFTER_ITS_END)
    assert "then the broker showed it working" in rec.detail
    assert "until its end is confirmed" in rec.detail
    flip(h, out.order_ref, "Rejected")
    step(h)
    assert EXIT_SEEN_AFTER_ITS_END in kinds(h)  # not confirmed yet; its text is still true
    confirm_reads(h, READS - 1)
    assert EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert h.coord.ledger()[0].quantity == 2  # resolved although the idea is not flat
    h.coord.close()


def test_a_revived_exit_of_unknown_outcome_records_no_end_and_places_nothing(tmp_path):
    """The evidence rule stays: a revived close that leaves the open orders with no
    completed-orders row is of unknown outcome (UNRESOLVED): no run, no cancel, no stop."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    b = h.broker
    real_open, real_done = b.open_orders, b.completed_orders
    b.open_orders = lambda: [o for o in real_open() if o.order_ref != out.order_ref]
    b.completed_orders = lambda since=None: [o for o in real_done(since)
                                             if o.order_ref != out.order_ref]
    for _ in range(3):
        step(h)
        assert h.coord.intent(out.order_ref).state in (IntentState.UNRESOLVED,
                                                       IntentState.WORKING)
        assert count(h, EXIT_ENDED_AGAIN) == 0 and not stops(h)
        assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
        marks_equal_journal(h)
    h.coord.close()


def test_an_exit_still_listed_among_the_open_orders_is_not_shown_ended(tmp_path):
    """A broker that keeps the revived close in its open orders with a terminal status: the
    intent reads REJECTED, but the order has not left the working set, so no read is counted and
    nothing is cancelled or placed (the record stays open, no churn)."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    b = h.broker
    real_open = b.open_orders
    b.open_orders = lambda: [o.model_copy(update={"status": OrderStatus.REJECTED})
                             if o.order_ref == out.order_ref else o for o in real_open()]
    for _ in range(READS + 1):
        step(h)
        assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
        assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1
        assert not stops(h) and EXIT_SEEN_AFTER_ITS_END in kinds(h)
        marks_equal_journal(h)
    h.coord.close()


def test_a_revived_exit_that_vanishes_is_never_resent_and_gets_no_stop(tmp_path):
    """The evidence rule after a revival, and review N1, changed on purpose by the resend fix
    (review S2): the revived close leaves the open orders with no completed-orders row. Before
    the fix no-trace lookups concluded it absent and it was resent (here halted). Now it is never
    sent again: the bot asks the broker to cancel it (the cancel reaches it, but the broker still
    shows nothing), then the broker answers not found, and it is held back for good
    (EXIT_NOT_RESENT, UNKNOWN_OUTCOME_EXIT_NOT_RESENT for the operator to settle). No
    EXIT_ENDED_AGAIN, no stop; EXIT_SEEN_AFTER_ITS_END stays open (its text holds)."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    b = h.broker
    real_open, real_done = b.open_orders, b.completed_orders
    b.open_orders = lambda: [o for o in real_open() if o.order_ref != out.order_ref]
    b.completed_orders = lambda since=None: [o for o in real_done(since)
                                             if o.order_ref != out.order_ref]
    h.halt()
    for _ in range(8):
        h.clock.advance(5)
        h.coord.recover()
        assert not stops(h)
        marks_equal_journal(h)
    assert h.coord.intent(out.order_ref).state == IntentState.UNRESOLVED
    assert "NO_TRACE_AT_BROKER" not in h.events(out.order_ref)
    assert h.events(out.order_ref).count("EXIT_NOT_RESENT") == 1 and h.broker.submit_calls == 3
    assert count(h, EXIT_ENDED_AGAIN) == 0 and count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    assert EXIT_SEEN_AFTER_ITS_END in kinds(h) and "UNKNOWN_OUTCOME_EXIT_NOT_RESENT" in kinds(h)
    assert [o.status.value for o in h.broker.orders_with_ref(out.order_ref)] == ["Cancelled"]
    h.coord.close()


def test_a_revived_exit_held_back_then_settled_gets_its_stop_only_on_broker_evidence(tmp_path):
    """The owner's settlement rule (resend fix, round 2) for a revived exit: held back for good as
    above, then settled CANCELLED by the operator while the broker still hides it. No stop:
    STOP_WITHHELD_AFTER_SETTLEMENT leaves protection to the operator and says why (the order
    was seen working after its end; no cancel the bot confirmed has ended it). Once the broker
    shows the order's terminal row, the bot's own cancel is confirmed, the end is recorded, and
    only then does the stop come back; the record resolves."""
    from tradingbot.execution import operator_catalog as cat
    from tradingbot.execution import settlement
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    b = h.broker
    real_open, real_done = b.open_orders, b.completed_orders
    hide = {"on": True}
    b.open_orders = lambda: [o for o in real_open()
                             if not hide["on"] or o.order_ref != out.order_ref]
    b.completed_orders = lambda since=None: [o for o in real_done(since)
                                             if not hide["on"] or o.order_ref != out.order_ref]
    for _ in range(8):
        h.clock.advance(5)
        h.coord.recover()
    assert h.events(out.order_ref).count("EXIT_NOT_RESENT") == 1 and not stops(h)
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-quince", order_ref=out.order_ref, outcome="CANCELLED",
        confirmation=cat.settle_phrase(out.order_ref, "CANCELLED"),
        note="invented: cancelled, says the hazel desk", operator="inv-op-larch")
    assert res.status == "APPLIED", res.reasons
    for _ in range(3):
        h.clock.advance(5)
        h.coord.recover()
        assert not stops(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "seen working after its end" in rec.detail and "left to you" in rec.detail
    hide["on"] = False
    for _ in range(3):
        h.clock.advance(5)
        h.coord.recover()
    assert count(h, EXIT_CANCELLED_TO_CONFIRM_END) == 1 and len(stops(h)) == 1
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
    ev = h.events(out.order_ref)  # the last stop placed comes after the confirmed cancel
    assert max(i for i, e in enumerate(ev) if e == "PROTECTIVE_STOP_REPLACED") \
        > ev.index("CANCEL_CONFIRMED")
    h.coord.close()


def test_the_bounded_mode_never_revives_an_exit_nor_records_an_end_again(tmp_path):
    h = harness(tmp_path, **BOUNDED)
    h.execute("p1", open_action("open1", entry="50.02", stop=STOP, target=None))
    out = close(h, "REJECT")
    assert len(stops(h)) == 1
    flip(h, out.order_ref, "Submitted")
    step(h)
    flip(h, out.order_ref, "Rejected")
    for _ in range(READS + 1):
        step(h)
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 0 and count(h, EXIT_ENDED_AGAIN) == 0
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    h.coord.close()


def _cost_history(tmp_path) -> tuple[Harness, list[str]]:
    h = Harness(tmp_path, policy=MockPolicy(quantity=1, quantity_per_add=1,
                                            max_notional_usd=Decimal(1000)))
    refs = []
    for i in range(6):
        h.execute(f"p{i}", open_action(f"open{i}", entry="50.02", stop=STOP, target=TARGET))
        refs.append(close(h, "REJECT", idea=f"p{i}:open{i}", n=str(i)).order_ref)
    for ref in refs[:3]:
        flip(h, ref, "Submitted")
    step(h)
    return h, refs


def test_a_sync_with_revived_exits_in_the_history_reads_no_whole_journal(tmp_path):
    """Per-sync cost: a revived exit adds no journal read and no scan of all intents."""
    h, refs = _cost_history(tmp_path)
    for ref in refs[:3]:
        flip(h, ref, "Rejected")
    store = h.coord.store
    calls = {"journal": 0, "inside": 0}
    real_journal, real_intents = store.journal, store.intents
    real_watch = h.coord._revived_exits_ended
    inside = {"on": False}

    def journal(order_ref=None):
        calls["journal"] += 1
        return real_journal(order_ref)

    def intents(states=None):
        calls["inside"] += inside["on"]
        return real_intents(states) if states is not None else real_intents()

    def watch(open_orders, now):
        inside["on"] = True
        try:
            return real_watch(open_orders, now)
        finally:
            inside["on"] = False

    store.journal, store.intents, h.coord._revived_exits_ended = journal, intents, watch
    for _ in range(READS):
        step(h)  # the three are shown ended, cancelled, confirmed; their stops come back
    assert sum(1 for e in real_journal() if e.event == EXIT_ENDED_AGAIN) == 3
    assert sum(1 for e in real_journal() if e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT") == 6 + 3
    assert calls["journal"] == 0  # never the whole journal, never one per exit
    assert calls["inside"] == 0  # the watch reads only the revived exits' intents
    h.coord.close()


def test_a_sync_whose_revived_exits_are_shown_working_adds_no_read(tmp_path):
    """P7: when every revived exit is shown working, the watch reads no intent and calls nothing
    at the broker, and no cancel is considered."""
    h, _ = _cost_history(tmp_path)
    store, b = h.coord.store, h.broker
    seen = {"intents_for": 0, "broker": 0}
    real_for = store.intents_for
    real_watch, real_cancels = h.coord._revived_exits_ended, h.coord._cancel_revived_exits
    names = ("open_orders", "completed_orders", "executions", "positions", "cancel", "submit")
    real_broker = {n: getattr(b, n) for n in names}
    inside = {"on": False}

    def wrap(fn, key):
        def call(*a, **k):
            seen[key] += inside["on"]
            return fn(*a, **k)
        return call

    store.intents_for = wrap(real_for, "intents_for")
    for n in names:
        setattr(b, n, wrap(real_broker[n], "broker"))

    def watched(fn):
        def call(*a, **k):
            inside["on"] = True
            try:
                return fn(*a, **k)
            finally:
                inside["on"] = False
        return call
    h.coord._revived_exits_ended = watched(real_watch)
    h.coord._cancel_revived_exits = watched(real_cancels)
    for _ in range(READS + 1):
        step(h)
    assert seen == {"intents_for": 0, "broker": 0}
    assert len(h.coord._revived_refs) == 3 and not h.coord._ended_reads
    h.coord.close()


def test_a_skip_reason_is_marked_in_memory_only_once_its_row_is_written(tmp_path):
    """Review R2-6: the journal write of PROTECTIVE_STOP_NOT_REPLACED fails once; the reason is
    not marked as journaled, so the next sync writes it."""
    h = harness(tmp_path, **BOUNDED)  # bounded mode: an idea with a target is skipped
    h.execute("p1", open_action("open1", entry="50.02", stop=STOP, target=TARGET))
    store = h.coord.store
    real_log = store.log
    state = {"fail": True}

    def log(at, event, **kw):
        if event == "PROTECTIVE_STOP_NOT_REPLACED" and state["fail"]:
            state["fail"] = False
            raise OSError("invented: the journal write failed once")
        return real_log(at, event, **kw)

    store.log = log
    with pytest.raises(OSError):
        close(h, "REJECT")
    assert count(h, "PROTECTIVE_STOP_NOT_REPLACED") == 0
    step(h)
    assert count(h, "PROTECTIVE_STOP_NOT_REPLACED") == 1
    step(h)
    assert count(h, "PROTECTIVE_STOP_NOT_REPLACED") == 1
    marks_equal_journal(h)
    h.coord.close()


def _fail_next_sync(h: Harness) -> None:
    b = h.broker
    real = b.executions

    def broken():
        b.executions = real
        raise BrokerError("invented: one read failed")
    b.executions = broken
    h.clock.advance(5)
    assert h.coord.sync() is False


def test_c3_a_failed_sync_neither_counts_nor_restarts_the_reads(tmp_path):
    """Review C3: a failed sync is evidence of neither; the count goes on after it. Before, one
    failed sync in every three cycles kept the stop away for good."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    flip(h, out.order_ref, "Rejected")
    for _ in range(4):  # read, failed, read, failed, ...: the failed ones are skipped
        step(h)
        if len(h.coord._ended_reads.get(out.order_ref, [])) < READS:
            _fail_next_sync(h)
        assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) <= 1
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 1
    assert [s.remaining for s in stops(h)] == [2] and UNPROTECTED_POSITION not in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


def test_c3_failed_syncs_interleaved_with_hidden_reads_never_put_a_stop_beside_a_live_exit(
        tmp_path):
    """The live case with failed syncs between the hidden reads: the cancel really ends the
    hidden close before any stop comes back; stop and exit never exceed what is held."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for k in range(6):
        step(h)
        assert beyond_position(h) <= 0
        _fail_next_sync(h)
        assert beyond_position(h) <= 0
        live = any(o.order_ref == out.order_ref
                   for o in h.broker.__class__.open_orders(h.broker))
        assert live == (k < READS - 1)
    assert [s.remaining for s in stops(h)] == [2] and held(h) == 2
    h.coord.close()


def test_c1_an_unconfirmed_cancel_clears_when_the_close_fills_and_the_idea_is_flat(tmp_path):
    """Review C1 (c07): the cancel requests fail up to the bound, then the hidden close fills: the
    fill ends the exit, EXIT_CANCEL_UNCONFIRMED resolves, nothing stays open for a flat idea."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for _ in range(REVIVED_EXIT_CANCEL_ATTEMPTS):
        h.broker.script_next_cancel("REJECT")
        for _ in range(READS):
            step(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == REVIVED_EXIT_CANCEL_ATTEMPTS
    assert EXIT_CANCEL_UNCONFIRMED in kinds(h)
    assert cat.action_for(EXIT_CANCEL_UNCONFIRMED)[1].startswith(
        "check the exit order at the broker")
    h.broker.fill(out.order_ref)
    step(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert h.coord.intent(out.order_ref).state == IntentState.FILLED
    assert set(kinds(h)) <= {"PROTECTIVE_TARGET_NOT_REPLACED"}
    step(h)
    assert EXIT_CANCEL_UNCONFIRMED not in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


def test_c1_a_publisher_close_beside_an_unconfirmed_cancel_is_refused_and_alerted(tmp_path):
    """Changed on purpose by the owner's decision on review c20a (resend fix, round 2). Before, the
    publisher's new close was sent while the revived close's cancel was unconfirmed and the old
    order was not listed; it flattened the idea and the record resolved (review C1). If the hidden
    order was in fact alive, the two together could reverse the account. Now the earlier exit's
    last known unfilled quantity counts as committed: the new close is refused (nothing sent,
    EXIT_NOT_NETTED with UNCONFIRMED_EXIT_WOULD_OVERCOMMIT), and since no stop works for the 2
    held, EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT opens at once with the held quantity, the
    unresolved order and the action. When the next cancel is confirmed (it ends the hidden order),
    the stop comes back and that record resolves; the account never reverses."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    h.broker.script_next_cancel("REJECT")
    confirm_reads(h)
    assert EXIT_CANCEL_UNCONFIRMED in kinds(h)
    late = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open1"))
    assert late.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in late.reasons)
    assert held(h) == 2 and beyond_position(h) <= 0
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    assert alert.detail.startswith("2 of 2 ") and out.order_ref in alert.detail[:300]
    assert "Action:" in alert.detail[:300]
    assert h.events().count("EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT") == 1
    # The count goes on; the next cancel is confirmed (it ends the hidden order at the broker):
    # the revived exit's end is confirmed, its stop comes back, and the alert resolves.
    confirm_reads(h)
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 2
    assert count(h, EXIT_CANCELLED_TO_CONFIRM_END) == 1
    step(h)
    assert [o.remaining for o in stops(h)] == [2] and held(h) == 2
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in kinds(h)
    h.coord.close()


def test_c2_a_fill_after_the_old_row_ends_the_revived_exit_without_a_cancel(tmp_path):
    """Review C2 (a12, c01, c04): two hidden reads move the intent to REJECTED on the old row;
    then the live close fills. Its executions end it at once (FILLED); no cancel is sent for an
    order the bot can see filled, and no record opens or stays open for the flat idea."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    step(h)
    step(h)
    assert h.coord.intent(out.order_ref).state == IntentState.REJECTED
    v.persist = None
    h.broker.fill(out.order_ref)
    sent = []
    real_cancel = h.broker.cancel
    h.broker.cancel = lambda ref: (sent.append(ref), real_cancel(ref))[1]
    for _ in range(READS + 1):
        step(h)
    assert held(h) == 0 and h.coord.intent(out.order_ref).state == IntentState.FILLED
    assert out.order_ref not in sent and count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0
    [ended] = [e for e in h.coord.store.journal(out.order_ref) if e.event == EXIT_ENDED_AGAIN]
    assert ended.detail["evidence"] == "filled"
    assert set(kinds(h)) <= {"PROTECTIVE_TARGET_NOT_REPLACED"}
    assert not stops(h)
    marks_equal_journal(h)
    h.coord.close()


def test_c2_no_operator_record_after_a_cancel_that_found_the_exit_filled(tmp_path):
    """The cancel lost the race to a fill (FILL_FIRST): it is journaled, but no record is raised
    for the flat idea."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    h.broker.script_next_cancel("FILL_FIRST")
    confirm_reads(h)
    assert held(h) == 0 and count(h, EXIT_CANCELLED_TO_CONFIRM_END) == 1
    assert not any(e.kind == EXIT_CANCELLED_TO_CONFIRM_END for e in h.coord.store.exceptions())
    h.coord.close()

def test_with_settle_seconds_zero_reads_still_count_at_most_one_per_second(tmp_path):
    """settle_seconds = 0 must not turn syncs into reads: a counted read is at least 1 s after
    the previous one."""
    h = harness(tmp_path, settle_seconds=0.0)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.persist = "ended"
    for _ in range(4):
        v.sync(None, seconds=0.2)  # 0.8 s in all
    assert len(h.coord._ended_reads[out.order_ref]) == 1
    assert count(h, EXIT_REVIVED_CANCEL_REQUESTED) == 0 and not stops(h)
    h.coord.close()

