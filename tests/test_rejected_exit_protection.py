"""Default exit mode: an exit that ENDS without flattening the idea (the broker rejects it, cancels
what is left of it, or it is refused / halted) gives the idea back the stop its netting cancelled.

Before this change only the bounded exit mode (``exit_validity_seconds``, the paper experiments)
did so; in the default mode (the runtime service in mock and shadow) the position kept no stop,
an UNPROTECTED_POSITION exception stayed open and nothing ever placed the stop again.

The rule (``ExecutionCoordinator._settle_ended_exits`` / ``_restore_stop``, both modes): once per
ended exit, only on broker evidence that it ended, never while any exit of the idea may be live
(recorded, unknown outcome or working), never after an exit reported filled, sized to the smallest
of the ledger after every applied fill, the broker position less every working exit-side order and
what was held before the exit less its reported fill. Never resent. In the default mode an idea
with a target gets the stop alone back (PROTECTIVE_TARGET_NOT_REPLACED records the target); a
reference-series stop or a backstop is left to a human (UNPROTECTED_POSITION stays open), as in
the bounded mode.

SimBroker (strict), invented data only: the invented ticker of execution_harness and invented,
deliberately odd levels.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import SYMBOL, Harness, action, open_action
from test_exit_resend_hidden_original import legacy  # noqa: F401 (a fixture)

from tradingbot.execution import operator_catalog as cat
from tradingbot.execution.broker import BrokerError, OrderSide, OrderType
from tradingbot.execution.coordinator import (
    INSTRUMENT_BLOCKING_KINDS,
    PROTECTIVE_TARGET_NOT_REPLACED,
    UNPROTECTED_POSITION,
)
from tradingbot.execution.sim_broker import SimulatedCrash
from tradingbot.execution.store import UNRESOLVED_STATES, IntentState
from tradingbot.models import Action, MockPolicy, PositionSide

STOP, TARGET = "48.17", "55.31"
SHORT_STOP, SHORT_TARGET = "51.37", "46.13"
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}


def two(tmp_path, **config) -> Harness:
    return Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                               max_notional_usd=Decimal(1000)), **config)


def opened(h: Harness, *, target: str | None = TARGET, side=PositionSide.LONG):
    if side == PositionSide.SHORT:
        out = h.execute("p1", open_action(entry="49.98", stop=SHORT_STOP, target=SHORT_TARGET
                                          if target else None, side=side))
    else:
        out = h.execute("p1", open_action(entry="50.02", stop=STOP, target=target))
    assert out.filled_quantity == 2
    [pos] = h.coord.ledger()
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    return pos


def close(h: Harness, n: int = 1, behaviour: str | None = None, side=PositionSide.LONG, **kw):
    if behaviour:
        h.broker.script_next_submit(behaviour, **kw)
    return h.execute(f"c{n}", action(f"close{n}", Action.CLOSE, idea="p1:open", side=side))


def stops(h: Harness):
    return [o for o in h.broker.open_orders() if o.order_type == OrderType.STP]


def kinds(h: Harness) -> list[str]:
    return [e.kind for e in h.coord.store.exceptions(open_only=True)]


def idle(h: Harness, n: int = 4, seconds: float = 5) -> None:
    for _ in range(n):
        h.clock.advance(seconds)
        h.coord.sync()


def beyond_position(h: Harness) -> int:
    """Exit-side working quantity (one-cancels-other siblings once) less what the broker holds."""
    held = sum(p.quantity for p in h.broker.positions() if p.contract.symbol == SYMBOL)
    groups: dict[tuple, int] = {}
    for o in h.broker.open_orders():
        if o.reduce_only:
            k = (o.side, o.parent_ref or o.order_ref)
            groups[k] = max(groups.get(k, 0), o.remaining)
    sells = sum(q for (side, _), q in groups.items() if side == OrderSide.SELL)
    buys = sum(q for (side, _), q in groups.items() if side == OrderSide.BUY)
    return max(sells - max(held, 0), buys - max(-held, 0))


def live_exit(h: Harness) -> bool:
    return any(i.action in (Action.REDUCE, Action.CLOSE)
               for i in h.coord.store.intents(UNRESOLVED_STATES | {IntentState.WORKING}))


def reject_working(h: Harness, ref: str) -> None:
    """Test control (no SimBroker method does it): the broker rejects what is still working of an
    order, as IBKR can report a part-filled order Inactive / rejected."""
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Rejected', reason='INVENTED_REMAINDER_REJECTED', "
                  "updated_at=? WHERE order_ref=? AND status IN "
                  "('PendingSubmit','PreSubmitted','Submitted','PartiallyFilled')",
                  (h.clock.now().isoformat(), ref))


# ---------------------------------------------------------------- A, B: a full close rejected


def test_a_rejected_close_gets_its_stop_back_for_the_whole_position(tmp_path):
    h = two(tmp_path)
    pos = opened(h)
    out = close(h, behaviour="REJECT")
    assert out.state == IntentState.REJECTED
    [stop] = stops(h)
    assert stop.order_ref == f"{pos.stop_ref}2" and stop.parent_ref is None
    assert stop.side == OrderSide.SELL and stop.remaining == 2
    assert stop.stop_price == Decimal(STOP) and stop.reduce_only
    assert h.coord._protection(pos.idea_id) == "CONFIRMED" and out.protection == "CONFIRMED"
    [new] = h.coord.ledger()
    assert new.stop_ref == stop.order_ref and new.stop_price == STOP and new.quantity == 2
    assert UNPROTECTED_POSITION not in kinds(h)
    assert h.broker.submit_calls == 3  # bracket, the rejected close, the stop placed again
    events = h.events(out.order_ref)
    assert events.count("EXIT_STOP_CANCELLED") == 2  # the stop and the target
    assert events.count("PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    idle(h, 6, 30)  # placed once: later syncs place nothing
    assert h.broker.submit_calls == 3 and len(stops(h)) == 1
    assert beyond_position(h) <= 0
    assert h.coord.reconcile().clean
    h.coord.close()


def test_the_target_is_not_placed_again_and_that_is_recorded_not_blocking(tmp_path):
    h = two(tmp_path)
    pos = opened(h)
    close(h, behaviour="REJECT")
    working = h.working()
    assert pos.target_ref not in working and len(working) == 1  # the stop alone
    [e] = [e for e in h.coord.store.exceptions(open_only=True)
           if e.kind == PROTECTIVE_TARGET_NOT_REPLACED]
    assert e.idea_id == pos.idea_id and pos.target_ref in e.detail and TARGET in e.detail
    assert PROTECTIVE_TARGET_NOT_REPLACED not in INSTRUMENT_BLOCKING_KINDS
    assert cat.action_for(PROTECTIVE_TARGET_NOT_REPLACED)[0] == cat.ACKNOWLEDGE
    [ledger] = h.coord.ledger()
    assert ledger.target_ref == pos.target_ref and ledger.target_price == TARGET  # as recorded
    h.coord.close()


def test_the_target_record_is_acknowledged_by_the_operator_and_never_reopened(tmp_path):
    from tradingbot.execution import settlement as S
    h = two(tmp_path)
    opened(h)
    close(h, behaviour="REJECT")
    [e] = [e for e in h.coord.store.exceptions(open_only=True)
           if e.kind == PROTECTIVE_TARGET_NOT_REPLACED]
    r = S.acknowledge_exception(
        h.coord, request_id="inv-ack-0413", exc_id=e.id, kind=e.kind,
        confirmation=cat.acknowledge_phrase(e.id, e.kind),
        note="invented: read the record, the stop alone is fine", operator="inv-operator")
    assert r.status == "APPLIED"
    idle(h)
    assert PROTECTIVE_TARGET_NOT_REPLACED not in kinds(h) and len(stops(h)) == 1
    h.coord.close()


def test_after_the_restored_stop_the_publishers_stop_change_and_close_work(tmp_path):
    h = two(tmp_path)
    opened(h)
    close(h, behaviour="REJECT")
    m = h.execute("m1", action("raise1", Action.MODIFY, idea="p1:open", stop="48.63"))
    assert m.state == IntentState.APPLIED, m
    [stop] = stops(h)
    assert stop.stop_price == Decimal("48.63") and stop.remaining == 2
    assert h.coord.ledger()[0].stop_price == "48.63"
    out = close(h, 2)
    assert out.state == IntentState.FILLED, out
    [flat] = h.coord.ledger()
    assert flat.quantity == 0 and h.broker.open_orders() == []
    assert h.broker.submit_calls == 4  # bracket, rejected close, restored stop, close
    assert h.coord.reconcile().clean
    h.coord.close()


def test_a_later_target_change_fails_visibly_after_the_stop_alone_came_back(tmp_path):
    from tradingbot.execution.coordinator import MODIFY_NOT_CONFIRMED
    h = two(tmp_path)
    opened(h)
    close(h, behaviour="REJECT")
    m = h.execute("m1", action("target1", Action.MODIFY, idea="p1:open", target="56.07"))
    assert m.state == IntentState.REJECTED and MODIFY_NOT_CONFIRMED in kinds(h)
    assert len(stops(h)) == 1 and h.broker.submit_calls == 3  # nothing placed for it
    h.coord.close()


def test_a_rejected_close_without_a_target_gets_its_stop_back_and_records_nothing_else(tmp_path):
    h = two(tmp_path)
    opened(h, target=None)
    close(h, behaviour="REJECT")
    assert len(stops(h)) == 1 and kinds(h) == []
    h.coord.close()


def test_a_short_whose_cover_is_rejected_gets_its_buy_stop_back(tmp_path):
    h = two(tmp_path, risk_families=((SYMBOL, "STK", "1"),))
    pos = opened(h, side=PositionSide.SHORT)
    out = close(h, behaviour="REJECT", side=PositionSide.SHORT)
    assert out.state == IntentState.REJECTED
    [stop] = stops(h)
    assert stop.side == OrderSide.BUY and stop.remaining == 2
    assert stop.stop_price == Decimal(SHORT_STOP)
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert sum(p.quantity for p in h.broker.positions()) == -2
    assert beyond_position(h) <= 0
    h.coord.close()


def test_a_definite_submit_error_on_the_close_gets_the_stop_back_in_the_same_call(tmp_path):
    h = two(tmp_path)
    opened(h)
    real = h.broker.submit

    def submit(order, children=()):
        if order.order_type == OrderType.LMT and order.side == OrderSide.SELL:
            raise BrokerError("invented: the close was refused before it was sent")
        return real(order, children)

    h.broker.submit = submit
    out = close(h)
    assert out.state == IntentState.REJECTED and "SUBMIT_ERROR" in out.reasons
    assert len(stops(h)) == 1 and out.protection == "CONFIRMED"
    h.coord.close()


# ---------------------------------------------------------------- C: part filled, then ended


@pytest.mark.parametrize("ending", ["rejected", "cancelled"])
def test_a_part_filled_close_whose_rest_ends_gets_a_stop_for_the_remainder_only(tmp_path, ending):
    h = two(tmp_path)
    pos = opened(h)
    out = close(h, behaviour="REST")
    assert not stops(h)
    h.broker.fill(out.order_ref, quantity=1)
    h.coord.sync()
    assert h.coord.ledger()[0].quantity == 1 and not stops(h)  # 1 still committed to the exit
    if ending == "rejected":
        reject_working(h, out.order_ref)
    else:
        h.broker.expire_day_orders()  # the DAY exit expires at the session end
    h.coord.sync()
    assert h.coord.intent(out.order_ref).state == IntentState.CANCELLED  # part filled
    [stop] = stops(h)
    assert stop.remaining == 1 and stop.stop_price == Decimal(STOP)  # never 2
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert beyond_position(h) <= 0
    idle(h)
    assert len(stops(h)) == 1 and h.broker.submit_calls == 3
    assert close(h, 2).state == IntentState.FILLED
    assert h.coord.ledger()[0].quantity == 0 and h.broker.open_orders() == []
    h.coord.close()


def test_after_a_part_filled_opener_a_rejected_close_restores_what_is_held(tmp_path):
    h = two(tmp_path)
    h.broker.script_next_submit("PARTIAL", quantity=1)
    h.execute("p1", open_action(entry="50.02", stop=STOP, target=TARGET))
    assert h.coord.ledger()[0].quantity == 1
    out = close(h, behaviour="REJECT")
    assert out.state == IntentState.REJECTED
    [stop] = stops(h)
    assert stop.remaining == 1 and not [o for o in h.broker.open_orders() if not o.reduce_only]
    assert beyond_position(h) <= 0
    h.coord.close()


def test_the_restoration_is_sized_to_the_broker_room_beside_a_sell_that_is_not_the_bots(tmp_path):
    """A sell that is not the bot's works in the contract (invented). The netting refuses a close
    of 2 beside it (EXIT_WOULD_OVERCOMMIT) after it cancelled the stop and the target: the close
    ends REFUSED and the stop is placed again for the room left, 1. The unchanged upkeep
    (``_maintain_protection``, review N1) then sizes the idea's stop to its share of the broker
    position, 2, which does not subtract orders that are not the bot's: the same over-commitment
    the original bracket had beside that order before the exit; reconciliation reports the
    order (ORPHAN_WORKING_ORDER). Pinned as found; not introduced by the restoration."""
    from tradingbot.execution.broker import ContractRef, OrderIntent
    h = two(tmp_path)
    pos = opened(h)
    contract = ContractRef.model_validate_json(pos.contract)
    h.broker.script_next_submit("REST")
    h.broker.submit(OrderIntent(order_ref="FOREIGN-1", contract=contract, side=OrderSide.SELL,
                                quantity=1, order_type=OrderType.LMT,
                                limit_price=Decimal("57.19"), reduce_only=True))
    h.coord.sync()
    before = beyond_position(h)
    assert before == 1  # stop and target (one-cancels-other) for 2 beside the foreign 1
    out = close(h)
    assert out.state == IntentState.REFUSED, out
    [placed] = [e for e in h.coord.store.journal() if e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT"]
    assert placed.detail["quantity"] == 1  # the restoration's own size: the room
    [stop] = stops(h)
    assert stop.remaining == 2 and beyond_position(h) == before  # the upkeep's, as before
    assert "ORPHAN_WORKING_ORDER" in [d.kind.value for d in h.coord.reconcile().discrepancies]
    h.coord.close()


def test_the_restored_stop_leaves_room_for_another_ideas_working_exit(tmp_path):
    """Two ideas of the bot in one contract; the second one's reduction works. The first one's
    rejected close gets a stop that, with everything working, never sells more than is held."""
    h = two(tmp_path)
    opened(h)
    h.execute("p2", open_action("open2", entry="50.02", stop="47.93", target="56.41"))
    assert sum(p.quantity for p in h.broker.positions()) == 4
    h.broker.script_next_submit("REST")
    r = h.execute("r2", action("half2", Action.REDUCE, idea="p2:open2", fraction="0.5"))
    assert r.state == IntentState.WORKING, r
    assert beyond_position(h) <= 0
    close(h, behaviour="REJECT")
    first = next(p for p in h.coord.ledger() if p.idea_id == "p1:open")
    assert h.working()[first.stop_ref].remaining == 2
    assert beyond_position(h) <= 0
    h.coord.close()


# ---------------------------------------------------------------- D: a reduction rejected


@pytest.mark.parametrize("when", ["at_submit", "while_working"])
def test_a_rejected_reduction_sizes_stop_and_target_back_up(tmp_path, when):
    """Unchanged behaviour, pinned: a REDUCE resizes the children down (never cancels them), and
    once it ends they are sized back to the position by ``_maintain_protection``."""
    h = two(tmp_path)
    pos = opened(h)
    reduce = action("half1", Action.REDUCE, idea="p1:open", fraction="0.5")
    if when == "at_submit":
        h.broker.script_next_submit("REJECT")
        out = h.execute("r1", reduce)
    else:
        h.broker.script_next_submit("REST")
        out = h.execute("r1", reduce)
        w = h.working()
        assert w[pos.stop_ref].remaining == 1 and w[pos.target_ref].remaining == 1
        reject_working(h, out.order_ref)
        h.coord.sync()
    assert h.coord.intent(out.order_ref).state == IntentState.REJECTED
    w = h.working()
    assert w[pos.stop_ref].remaining == 2 and w[pos.target_ref].remaining == 2
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert "PROTECTIVE_STOP_REPLACE_SUBMIT" not in h.events()
    assert h.broker.submit_calls == 2
    h.coord.close()


# ---------------------------------------------------------------- E: restoring protection fails


@pytest.mark.parametrize("behaviour", ["REJECT", "LOST_ACK_NOT_PLACED", "LOST_ACK_REJECTED"])
def test_a_restored_stop_that_does_not_reach_the_broker_is_reported_and_never_repeated(
        tmp_path, behaviour):
    h = two(tmp_path)
    pos = opened(h)
    h.broker.script_next_submit("REJECT")  # the close
    h.broker.script_next_submit(behaviour)  # the stop placed again
    close(h)
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    assert h.coord._protection(pos.idea_id) == "UNPROTECTED"
    idle(h, 6, 30)
    assert h.broker.submit_calls == 3 and not stops(h)  # one placement, never a second
    assert UNPROTECTED_POSITION in kinds(h)
    # The publisher's next close still works and the evidence (flat) resolves the exception.
    h.broker.set_quote(SYMBOL, "49.98", "50.02")  # a fresh quote after the idle minutes
    h.broker.script_next_submit("FILL")
    assert close(h, 2).state == IntentState.FILLED
    assert h.coord.ledger()[0].quantity == 0 and UNPROTECTED_POSITION not in kinds(h)
    assert h.broker.open_orders() == []
    h.coord.close()


def test_a_restored_stop_whose_ack_is_lost_but_placed_is_adopted_by_its_ref(tmp_path):
    h = two(tmp_path)
    pos = opened(h)
    h.broker.script_next_submit("REJECT")
    h.broker.script_next_submit("LOST_ACK_PLACED")
    close(h)
    [stop] = stops(h)
    assert stop.order_ref == h.coord.ledger()[0].stop_ref and stop.remaining == 2
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert "PROTECTIVE_STOP_REPLACE_ACK_LOST" in h.events()
    idle(h, 6, 30)
    assert h.broker.submit_calls == 3 and len(stops(h)) == 1
    h.coord.close()


def test_a_restored_stop_refused_with_a_definite_error_is_not_retried(tmp_path):
    h = two(tmp_path)
    opened(h)
    real = h.broker.submit

    def submit(order, children=()):
        if order.order_type == OrderType.STP and order.parent_ref is None:
            raise BrokerError("invented: the restored stop was refused before it was sent")
        return real(order, children)

    h.broker.submit = submit
    close(h, behaviour="REJECT")
    assert "PROTECTIVE_STOP_REPLACE_FAILED" in h.events()
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    idle(h, 6, 30)
    assert [e for e in h.events() if e == "PROTECTIVE_STOP_REPLACE_SUBMIT"] == [
        "PROTECTIVE_STOP_REPLACE_SUBMIT"]
    h.coord.close()


def test_an_unreadable_broker_at_the_restoration_defers_it_to_a_later_sync(tmp_path):
    h = two(tmp_path)
    pos = opened(h)
    real = h.broker.completed_orders
    failing = {"left": 2}

    def completed(since=None):
        if since is None and failing["left"]:  # the restoration's own read (sync passes since)
            failing["left"] -= 1
            raise BrokerError("invented: completed orders unreadable")
        return real(since)

    h.broker.completed_orders = completed
    close(h, behaviour="REJECT")
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    assert "PROTECTIVE_STOP_REPLACE_DEFERRED" in h.events()
    h.coord.sync()  # still unreadable: deferred again, nothing placed
    assert not stops(h)
    h.coord.sync()  # readable: placed once, confirmed, the exception resolved by that evidence
    assert len(stops(h)) == 1 and h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert UNPROTECTED_POSITION not in kinds(h) and "PROTECTION_RESTORED" in h.events()
    idle(h)
    assert h.broker.submit_calls == 3
    h.coord.close()


def test_a_failed_sync_places_nothing(tmp_path):
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="REST")
    reject_working(h, out.order_ref)
    h.broker.lookup_failures = 1  # the next full sync fails: nothing is decided on it
    assert h.coord.sync() is False
    assert not stops(h) and h.broker.submit_calls == 2
    assert h.coord.sync() is True
    assert len(stops(h)) == 1
    h.coord.close()


# ---------------------------------------------------------------- F: exit of unknown outcome


def test_nothing_is_placed_while_the_close_is_of_unknown_outcome_and_never_resent(tmp_path):
    # Rule R (DECIDED 61): the close of unknown outcome is never sent again under its ref (before:
    # the no-trace resend); nothing is placed beside it meanwhile.
    h = two(tmp_path)
    opened(h)
    first = close(h, behaviour="LOST_ACK_NOT_PLACED")
    assert first.state == IntentState.UNRESOLVED
    for _ in range(6):
        h.clock.advance(5)
        h.broker.set_quote(SYMBOL, "49.98", "50.02")
        h.coord.recover()
        assert not (stops(h) and live_exit(h)), "a stop beside an exit that may be live"
    assert h.broker.submit_calls == 2  # bracket, close: nothing sent again
    assert h.coord.intent(first.order_ref).state == IntentState.UNRESOLVED
    assert not stops(h) and h.coord.ledger()[0].quantity == 2
    assert "PROTECTIVE_STOP_REPLACE_SUBMIT" not in h.events()
    h.coord.close()


@pytest.mark.usefixtures("legacy")
def test_a_resent_close_that_is_rejected_after_no_trace_does_not_get_the_stop_back(tmp_path):
    """A journal written before rule R (``legacy``: 1fd724c's resend replayed). Review SHOULD FIX
    1: the first attempt's absence is only inferred from no-trace lookups,
    so the resend's rejection proves nothing about it: no stop, UNPROTECTED_POSITION open as on
    main, and one journal row says why."""
    h = two(tmp_path)
    opened(h)
    first = close(h, behaviour="LOST_ACK_NOT_PLACED")
    h.broker.script_next_submit("REJECT")  # the no-trace resend
    for _ in range(6):
        h.clock.advance(5)
        h.broker.set_quote(SYMBOL, "49.98", "50.02")
        h.coord.recover()
        assert not (stops(h) and live_exit(h))
    assert h.coord.intent(first.order_ref).state == IntentState.REJECTED
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    assert h.broker.submit_calls == 3  # bracket, close, resend: nothing placed
    rows = [e for e in h.coord.store.journal(first.order_ref)
            if e.event == "PROTECTIVE_STOP_NOT_REPLACED"]
    assert len(rows) == 1 and "no-trace" in rows[0].detail["reason"]
    h.coord.close()


def test_a_close_adopted_working_after_a_lost_ack_keeps_no_stop_beside_it(tmp_path):
    h = two(tmp_path)
    opened(h)
    first = close(h, behaviour="LOST_ACK_PLACED_RESTING")
    assert h.coord.intent(first.order_ref).state == IntentState.WORKING
    idle(h, 6, 30)
    assert not stops(h) and h.broker.submit_calls == 2
    reject_working(h, first.order_ref)  # then it ends: only now the stop comes back
    h.coord.sync()
    assert len(stops(h)) == 1 and h.broker.submit_calls == 3
    h.coord.close()


def test_with_the_resend_budget_spent_the_close_stays_live_and_nothing_is_placed(tmp_path):
    h = two(tmp_path, max_submit_attempts=1)
    opened(h)
    first = close(h, behaviour="LOST_ACK_NOT_PLACED")
    for _ in range(8):
        h.clock.advance(5)
        h.coord.recover()
    assert h.coord.intent(first.order_ref).state == IntentState.UNRESOLVED
    assert "NO_TRACE_RESEND_BUDGET_EXHAUSTED" in h.events(first.order_ref)
    assert not stops(h) and h.broker.submit_calls == 2
    h.coord.close()


# ---------------------------------------------------------------- G: restart


def test_a_restart_between_the_rejection_and_the_restoration_restores_from_the_journal(tmp_path):
    h = two(tmp_path)
    opened(h)
    real_adopt, real_sync = h.coord._adopt, h.coord.sync
    armed = {"now": False}

    def adopt(intent, orders, fills):
        armed["now"] = intent.action == Action.CLOSE
        return real_adopt(intent, orders, fills)

    def sync(*a, **k):
        if armed["now"]:
            armed["now"] = False
            raise SimulatedCrash("invented: the process died right after the rejection")
        return real_sync(*a, **k)

    h.coord._adopt, h.coord.sync = adopt, sync
    with pytest.raises(SimulatedCrash):
        close(h, behaviour="REJECT")
    assert not stops(h)
    ref = h.coord.store.intents()[-1].order_ref
    h.restart()  # a new process: the journal is the only memory
    assert h.coord.intent(ref).state == IntentState.REJECTED
    h.coord.recover()
    assert len(stops(h)) == 1 and stops(h)[0].remaining == 2
    assert h.broker.submit_calls == 1  # counted since the restart: the stop placed again
    h.restart()
    h.coord.recover()
    idle(h)
    assert len(stops(h)) == 1 and h.broker.submit_calls == 0  # never a second after restarts
    h.coord.close()


# ---------------------------------------------------------------- H: the halt switch


def test_under_the_halt_the_stop_is_still_placed_again(tmp_path):
    """Existing policy (ExecutionConfig.halt_file): nothing that could add exposure is submitted;
    protective orders are still sized. A reduce-only stop capped at what is held adds none, and
    the bounded mode already places it under the halt."""
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="REST")
    h.halt()
    reject_working(h, out.order_ref)
    h.coord.sync()
    assert len(stops(h)) == 1 and stops(h)[0].remaining == 2
    assert UNPROTECTED_POSITION not in kinds(h)
    h.coord.close()


def test_a_close_halted_before_its_netting_leaves_the_original_stop_alone(tmp_path):
    h = two(tmp_path)
    pos = opened(h)
    h.halt()
    out = close(h)
    assert out.state == IntentState.HALTED
    assert [s.order_ref for s in stops(h)] == [pos.stop_ref] and pos.target_ref in h.working()
    assert "EXIT_STOP_CANCELLED" not in h.events(out.order_ref)
    assert h.broker.submit_calls == 1
    h.coord.close()


# ---------------------------------------------------------------- J: the bounded mode, unchanged


def test_in_bounded_mode_an_idea_with_a_target_is_still_left_to_a_human(tmp_path):
    """Pinned (the paper experiments): the bounded mode places a plain stop only, as before."""
    h = two(tmp_path, **BOUNDED)
    opened(h)
    close(h, behaviour="REJECT")
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    assert PROTECTIVE_TARGET_NOT_REPLACED not in kinds(h)
    assert "PROTECTIVE_STOP_NOT_REPLACED" in h.events()
    assert h.broker.submit_calls == 2
    h.coord.close()


def test_in_bounded_mode_a_plain_stop_is_still_placed_again(tmp_path):
    h = two(tmp_path, **BOUNDED)
    opened(h, target=None)
    close(h, behaviour="REJECT")
    [stop] = stops(h)
    assert stop.remaining == 2 and kinds(h) == []
    h.coord.close()


# ---------------------------------------------------------------- identity of the other paths


def test_a_close_that_fills_is_unchanged_apart_from_the_marker_row(tmp_path):
    h = two(tmp_path)
    opened(h)
    seen = len(h.events())
    out = close(h)
    assert out.state == IntentState.FILLED
    # b59f153: INTENT_RECORDED, PROTECTIVE_CANCELLED x2, SUBMIT, ACK, FILL (the probe's K1 row)
    assert h.events()[seen:] == [
        "INTENT_RECORDED", "PROTECTIVE_CANCELLED", "EXIT_STOP_CANCELLED", "PROTECTIVE_CANCELLED",
        "EXIT_STOP_CANCELLED", "SUBMIT", "ACK", "FILL"]
    assert "PROTECTIVE_STOP_REPLACE_SUBMIT" not in h.events() and h.broker.submit_calls == 2
    idle(h)
    assert h.broker.open_orders() == [] and h.broker.submit_calls == 2
    h.coord.close()


# ---------------------------------------------------------------- through the runtime service


def test_runtime_a_rejected_close_then_the_stop_change_and_the_close_work():
    """RuntimeService.run_once in mock mode (interpreter -> gateway -> coordinator -> SimBroker),
    the confirmed-positions harness, the switch that lets the interpreter follow the bot's
    confirmed position after a stated close on (with it absent the later posts are held by the
    interpreter, NO_OPEN_IDEA_IN_CONTEXT, before and after this change)."""
    from confirmed_position_harness import run_sequence
    steps = run_sequence([
        {"text": "$TLT: Closing our long here.", "submit": "REJECT"},
        "$TLT: Raising our stop to $87.00.",
        "$TLT: Closing our long here.",
    ], follow=True)
    opener, rejected, raised, closed = steps
    assert opener["stops"] == ["TLT SELL 2 STOP 86.00"]
    assert [a["status"] for a in rejected["actions"]] == ["REJECTED"]
    assert "PROTECTION_CONFIRMED" in rejected["actions"][0]["reasons"]
    assert rejected["position"] == ["TLT +2"] and rejected["stops"] == ["TLT SELL 2 STOP 86.00"]
    assert rejected["working"] == []  # the target is not placed again
    assert raised["stops"] == ["TLT SELL 2 STOP 87.00"]
    assert [a["status"] for a in raised["actions"]] == ["EXECUTED"]
    assert closed["position"] == [] and closed["stops"] == [] and closed["working"] == []


def test_runtime_a_short_whose_cover_is_rejected_keeps_a_buy_stop():
    from confirmed_position_harness import run_sequence
    steps = run_sequence([{"text": "$TLT: Covering our short here.", "submit": "REJECT"}],
                         follow=True, context="short")
    assert steps[-1]["position"] == ["TLT -2"]
    assert steps[-1]["stops"] == ["TLT BUY 2 STOP 91.50"]


def test_runtime_a_direct_future_whose_close_is_rejected_gets_its_stop_back():
    from confirmed_position_harness import run_sequence
    steps = run_sequence([{"text": "$QOIL: Closing our long here.", "submit": "REJECT"}],
                         follow=None, context="long_qoil")
    [stop] = steps[-1]["stops"]
    assert stop.endswith("SELL 2 STOP 69.80") and len(steps[-1]["position"]) == 1


def test_runtime_a_reference_series_family_is_left_unprotected_and_alerted(tmp_path):
    """REFERENCE_TRIGGER stop with a BASIS_SHIFT backstop (runtime/mock_multi_asset.py): the stop
    is a price condition on the reference series and a backstop works beside it, both inside the
    bracket. Placed again apart, they could sell twice what is held: left to a human (as in the
    bounded mode); UNPROTECTED_POSITION stays open and the contract is blocked."""
    from tradingbot.runtime import mock_multi_asset as mma
    sc = mma.Scenario("index", "QIDX", "REFERENCE_TRIGGER", [
        mma.Step(0, "We are now long $QIDX at 5,010. Stop 4,980. Target 5,070.", "EXECUTED",
                 action="OPEN"),
        mma.Step(60, "Closing our $QIDX long, with thanks to the odd quiet tape.", "EXECUTED",
                 action="CLOSE"),
    ])
    run = mma.MockMultiAssetRun(tmp_path, sc)
    try:
        while (run.clock.now() - mma.START).total_seconds() <= 30:
            run.step()
        assert len([o for o in run.broker.open_orders()]) == 3  # stop, target, backstop
        run.broker.script_next_submit("REJECT")
        for _ in range(18):
            run.step()
        ex = run.service.coordinator.store
        assert run.broker.open_orders() == []
        assert UNPROTECTED_POSITION in [e.kind for e in ex.exceptions(open_only=True)]
        assert any(e.event == "PROTECTIVE_STOP_NOT_REPLACED" for e in ex.journal())
        assert not any(e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT" for e in ex.journal())
    finally:
        run.close()


# ---------------------------------------------------------------- review round 2: the evidence rule


def _ghost(h: Harness, refs: set[str]) -> None:
    """The broker reports nothing of the orders under ``refs`` (open orders, executions,
    completed orders) while they exist and work: a placed order whose acknowledgement was lost
    and that the broker does not show yet. Emptying ``refs`` makes them visible again."""
    b = h.broker
    oo, ex, co = b.open_orders, b.executions, b.completed_orders
    b.open_orders = lambda: [o for o in oo() if o.order_ref not in refs]
    b.executions = lambda since=None: [f for f in ex(since) if f.order_ref not in refs]
    b.completed_orders = lambda since=None: [o for o in co(since) if o.order_ref not in refs]


def _close_ref() -> str:
    from tradingbot.execution.coordinator import order_ref_for
    return order_ref_for("c1", 1, "close1")


def _falls(h: Harness) -> None:
    h.broker.set_quote(SYMBOL, "47.00", "47.04")  # through every stop of these tests


def _held(h: Harness) -> int:
    return sum(p.quantity for p in h.broker.positions() if p.contract.symbol == SYMBOL)


def _no_stop_reason(h: Harness, ref: str) -> list[str]:
    return [e.detail["reason"] for e in h.coord.store.journal(ref)
            if e.event == "PROTECTIVE_STOP_NOT_REPLACED"]


def test_a_hidden_close_is_cancelled_before_any_resend_and_its_stop_comes_back(tmp_path):
    """Review l03, changed on purpose by the resend fix (review S2): the close is placed, its ack
    lost, the broker reports nothing of it; the halt is on. Before the fix the no-trace resend
    was halted and the hidden close stayed live (the account ended flat only because it filled).
    Now, before any resend, the bot asks the broker to cancel it: the cancel reaches the hidden
    order, nothing is sent while the broker still shows nothing (UNKNOWN_OUTCOME_EXIT_NOT_RESENT),
    and once the broker shows it cancelled it is adopted, never sent again, and its stop comes
    back; the price then falls through that stop and the account ends flat."""
    h = two(tmp_path)
    opened(h)
    hidden = {_close_ref()}
    _ghost(h, hidden)
    close(h, behaviour="LOST_ACK_PLACED_RESTING")
    h.halt()
    for _ in range(4):
        h.clock.advance(5)
        h.coord.recover()
    intent = h.coord.intent(_close_ref())
    assert intent.state == IntentState.UNRESOLVED and intent.attempts == 1
    assert "UNKNOWN_OUTCOME_EXIT_NOT_RESENT" in kinds(h) and not stops(h)
    assert [o.status.value for o in h.broker.orders_with_ref(_close_ref())] == ["Cancelled"]
    hidden.clear()
    h.clock.advance(5)
    h.coord.recover()
    assert h.coord.intent(_close_ref()).state == IntentState.CANCELLED
    # Rule R: its end is proven, but the halt keeps the replacement back (nothing is recorded or
    # sent while the halt file exists); the stop is back meanwhile.
    assert "EXIT_FOUND_BEFORE_RESEND" not in kinds(h)
    assert h.coord.intent(_close_ref() + ".R1") is None
    assert "UNKNOWN_OUTCOME_EXIT_NOT_RESENT" not in kinds(h)
    assert [o.remaining for o in stops(h)] == [2]
    _falls(h)
    h.coord.sync()
    assert _held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert "LEDGER_REVERSAL" not in kinds(h) and h.broker.submit_calls == 3  # open, close, stop
    h.coord.close()


def test_a_hidden_close_that_filled_unseen_is_not_resent_beside_a_flat_broker(tmp_path):
    """Review l03b, changed on purpose (review S2, then rule R): the hidden close fills while the
    broker still reports nothing of it; at the decision its cancel is answered not found and the
    broker still shows no trace: under rule R it is held back (never sent again), counted as
    working, so no stop is placed beside it. Once the fill is reported it is adopted and the
    ledger is flat; nothing reversed."""
    h = two(tmp_path)
    opened(h)
    hidden = {_close_ref()}
    _ghost(h, hidden)
    close(h, behaviour="LOST_ACK_PLACED_RESTING")
    h.broker.fill(_close_ref())
    _falls(h)
    h.halt()
    for _ in range(4):
        h.clock.advance(5)
        h.coord.recover()
    intent = h.coord.intent(_close_ref())
    assert intent.state == IntentState.UNRESOLVED
    assert "NO_TRACE_AT_BROKER" not in h.events(_close_ref())
    assert not stops(h) and "UNKNOWN_OUTCOME_EXIT_NOT_RESENT" in kinds(h)
    hidden.clear()
    h.clock.advance(5)
    h.coord.recover()
    assert h.coord.intent(_close_ref()).state == IntentState.FILLED
    assert _held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert "LEDGER_REVERSAL" not in kinds(h) and not _no_stop_reason(h, _close_ref())
    h.coord.close()


def test_a_hidden_close_is_cancelled_before_its_re_price_and_its_stop_comes_back(tmp_path):
    """Review l04, changed on purpose (review S2): the same hidden close, older than the re-price
    age, with no usable quote. Before the fix the resend was refused at the re-price and the
    hidden close stayed live. Now the cancel before any resend comes first and reaches the hidden
    order; once the broker shows it cancelled it is adopted. Rule R, decision 2: its end is
    then proven by the broker and the publisher's close is sent once more under the replacement
    ref, priced from the fresh quote: the idea is flat (before: the stop came back)."""
    h = two(tmp_path)
    opened(h)
    hidden = {_close_ref()}
    _ghost(h, hidden)
    close(h, behaviour="LOST_ACK_PLACED_RESTING")
    h.clock.advance(5)
    h.coord.recover()
    h.broker.set_quote(SYMBOL, None, None)
    h.clock.advance(125)
    h.coord.recover()
    assert h.coord.intent(_close_ref()).state == IntentState.UNRESOLVED
    assert "EXIT_REPRICED" not in h.events(_close_ref())
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    hidden.clear()
    h.clock.advance(5)
    h.coord.recover()
    assert h.coord.intent(_close_ref()).state == IntentState.CANCELLED
    assert h.coord.intent(_close_ref() + ".R1").state == IntentState.FILLED
    assert _held(h) == 0 and h.coord.ledger()[0].quantity == 0 and not stops(h)
    h.coord.close()


def test_a_close_that_was_never_sent_gets_its_stop_back_after_its_resend_is_rejected(tmp_path):
    """Rule, first branch: the process died after the netting cancelled the stop and before the
    request was made (attempts 0, nothing at the broker by construction); the recovered send is
    rejected: the stop comes back, as no attempt can be alive."""
    h = two(tmp_path)
    opened(h)
    ref = h.record_never_sent("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert not stops(h)
    h.broker.script_next_submit("REJECT")
    h.coord.recover()
    assert h.coord.intent(ref).state == IntentState.REJECTED
    assert len(stops(h)) == 1 and stops(h)[0].remaining == 2
    assert _no_stop_reason(h, ref) == []
    h.coord.close()


def test_a_lost_ack_settled_by_the_broker_record_gets_its_stop_back(tmp_path):
    """Rule, second branch: the acknowledgement was lost but the broker's completed orders show
    the close rejected (the attempt's own evidence, adopted): the stop comes back."""
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="LOST_ACK_REJECTED")
    assert h.coord.intent(out.order_ref).state == IntentState.REJECTED
    assert "ADOPTED_FROM_BROKER" in h.events(out.order_ref)
    assert len(stops(h)) == 1
    h.coord.close()


def test_an_operator_settlement_lets_the_stop_back_and_a_ghost_then_cancels_it(tmp_path):
    """The operator declares the hidden close NOT_AT_BROKER. Changed on purpose by the owner's
    decision on the stop after a manual settlement (resend fix, round 2): a settlement alone
    never places a stop, and the broker shows no terminal record of that close, so the stop
    stays away and STOP_WITHHELD_AFTER_SETTLEMENT leaves protection to the operator (before, the
    stop came back on the declaration alone, beside a close that was in fact alive). When the
    close then shows up, the existing contradiction path makes it live again; it fills; the
    account ends flat (review l05)."""
    from tradingbot.execution import settlement as S
    h = two(tmp_path)
    opened(h)
    hidden = {_close_ref()}
    _ghost(h, hidden)
    out = close(h, behaviour="LOST_ACK_PLACED_RESTING")
    h.clock.advance(3)
    r = S.settle_intent(h.coord, request_id="inv-set-7741", order_ref=out.order_ref,
                        outcome="NOT_AT_BROKER",
                        confirmation=cat.settle_phrase(out.order_ref, "NOT_AT_BROKER", None, None),
                        note="invented: nothing under that ref", operator="inv-operator")
    assert r.status == "APPLIED"
    h.coord.sync()
    assert not stops(h) and "STOP_WITHHELD_AFTER_SETTLEMENT" in kinds(h)
    hidden.clear()
    h.clock.advance(5)
    h.coord.sync()
    assert not stops(h) and "SETTLED_INTENT_CONTRADICTED" in kinds(h)
    h.broker.fill(out.order_ref)
    _falls(h)
    h.coord.sync()
    assert _held(h) == 0
    h.coord.close()


def _revive(h: Harness, ref: str, status: str = "Submitted") -> None:
    """Test control: the broker shows an ended order working again (a contradiction)."""
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status=?, updated_at=? WHERE order_ref=? AND "
                  "status IN ('Rejected','Cancelled','Inactive')",
                  (status, h.clock.now().isoformat(), ref))


def test_an_ended_exit_seen_working_again_is_live_and_the_stop_is_cancelled_beside_it(tmp_path):
    """Second line: the close is acknowledged REJECTED (the stop comes back), then the broker
    shows it working. It is live again (WORKING, committed), the stop placed again is cancelled,
    EXIT_SEEN_AFTER_ITS_END opens; once it fills the idea is flat and the record resolves."""
    from tradingbot.execution.coordinator import EXIT_SEEN_AFTER_ITS_END
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="REJECT")
    assert len(stops(h)) == 1
    h.broker.set_quote(SYMBOL, "48.61", "48.63")  # below the close's limit, above the stop
    _revive(h, out.order_ref)
    h.clock.advance(5)
    h.coord.sync()
    assert h.coord.intent(out.order_ref).state == IntentState.WORKING
    assert EXIT_SEEN_AFTER_ITS_END in kinds(h) and not stops(h)
    assert beyond_position(h) <= 0
    assert cat.action_for(EXIT_SEEN_AFTER_ITS_END)[0] == cat.EVIDENCE
    h.broker.fill(out.order_ref)
    _falls(h)
    h.coord.sync()
    assert _held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert EXIT_SEEN_AFTER_ITS_END not in kinds(h)
    h.coord.close()


def test_the_rest_of_a_part_filled_exit_seen_working_again_shrinks_the_stop_to_nothing(tmp_path):
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="REST")
    h.broker.fill(out.order_ref, quantity=1)
    h.coord.sync()
    reject_working(h, out.order_ref)
    h.coord.sync()
    assert [s.remaining for s in stops(h)] == [1]
    _revive(h, out.order_ref, "PartiallyFilled")
    h.clock.advance(5)
    h.coord.sync()
    assert not stops(h) and beyond_position(h) <= 0
    h.coord.close()


# ---------------------------------------------------------------- review round 2: mutants


def test_no_stop_while_another_exit_of_the_idea_is_still_working(tmp_path):
    """Kills M6: two reductions of 1; the second commits the rest (the stop is cancelled for
    both) and is rejected while the first still works: nothing is placed beside the first.
    When the first is rejected too, the stop comes back for 2."""
    h = two(tmp_path)
    opened(h, target=None)
    h.broker.script_next_submit("REST")
    first = h.execute("r1", action("half1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert [s.remaining for s in stops(h)] == [1]
    h.broker.script_next_submit("REJECT")
    second = h.execute("r2", action("half2", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert second.state == IntentState.REJECTED
    assert h.coord.intent(first.order_ref).state == IntentState.WORKING
    assert not stops(h), "a stop beside a working exit"
    idle(h)
    assert not stops(h)
    reject_working(h, first.order_ref)
    h.coord.sync()
    assert [s.remaining for s in stops(h)] == [2]
    h.coord.close()


def test_the_restored_stop_is_capped_by_the_ledger_when_the_broker_reads_lag(tmp_path):
    """Kills M5c: 1 of 2 filled and applied (ledger 1); the broker's position read still says 2
    and its order rows still report 0 filled; then the rest is rejected. The ledger is the
    smallest term: a stop for 1, never 2."""
    h = two(tmp_path)
    opened(h)
    out = close(h, behaviour="REST")
    h.broker.fill(out.order_ref, quantity=1)
    h.coord.sync()
    assert h.coord.ledger()[0].quantity == 1
    reject_working(h, out.order_ref)
    b = h.broker
    real_pos, real_open, real_done = b.positions, b.open_orders, b.completed_orders

    def no_fill(o):
        return o.model_copy(update={"filled_quantity": 0}) if o.order_ref == out.order_ref else o

    b.positions = lambda: [p.model_copy(update={"quantity": 2}) for p in real_pos()]
    b.open_orders = lambda: [no_fill(o) for o in real_open()]
    b.completed_orders = lambda since=None: [no_fill(o) for o in real_done(since)]
    h.coord.sync()
    placed = [e for e in h.coord.store.journal() if e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT"]
    assert [e.detail["quantity"] for e in placed] == [1]
    h.coord.close()


def test_the_marker_written_by_the_netting_itself_is_the_one_that_counts(tmp_path):
    """Kills M2a: the upkeep's cancel of the stop fails (the broker refuses the first cancel),
    so the exit netting cancels it itself; only the netting's marker records that the close owes
    the stop. The close is rejected: the stop comes back."""
    h = two(tmp_path)
    opened(h, target=None)
    h.broker.script_next_cancel("REJECT")  # the upkeep's cancel fails; the netting's succeeds
    out = close(h, behaviour="REJECT")
    assert out.state == IntentState.REJECTED, out
    assert "PROTECTIVE_CANCELLED_FAILED" in h.events()
    assert len(stops(h)) == 1
    h.coord.close()


# ---------------------------------------------------------------- review round 2: the record, the cost


@pytest.mark.parametrize("behaviour", ["REJECT", "LOST_ACK_NOT_PLACED"])
def test_the_target_record_is_true_when_the_stop_does_not_reach_the_broker(tmp_path, behaviour):
    h = two(tmp_path)
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.broker.script_next_submit(behaviour)
    close(h)
    [e] = [e for e in h.coord.store.exceptions(open_only=True)
           if e.kind == PROTECTIVE_TARGET_NOT_REPLACED]
    assert "placed again for" not in e.detail and "Only the stop is sent again" in e.detail
    assert "UNPROTECTED_POSITION" in e.detail and UNPROTECTED_POSITION in kinds(h)
    h.coord.close()


def test_the_target_record_resolves_when_the_idea_is_flat(tmp_path):
    h = two(tmp_path)
    opened(h)
    close(h, behaviour="REJECT")
    assert PROTECTIVE_TARGET_NOT_REPLACED in kinds(h)
    assert close(h, 2).state == IntentState.FILLED
    assert PROTECTIVE_TARGET_NOT_REPLACED not in kinds(h)
    h.coord.close()


def test_a_sync_reads_no_journal_per_exit_of_the_history(tmp_path):
    """Review SHOULD FIX 2: twenty closed ideas; a sync reads the journal once incrementally
    (journal_since), never once per ended exit, and never the whole journal."""
    h = Harness(tmp_path, policy=MockPolicy(quantity=1, quantity_per_add=1,
                                            max_notional_usd=Decimal(1000)))
    for i in range(20):
        h.execute(f"p{i}", open_action(f"open{i}", entry="50.02", stop=STOP, target=TARGET))
        h.broker.script_next_submit("REJECT")
        h.execute(f"c{i}", action(f"close{i}", Action.CLOSE, idea=f"p{i}:open{i}"))
        h.execute(f"d{i}", action(f"closeb{i}", Action.CLOSE, idea=f"p{i}:open{i}"))
    assert all(p.quantity == 0 for p in h.coord.ledger())
    calls = {"journal": 0, "since": 0}
    real_journal, real_since = h.coord.store.journal, h.coord.store.journal_since

    def journal(order_ref=None):
        calls["journal"] += 1
        return real_journal(order_ref)

    def since(seq, events):
        calls["since"] += 1
        return real_since(seq, events)

    h.coord.store.journal, h.coord.store.journal_since = journal, since
    h.coord.sync()
    assert calls["journal"] == 0 and calls["since"] >= 1
    h.restart()  # a new process rebuilds the marks from the journal once, by seq
    assert h.coord.sync() is True
    h.coord.close()
