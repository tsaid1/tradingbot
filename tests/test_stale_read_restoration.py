"""Default exit mode, review R2-1 / R2-4 / R2-6: one inconsistent broker read must not remove the
stop that came back after an exit ended unfilled.

Before: an exit that had ended (its stop placed again) and was then shown working at the broker
(a stale open-orders read, or a broker that flips) was revived and its restored stop cancelled;
when the broker showed it ended again, the once-per-exit gate never placed the stop again, and
EXIT_SEEN_AFTER_ITS_END stayed open saying the broker "now shows it working".

The rule (``_revived_exits_ended``, ``_ExitMarks.may_restore``): a revived exit is shown ended
again when a successful sync read no longer lists it among the open orders and its intent has
left WORKING on the broker's own record of it (completed-orders row, or its own executions);
EXIT_ENDED_AGAIN is journaled and its EXIT_SEEN_AFTER_ITS_END record resolved. The stop the idea
is owed is placed again no earlier than the next successful read, and only if that read still
shows it ended, under the unchanged evidence rule, at most STOP_RESTORES_AFTER_REVIVAL times per
exit. Beyond that the bot no longer follows the exit's flips: EXIT_SEEN_AFTER_ITS_END opens once
more with a text true in every later state, and UNPROTECTED_POSITION stays open.

SimBroker (strict), invented data only: the invented ticker of execution_harness and invented,
deliberately odd levels.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import SYMBOL, Harness, action, open_action

from tradingbot.execution import coordinator as C
from tradingbot.execution.broker import OrderSide, OrderStatus, OrderType
from tradingbot.execution.coordinator import (
    EXIT_ENDED_AGAIN,
    EXIT_SEEN_AFTER_ITS_END,
    STOP_RESTORES_AFTER_REVIVAL,
    UNPROTECTED_POSITION,
)
from tradingbot.execution.store import IntentState
from tradingbot.models import Action, MockPolicy

STOP, TARGET = "47.63", "56.29"
FALLEN = ("46.91", "46.95")
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}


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


def held(h: Harness) -> int:
    return sum(p.quantity for p in h.broker.positions() if p.contract.symbol == SYMBOL)


def beyond_position(h: Harness) -> int:
    """Exit-side working quantity (one-cancels-other siblings once) less what the broker holds."""
    have = held(h)
    groups: dict[tuple, int] = {}
    for o in h.broker.open_orders():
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
    """Stale broker views for one sync at a time, installed again after every restart.
    'working': the ref is also listed working (Submitted) and not among the completed orders.
    'ended': the ref is left out of the open orders and listed Rejected among the completed."""

    def __init__(self, h: Harness, ref: str):
        self.h, self.ref, self.mode = h, ref, None
        self.install()

    def install(self) -> None:
        b = self.h.broker
        real_open, real_done = b.open_orders, b.completed_orders

        def open_orders():
            got = real_open()
            if self.mode == "working" and self.ref not in {o.order_ref for o in got}:
                got = got + [o.model_copy(update={"status": OrderStatus.SUBMITTED})
                             for o in real_done() if o.order_ref == self.ref]
            elif self.mode == "ended":
                got = [o for o in got if o.order_ref != self.ref]
            return got

        def completed_orders(since=None):
            got = real_done(since)
            if self.mode == "working":
                got = [o for o in got if o.order_ref != self.ref]
            elif self.mode == "ended":
                got = [o for o in got if o.order_ref != self.ref] + [
                    o.model_copy(update={"status": OrderStatus.REJECTED})
                    for o in real_open() if o.order_ref == self.ref]
            return got
        b.open_orders, b.completed_orders = open_orders, completed_orders

    def sync(self, mode: str | None) -> None:
        self.mode = mode
        try:
            self.h.clock.advance(5)
            assert self.h.coord.sync() is True
        finally:
            self.mode = None

    def restart(self) -> None:
        self.h.restart()
        self.install()
        self.h.clock.advance(5)
        self.h.coord.recover()


def step(h: Harness) -> None:
    h.clock.advance(5)
    assert h.coord.sync() is True


# ---------------------------------------------------------------- g01: one stale read


def test_one_stale_read_then_the_stop_comes_back_after_a_further_read(tmp_path):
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

    v.sync(None)  # true read: Rejected again; journaled, the record resolved, nothing placed yet
    assert h.coord.intent(out.order_ref).state == IntentState.REJECTED
    assert count(h, EXIT_ENDED_AGAIN, out.order_ref) == 1
    [ended] = [e for e in h.coord.store.journal(out.order_ref) if e.event == EXIT_ENDED_AGAIN]
    assert ended.detail["state"] == "REJECTED" and ended.detail["broker_status"] == "Rejected"
    assert EXIT_SEEN_AFTER_ITS_END not in kinds(h)  # review R2-4: its text is no longer true
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    marks_equal_journal(h)

    v.sync(None)  # a further read still shows it ended: the stop for 2 comes back
    [again] = stops(h)
    assert again.remaining == 2 and again.stop_price == Decimal(STOP)
    assert again.order_ref != first.order_ref and again.side == OrderSide.SELL
    assert h.coord.ledger()[0].stop_ref == again.order_ref
    assert UNPROTECTED_POSITION not in kinds(h)
    assert h.coord._protection(idea) == "CONFIRMED"
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT", out.order_ref) == 2
    assert beyond_position(h) <= 0
    calls = h.broker.submit_calls
    for _ in range(4):
        step(h)
    assert h.broker.submit_calls == calls  # placed once for this end
    v.restart()  # a new process (and a new SimBroker object: its call count starts at 0)
    step(h)
    assert h.broker.submit_calls == 0 and len(stops(h)) == 1
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


@pytest.mark.parametrize("at", ["before", "between", "after_end", "after_stop", "each"])
def test_a_restart_at_any_step_reaches_the_same_end_state(tmp_path, at):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    v = Views(h, out.order_ref)

    def maybe(here: str) -> None:
        if at in (here, "each"):
            v.restart()
        marks_equal_journal(h)

    maybe("before")
    v.sync("working")
    assert not stops(h)
    maybe("between")
    if at in ("between", "each"):  # the first sync of the new process recorded the end
        assert count(h, EXIT_ENDED_AGAIN) == 1 and not stops(h)
    v.sync(None)
    maybe("after_end")
    v.sync(None)
    maybe("after_stop")
    v.sync(None)
    assert [s.remaining for s in stops(h)] == [2]
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert count(h, EXIT_ENDED_AGAIN) == 1
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 2
    v.restart()
    assert [s.remaining for s in stops(h)] == [2]
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- a02b: a broker that flips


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
    again()
    assert [s.remaining for s in stops(h)] == [2]
    assert h.coord.ledger()[0].quantity == 2 and held(h) == 2
    assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    h.broker.set_quote(SYMBOL, *FALLEN)
    step(h)
    assert held(h) == 0  # the stop protected the remaining two; never beyond flat
    h.coord.close()


def test_two_ideas_one_contract_the_other_idea_is_untouched(tmp_path):
    h = harness(tmp_path)
    p1 = opened(h, "1")
    p2 = opened(h, "2")
    other = sorted((o.order_ref, o.remaining, o.order_type.value) for o in h.broker.open_orders()
                   if o.order_ref in {r.order_ref for r in h.coord.store.orders()
                                      if r.idea_id == p2})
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
    step(h)
    step(h)
    assert [s.remaining for s in stops(h, p1)] == [1]
    h.restart()
    h.coord.recover()
    assert [s.remaining for s in stops(h, p1)] == [1]
    now = sorted((o.order_ref, o.remaining, o.order_type.value) for o in h.broker.open_orders()
                 if o.order_ref in {r.order_ref for r in h.coord.store.orders()
                                    if r.idea_id == p2})
    assert now == other and h.coord._protection(p2) == "CONFIRMED"
    assert beyond_position(h) <= 0 and held(h) == 3
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- a02: the live case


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
    assert not kinds(h) or set(kinds(h)) <= {"PROTECTIVE_TARGET_NOT_REPLACED"}
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
def test_one_stale_ended_read_of_a_live_revived_exit_places_no_stop_beside_it(tmp_path, restart):
    """The further read: a revived close is genuinely working; one read shows it ended. Nothing
    is placed in that sync; the next read shows it working again, so nothing is placed at all."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    v = Views(h, out.order_ref)
    v.sync("ended")
    assert count(h, EXIT_ENDED_AGAIN) == 1
    assert not stops(h) and beyond_position(h) <= 0
    if restart:
        v.restart()
    else:
        v.sync(None)
    assert h.coord.intent(out.order_ref).state == IntentState.WORKING
    assert not stops(h) and beyond_position(h) <= 0
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1  # only the first restoration
    h.broker.fill(out.order_ref)
    h.broker.set_quote(SYMBOL, *FALLEN)
    v.sync(None)
    assert held(h) == 0
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- the bound


def _flips(h: Harness, ref: str, n: int) -> None:
    for _ in range(n):
        flip(h, ref, "Submitted")
        step(h)
        assert not stops(h) and beyond_position(h) <= 0
        flip(h, ref, "Rejected")
        step(h)
        step(h)
        marks_equal_journal(h)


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
    placed = count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT")
    assert placed == 1 + min(n, STOP_RESTORES_AFTER_REVIVAL)
    if n <= STOP_RESTORES_AFTER_REVIVAL:
        assert [s.remaining for s in stops(h)] == [2]
        assert UNPROTECTED_POSITION not in kinds(h) and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    else:
        assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
        [rec] = [e for e in h.coord.store.exceptions(open_only=True)
                 if e.kind == EXIT_SEEN_AFTER_ITS_END]
        assert rec.idea_id == idea and rec.order_ref == out.order_ref
        assert "now shows it working" not in rec.detail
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


def test_a_broker_flipping_on_every_read_never_gets_a_stop_beside_the_exit(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    for k in range(16):
        flip(h, out.order_ref, "Submitted" if k % 2 == 0 else "Rejected")
        step(h)
        assert beyond_position(h) <= 0
        marks_equal_journal(h)
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1  # never two ended reads in a row
    assert count(h, EXIT_ENDED_AGAIN) == STOP_RESTORES_AFTER_REVIVAL + 1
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
        EXIT_SEEN_AFTER_ITS_END, EXIT_ENDED_AGAIN, "PROTECTIVE_STOP_REPLACE_SUBMIT"}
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
    step(h)
    tried = []
    real_restore = h.coord._restore_stop
    h.coord._restore_stop = lambda intent: (tried.append(intent.order_ref), real_restore(intent))
    for _ in range(3):
        step(h)
    assert tried == []  # nothing owed: the exit is not even looked at again (no broker reads)
    assert count(h, EXIT_ENDED_AGAIN) == 1 and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert h.broker.submit_calls == calls and not stops(h)
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1 and UNPROTECTED_POSITION in kinds(h)
    marks_equal_journal(h)
    h.coord.close()


# ---------------------------------------------------------------- R2-4, evidence, mode, cost


def test_the_revived_record_is_resolved_when_the_exit_ends_again_unfilled(tmp_path):
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == EXIT_SEEN_AFTER_ITS_END]
    assert "now shows it working" in rec.detail and "ended again" in rec.detail
    flip(h, out.order_ref, "Rejected")
    step(h)
    assert EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert h.coord.ledger()[0].quantity == 2  # resolved although the idea is not flat
    h.coord.close()


def test_a_revived_exit_of_unknown_outcome_records_no_end_and_places_nothing(tmp_path):
    """The evidence rule stays: a revived close that leaves the open orders with no
    completed-orders row is of unknown outcome (UNRESOLVED): no EXIT_ENDED_AGAIN, no stop."""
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
        marks_equal_journal(h)
    h.coord.close()


def test_an_exit_still_listed_among_the_open_orders_is_not_shown_ended(tmp_path):
    """A broker that keeps the revived close in its open orders with a terminal status: the
    intent reads REJECTED, but the order has not left the working set, so no end is recorded and
    nothing is placed (the record stays open, no churn)."""
    h = harness(tmp_path)
    opened(h)
    out = close(h, "REJECT")
    flip(h, out.order_ref, "Submitted")
    step(h)
    b = h.broker
    real_open = b.open_orders
    b.open_orders = lambda: [o.model_copy(update={"status": OrderStatus.REJECTED})
                             if o.order_ref == out.order_ref else o for o in real_open()]
    for _ in range(3):
        step(h)
        assert count(h, EXIT_ENDED_AGAIN) == 0 and count(h, EXIT_SEEN_AFTER_ITS_END) == 1
        assert not stops(h) and EXIT_SEEN_AFTER_ITS_END in kinds(h)
        marks_equal_journal(h)
    h.coord.close()


def test_a_revived_exit_concluded_absent_by_inference_then_halted_gets_no_stop(tmp_path):
    """The evidence rule after a revival: the revived close leaves the open orders with no
    completed-orders row, only no-trace lookups conclude it absent, the resend is halted. Its
    record is resolved (it no longer shows working), the end is journaled, but no stop is placed
    beside an attempt that may still be alive; UNPROTECTED_POSITION stays open."""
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
    assert h.coord.intent(out.order_ref).state == IntentState.HALTED
    assert "NO_TRACE_AT_BROKER" in h.events(out.order_ref)
    assert count(h, EXIT_ENDED_AGAIN) == 1 and EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    assert h.coord._refresh_exit_marks()[out.order_ref].inferred_absent
    assert UNPROTECTED_POSITION in kinds(h)
    assert any("only no-trace lookups" in e.detail.get("reason", "")
               for e in h.coord.store.journal(out.order_ref)
               if e.event == "PROTECTIVE_STOP_NOT_REPLACED")
    h.coord.close()


def test_the_bounded_mode_never_revives_an_exit_nor_records_an_end_again(tmp_path):
    h = harness(tmp_path, **BOUNDED)
    h.execute("p1", open_action("open1", entry="50.02", stop=STOP, target=None))
    out = close(h, "REJECT")
    assert len(stops(h)) == 1
    flip(h, out.order_ref, "Submitted")
    step(h)
    flip(h, out.order_ref, "Rejected")
    step(h)
    step(h)
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 0 and count(h, EXIT_ENDED_AGAIN) == 0
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    h.coord.close()


def test_a_sync_with_revived_exits_in_the_history_reads_no_whole_journal(tmp_path):
    """Per-sync cost: a revived exit adds no journal read and no scan of all intents."""
    h = Harness(tmp_path, policy=MockPolicy(quantity=1, quantity_per_add=1,
                                            max_notional_usd=Decimal(1000)))
    refs = []
    for i in range(6):
        h.execute(f"p{i}", open_action(f"open{i}", entry="50.02", stop=STOP, target=TARGET))
        refs.append(close(h, "REJECT", idea=f"p{i}:open{i}", n=str(i)).order_ref)
    for ref in refs[:3]:
        flip(h, ref, "Submitted")
    step(h)
    for ref in refs[:3]:
        flip(h, ref, "Rejected")
    store = h.coord.store
    calls = {"journal": 0, "intents": 0, "inside": 0}
    real_journal, real_intents = store.journal, store.intents
    real_ended = h.coord._revived_exits_ended
    inside = {"on": False}

    def journal(order_ref=None):
        calls["journal"] += 1
        return real_journal(order_ref)

    def intents(states=None):
        calls["intents"] += 1
        calls["inside"] += inside["on"]
        return real_intents(states) if states is not None else real_intents()

    def ended(open_orders, now):
        inside["on"] = True
        try:
            return real_ended(open_orders, now)
        finally:
            inside["on"] = False

    store.journal, store.intents, h.coord._revived_exits_ended = journal, intents, ended
    step(h)  # the three are shown ended again
    assert count_rows(real_journal, EXIT_ENDED_AGAIN) == 3
    step(h)  # their stops come back
    assert count_rows(real_journal, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 6 + 3
    assert calls["journal"] == 0  # never the whole journal, never one per exit
    assert calls["inside"] == 0  # the end-again record reads only the revived exits' intents
    h.coord.close()


def count_rows(journal, event: str) -> int:
    return sum(1 for e in journal() if e.event == event)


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
