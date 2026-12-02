"""The give-back of an exit's declared remainder is gated on the broker's confirmed position.

An exit is settled FILLED by the operator; later the broker shows the order over with FEWER
executions than declared. Before this change the declared rest was dropped at once and the shares
came back to the ledger: when the operator was right and the broker's execution list was merely
incomplete, the ledger then held a share the broker did not (the independent review of e26e2c6,
case 5: ledger 1, broker 0). Now (the lead's decision, the owner's DECIDED 78 point 2) they come
back only when the broker's position in the contract, confirmed over the reconciliation window,
holds them; when it agrees with the declaration the rest stays counted (KEPT) and a blocking record
says so; when it is unconfirmed, or agrees with neither, the rest stays counted, the contract is
blocked and the record says why. Every state is run with a restart before and after the step that
matters, and after every cycle no protective order of the bot's works for more than the broker
holds without an open blocking record that names it. Invented sequences, the simulated broker, an
invented ticker; nothing imports the broker SDK."""

# Correction 2 (the review of 602dfc3): an order of unknown outcome counts only as possibly filled
# when shares come back, never as filled, in the gate and in the operator's correction; a short
# idea goes through every state; and after every cycle the contract's ledger holds no share the
# broker does not without an open blocking record that names the difference. (A comment, not the
# docstring: every string literal of the test modules is an invented post of the decision corpus,
# tests/_decision_corpus.py, and a longer docstring reads as more clauses than a post may carry.)

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import INSTRUMENT, SYMBOL, Harness, action, open_action
from test_declared_fill_counted_once import (
    NOTE,
    OP,
    P1,
    THIRD,
    XREF,
    Unseen,
    bot_stop,
    broker_of,
    declare,
    ledger_of,
    own_execs,
    unseen_exit,
    unseen_harness,
)
from test_declared_fill_counted_once import cyc as one_cycle

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import (
    WORKING_STATUSES,
    BrokerError,
    OrderIntent,
    OrderSide,
    OrderType,
)
from tradingbot.execution.coordinator import order_ref_for
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import PROTECTIVE_ROLES, UNRESOLVED_STATES
from tradingbot.models import Action, MockPolicy, PositionSide

WORKING = {s.value for s in WORKING_STATUSES}
HAND = "MANUAL-inv-kestrel-1"
SHORT = PositionSide.SHORT


def hand_sell(h, quantity: int, ref: str = HAND, side: OrderSide = OrderSide.SELL) -> None:
    """Another client sells (or buys) by hand at the broker (a ref that is not the bot's)."""
    h.broker.submit(OrderIntent(order_ref=ref, contract=h.broker.resolve(INSTRUMENT),
                                side=side, quantity=quantity, order_type=OrderType.MKT))


class HiddenHand(Unseen):
    """``Unseen`` that also leaves another client's executions out of the executions read (at
    the broker a client sees only its own), so a hand sale shows only in the position."""

    def install(self):
        super().install()
        b = self.h.broker
        ex = b.executions
        b.executions = lambda since=None: [f for f in ex(since)
                                           if not f.order_ref.startswith("MANUAL")]


def exit_unseen_by(h, cls, kind, fraction=None, side=PositionSide.LONG):
    """``unseen_exit`` with another control class (and the idea's side)."""
    v = cls(h, XREF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    assert h.execute("c1", action("x1", kind, idea=P1, fraction=fraction, side=side)
                     ).order_ref == XREF
    cyc(h)
    assert h.coord.intent(XREF).state in UNRESOLVED_STATES
    return v


def open_records(h, kind: str) -> list:
    return [e for e in h.coord.store.exceptions(open_only=True) if e.kind == kind]


def declared_row(h, ref: str = XREF) -> dict:
    [d] = [r for r in h.coord.store.fills(ref) if r["declared_quantity"] is not None]
    return d


def blocking_records(h) -> list:
    return [e for e in h.coord.store.exceptions(open_only=True)
            if e.kind in C.INSTRUMENT_BLOCKING_KINDS
            and not (e.kind == C.SETTLEMENT_DIFFERS_FROM_BROKER
                     and not e.detail.startswith(C.QUANTITY_DIFFERS))]


def assert_protection_bounded(h) -> None:
    """No protective order of the bot's works for more than the broker holds (its true position
    on the order's covering side: a sell covers a long, a buy a short) unless an open blocking
    record names that order."""
    broker = broker_of(h)
    rows = {r.order_ref: r for r in h.coord.store.orders()}
    records = blocking_records(h)
    for o in SimBroker.all_orders(h.broker):
        row = rows.get(o.order_ref)
        held = max(broker if o.side == OrderSide.SELL else -broker, 0)
        if row is None or row.role not in PROTECTIVE_ROLES or o.status.value not in WORKING \
                or o.status.value == "PendingCancel" or o.remaining <= held:
            continue
        assert any(e.order_ref == o.order_ref or o.order_ref in e.detail for e in records), (
            o.order_ref, o.remaining, held, [(e.kind, e.order_ref) for e in records])


def contract_ledger(h) -> int:
    """The ledger's signed position in the contract, every idea in it."""
    return sum((1 if p.position_side == PositionSide.LONG else -1) * p.quantity
               for p in h.coord.store.positions() if p.quantity > 0 and p.symbol == SYMBOL)


def assert_ledger_bounded(h) -> None:
    """Correction 2: the contract's ledger holds no share, on its side, that the broker does not
    (its true position), unless an open blocking record names the difference: it states the
    broker's position (the held declaration's record, the protection check's
    BROKER_POSITION_DIFFERS, an earlier version's record). A record that says the position
    agrees with the ledger (SETTLEMENT_DIFFERS_FROM_BROKER) never names it. Shares the bot's own
    orders of unknown outcome have truly executed unseen are the operator's to settle: they
    count as executed here."""
    st = h.coord.store
    ledger, broker = contract_ledger(h), broker_of(h)
    execs = SimBroker.executions(h.broker)
    for i in st.intents(UNRESOLVED_STATES):
        unseen = sum(f.quantity for f in execs if f.order_ref == i.order_ref) \
            - st.filled_quantity(i.order_ref)
        ledger += (1 if i.side == OrderSide.BUY.value else -1) * unseen
    side = 1 if ledger > 0 else -1
    if side * ledger <= max(side * broker, 0):
        return
    named = [e for e in blocking_records(h) if e.kind != C.SETTLEMENT_DIFFERS_FROM_BROKER
             and (f"position in the contract ({broker}" in e.detail
                  or f"broker holds {broker} " in e.detail)]
    assert named, (ledger, broker, [(e.kind, e.detail) for e in blocking_records(h)])


def cyc(h, n: int = 1) -> None:
    """One cycle of the shared tests, then both checks (every cycle of every test here)."""
    for _ in range(n):
        one_cycle(h)
        assert_protection_bounded(h)
        assert_ledger_bounded(h)


def cycles(h, n: int, restart_at: int | None = None, v=None) -> None:
    for k in range(n):
        if restart_at == k:
            v.restart()
        cyc(h)


# ------------------------------------------------------------------ the position agrees: KEPT


@pytest.mark.parametrize("restart", [None, "before", "after"])
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_case5_the_declaration_the_broker_position_confirms_is_kept(tmp_path, restart, bounded):
    # The review's case 5: a close of 2 settled FILLED 2; both executed at the broker (it holds
    # 0); the broker then shows the order over and ONE execution. The rest is not given back:
    # the confirmed position agrees with the declaration. Before: the ledger went to 1 while the
    # broker held 0 (e26e2c6), or a false LEDGER_REVERSAL opened (main).
    h = unseen_harness(tmp_path, 2, bounded)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    cycles(h, 1)
    assert ledger_of(h) == 0 == broker_of(h)
    if restart == "before":  # the window starts again: the decision waits for it
        v.restart()
    v.rows, v.shown = False, {first.exec_id}
    cycles(h, 1)
    if restart == "before":
        assert declared_row(h)["declared_state"] == "PARTIAL"
        [held] = open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
        assert "being confirmed over the reconciliation window" in held.detail
        assert C.DECLARED_FILL_HELD in h.events(XREF)
        cycles(h, 3)
    d = declared_row(h)
    assert (d["quantity"], d["declared_quantity"], d["declared_state"]) == (1, 2, "KEPT")
    assert ledger_of(h) == 0 == broker_of(h) and bot_stop(h) == 0  # no stop for a share not held
    [e] = open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
    assert e.detail.startswith(C.QUANTITY_DIFFERS)
    assert "operator declared 2" in e.detail and "show 1" in e.detail and "order over" in e.detail
    assert "agrees with the declaration" in e.detail
    assert C.SETTLEMENT_DIFFERS_FROM_BROKER in {e.kind for e in blocking_records(h)}
    assert not open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    assert h.events(XREF).count(C.DECLARED_FILL_KEPT) == 1
    cycles(h, 3, restart_at=1 if restart == "after" else None, v=v)
    assert declared_row(h)["declared_state"] == "KEPT" and ledger_of(h) == 0
    assert h.events(XREF).count(C.DECLARED_FILL_KEPT) == 1  # decided once, a restart included
    # The execution the broker had not shown arrives: it replaces the kept rest, never moves it.
    v.execs = True
    cycles(h, 2)
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"]) == (0, "REPLACED")
    pos = h.coord.store.position(P1)
    assert (pos.quantity, pos.status) == (0, "CLOSED") and broker_of(h) == 0
    assert "LEDGER_REVERSAL" not in h.events()
    assert not open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)  # the difference is gone
    assert h.coord.store.filled_quantity(XREF) == 2
    h.coord.close()


@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_case5_as_a_reduce_the_stop_never_exceeds_the_broker(tmp_path, bounded):
    # The same with a reduce of 2 out of 4 (the stop works beside it): the ledger keeps 2 = the
    # broker, and the stop covers 2 at every cycle (e26e2c6: ledger 3, broker 2).
    h = unseen_harness(tmp_path, 4, bounded)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    cycles(h, 2)
    v.rows, v.shown = False, {first.exec_id}
    for _ in range(5):
        cyc(h)
        assert_protection_bounded(h)
        assert ledger_of(h) == 2 == broker_of(h) and bot_stop(h) <= broker_of(h)
    assert bot_stop(h) == 2 and declared_row(h)["declared_state"] == "KEPT"
    h.coord.close()


# ------------------------------------------------------------- the position holds them: GIVE_BACK


def lagging_declaration(h, q: int, price, shows: int = 0) -> None:
    """The operator declares while the broker's position read lags (it shows ``shows``: the
    shares he thought sold already gone): the settlement's own position check passes on it."""
    b = h.broker
    real = b.positions

    def lagging():
        out = []
        for p in real():
            if p.contract.symbol != INSTRUMENT.symbol:
                out.append(p)
            elif shows:
                out.append(p.model_copy(update={"quantity": shows}))
        return out

    b.positions = lagging
    try:
        declare(h, q, price)
    finally:
        b.positions = real


@pytest.mark.parametrize("restart", [None, "before", "after"])
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_the_rest_comes_back_only_once_the_confirmed_position_holds_it(tmp_path, restart,
                                                                        bounded):
    # A close of 2: ONE executed and the order was then cancelled at the broker (it holds 1);
    # the operator declared 2 on a lagging position read. The order is shown over with one
    # execution: the rest stays counted until the broker's position (1) is confirmed over the
    # window, then the share comes back (ledger 1 = broker 1) and QUANTITY_DIFFERS says why.
    h = unseen_harness(tmp_path, 2, bounded)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    [first] = own_execs(h)
    cycles(h, 2)
    lagging_declaration(h, 2, first.price)
    assert ledger_of(h) == 0 and broker_of(h) == 1
    SimBroker.cancel(h.broker, XREF)  # the rest of the order ends at the broker
    cycles(h, 1)
    if restart == "before":
        v.restart()
    v.rows, v.execs = False, True
    cycles(h, 1)
    assert ledger_of(h) == 0, "never given back on an unconfirmed position"
    assert declared_row(h)["declared_state"] == "PARTIAL"
    [held] = open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    assert "being confirmed over the reconciliation window" in held.detail
    assert "come back if it holds 1" in held.detail
    if restart == "before":
        cycles(h, 1)
        v.restart()  # the window starts again at each restart
        cycles(h, 1)
        assert ledger_of(h) == 0
    cycles(h, 3)
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"]) == (0, "REPLACED")
    assert ledger_of(h) == 1 == broker_of(h)
    [e] = open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
    assert e.detail.startswith(C.QUANTITY_DIFFERS) and "they count again" in e.detail
    assert not open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    replaced = [x.detail for x in h.coord.store.journal(XREF) if x.event == "DECLARED_FILL_REPLACED"]
    assert replaced == [replaced[0]] and replaced[0]["given_back"] == 1
    cycles(h, 4, restart_at=1 if restart == "after" else None, v=v)
    assert ledger_of(h) == 1 == broker_of(h)  # given back once, a restart included
    assert bot_stop(h) <= 1
    assert h.coord.store.filled_quantity(XREF) == 1
    h.coord.close()


# ------------------------------------------------- the position agrees with neither: held, blocked


@pytest.mark.parametrize("restart", [None, "before", "after"])
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_a_position_agreeing_with_neither_keeps_the_rest_and_names_the_oversized_stop(
        tmp_path, restart, bounded):
    # 4 held, a reduce of 2 settled FILLED 2 (both executed); then another client sells 1 by hand
    # (its execution not visible to the bot) and the broker shows the order over with one
    # execution. The broker holds 1: neither the ledger with the declaration (2) nor with the rest
    # given back (3). The rest stays counted and blocks; the bot's stop (2) works for more than
    # the broker holds: left working with UNPROTECTED_POSITION and named in the record until the
    # lower position is confirmed, then resized to 1.
    h = unseen_harness(tmp_path, 4, bounded)
    v = exit_unseen_by(h, HiddenHand, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    cycles(h, 2)
    assert ledger_of(h) == 2 == broker_of(h) and bot_stop(h) == 2
    hand_sell(h, 1)
    v.rows, v.shown = False, {first.exec_id}
    if restart == "before":
        v.restart()
    cycles(h, 1)
    assert broker_of(h) == 1 and ledger_of(h) == 2 and bot_stop(h) == 2
    [held] = open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    stop_ref = h.coord.store.position(P1).stop_ref
    assert f"stop {stop_ref} for 2" in held.detail  # the record names the oversized stop
    assert any(e.order_ref == stop_ref for e in open_records(h, C.UNPROTECTED_POSITION))
    cycles(h, 4, restart_at=1 if restart == "after" else None, v=v)
    assert bot_stop(h) == 1 == broker_of(h)  # resized once the lower position is confirmed
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"]) == (1, "PARTIAL") and ledger_of(h) == 2
    [held] = open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    assert "agrees neither with the ledger with the declaration (2) nor with the shares given " \
           "back (3)" in held.detail and f"stop {stop_ref}" not in held.detail
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED in {e.kind for e in blocking_records(h)}
    assert not open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
    held_rows = [x.detail for x in h.coord.store.journal(XREF) if x.event == C.DECLARED_FILL_HELD]
    assert 2 <= len(held_rows) <= 4  # once per change of the text, not once per cycle
    # The missing execution arrives: it replaces the rest; the hand sale is the operator's to
    # attribute.
    v.execs = True
    cycles(h, 2)
    assert declared_row(h)["declared_state"] == "REPLACED" and ledger_of(h) == 2
    assert not open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED)
    h.coord.close()


def test_an_unconfirmed_position_never_decides_across_restarts(tmp_path):
    # A restart before every third read: the window never completes, the rest stays counted.
    h = unseen_harness(tmp_path, 2)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    v.restart()
    v.rows, v.shown = False, {first.exec_id}
    for _ in range(4):
        cycles(h, 2)
        v.restart()
        assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 0
    assert C.DECLARED_FILL_KEPT not in h.events(XREF)
    h.coord.close()


# --------------------------------------------------- a protective order enlarged by hand, each state


@pytest.mark.parametrize("state", ["KEPT", "GIVE_BACK"])
def test_a_stop_working_for_more_than_the_confirmed_position_is_resized(tmp_path, state):
    # Once the position is confirmed and the gate has decided, the ledger equals the broker's
    # position: a stop of the bot's working for more (enlarged at the broker by hand here) is
    # resized in the same sync's protection check.
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    if state == "KEPT":
        SimBroker.fill(h.broker, XREF, quantity=1)
    first = own_execs(h)[0]
    cycles(h, 2)
    if state == "KEPT":
        declare(h, 2, first.price)
    else:
        lagging_declaration(h, 2, first.price, shows=2)
        SimBroker.cancel(h.broker, XREF)
    cycles(h, 2)
    stop_ref = h.coord.store.position(P1).stop_ref
    SimBroker.modify(h.broker, stop_ref, quantity=4)  # by hand: more than the broker holds
    v.rows, v.shown = False, {first.exec_id}
    for _ in range(4):
        cyc(h)
        assert_protection_bounded(h)
    want = 2 if state == "KEPT" else 3
    assert ledger_of(h) == want == broker_of(h) and bot_stop(h) == want
    assert "PROTECTIVE_RESIZED" in h.events()
    h.coord.close()


# ---------------------------------------- other orders of unknown outcome: cannot tell, held


def test_beside_another_exit_of_unknown_outcome_the_position_cannot_decide(tmp_path):
    # Two ideas in one contract. The second idea's reduce of 1 is of unknown outcome (rests
    # unseen): it could move the broker's position by -1, so a position of 2 fits both the
    # declaration kept (2) and the rest given back (3, less 1). Held and blocked.
    h = Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)))
    assert h.execute("p1", open_action(entry="50.02", stop="47.29", target=None)
                     ).filled_quantity == 2
    assert h.execute("p2", open_action(entry="50.02", stop="47.29", target=None)
                     ).filled_quantity == 2
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    cycles(h, 2)
    yref = order_ref_for("c2", 1, "y1")
    Unseen(h, yref)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c2", action("y1", Action.REDUCE, idea="p2:open", fraction="0.5"))
    cyc(h)
    assert h.coord.intent(yref).state in UNRESOLVED_STATES
    v.rows, v.shown = False, {first.exec_id}
    cycles(h, 4)
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 0
    [held] = [e for e in open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED) if e.order_ref == XREF]
    assert "cannot tell" in held.detail and "-1 to +0" in held.detail
    h.coord.close()


def test_an_entrys_rest_still_goes_at_once_the_ledger_never_above_the_broker(tmp_path):
    # The mirror case: an entry settled FILLED 4 whose order is shown over with 2 executions.
    # Its rest goes at once (the ledger falls to the broker's executions, never above the
    # broker): no gate, as before.
    from test_operator_settlement import _declared, _late
    h = Harness(tmp_path)
    ref = _declared(h, quantity=4)
    _late(h, ref, (2, "50.02"), done=2)
    h.coord.sync()
    assert h.coord.store.position("p1:open").quantity == 2
    assert declared_row(h, ref)["declared_state"] == "REPLACED"
    h.coord.close()


def test_a_crash_inside_the_step_leaves_the_row_as_it_was_and_the_next_sync_redoes_it(
        tmp_path, monkeypatch):
    # The review's crash window: REPLACED written, QUANTITY_DIFFERS not yet. Now one
    # transaction: a fault while the record is written leaves the row as it was; after a
    # restart the next sync writes the row and its record together.
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = unseen_harness(tmp_path, 2)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    [first] = own_execs(h)
    cycles(h, 2)
    lagging_declaration(h, 2, first.price)
    SimBroker.cancel(h.broker, XREF)
    store_cls = type(h.coord.store)
    real = store_cls.raise_exception

    def crash(self, at, kind, detail, **kw):
        if kind == C.SETTLEMENT_DIFFERS_FROM_BROKER:
            raise SimulatedCrash("invented: the process dies writing the record")
        return real(self, at, kind, detail, **kw)

    monkeypatch.setattr(store_cls, "raise_exception", crash)
    v.rows, v.execs = False, True
    with pytest.raises(SimulatedCrash):
        for _ in range(6):
            cyc(h)
    assert C.DECLARED_FILL_HELD in h.events(XREF)  # it was held first, then the crash
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 0
    assert "DECLARED_FILL_REPLACED" not in h.events(XREF)
    monkeypatch.setattr(store_cls, "raise_exception", real)
    v.restart()
    cycles(h, 4)
    assert declared_row(h)["declared_state"] == "REPLACED" and ledger_of(h) == 1
    [e] = open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
    assert e.detail.startswith(C.QUANTITY_DIFFERS)
    h.coord.close()


def test_a_kept_declaration_may_be_corrected_once_against_the_broker_position(tmp_path):
    # KEPT is correctable like PARTIAL; a correction the broker's position contradicts (giving
    # the rest back while the broker holds 0) is refused.
    from tradingbot.execution import operator_catalog as cat
    from tradingbot.execution import settlement as S
    h = unseen_harness(tmp_path, 2)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    declare(h, 2, first.price)
    v.rows, v.shown = False, {first.exec_id}
    cycles(h, 4)
    assert declared_row(h)["declared_state"] == "KEPT"
    res = S.settle_intent(h.coord, request_id="inv-rq-kept-fix", order_ref=XREF, outcome="FILLED",
                          quantity=1, avg_price=str(first.price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", 1, str(first.price)),
                          note="invented: checked every client at the wren desk",
                          operator="inv-op-wren")
    assert res.status == "REFUSED" and any(r.startswith("BROKER_POSITION_CONTRADICTS")
                                           for r in res.reasons)
    assert declared_row(h)["declared_state"] == "KEPT" and ledger_of(h) == 0
    h.coord.close()


def test_broker_unreadable_never_gives_back(tmp_path):
    # A failed read restarts the window (it is never a quantity).
    h = unseen_harness(tmp_path, 2)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    [first] = own_execs(h)
    cycles(h, 2)
    lagging_declaration(h, 2, first.price)
    SimBroker.cancel(h.broker, XREF)
    v.rows, v.execs = False, True
    real = h.broker.positions
    for k in range(8):
        if k % 2:
            h.broker.positions = lambda: (_ for _ in ()).throw(BrokerError("invented: no read"))
        try:
            cyc(h)
        except C.BrokerUnreadable:
            pass
        h.broker.positions = real
        assert ledger_of(h) == 0 and declared_row(h)["declared_state"] == "PARTIAL"
    cycles(h, 4)  # reads again: confirmed, given back
    assert ledger_of(h) == 1 == broker_of(h)
    h.coord.close()


# ------------------ correction 2: an order of unknown outcome never decides a give-back


class Controls:
    """Several ``Unseen`` controls restarted together (each reinstalled on the new broker)."""

    def __init__(self, *controls):
        self.controls = controls

    def restart(self):
        self.controls[0].restart()
        for other in self.controls[1:]:
            other.install()


def held_record(h):
    [e] = [e for e in open_records(h, C.OPERATOR_SETTLEMENT_UNVERIFIED) if e.order_ref == XREF]
    return e


def two_ideas_band(tmp_path, side=PositionSide.LONG):
    """The review of 602dfc3, section 8 item 1 (mirrored for a short idea): two ideas of 3 in one
    contract. p1's exit of 3 is sent, its acknowledgement lost; 2 of it execute unseen and the
    rest ends at the broker; the operator declares 3 (on a lagging position read, which the
    settlement's own check passes). Then p2's exit of 1 rests unseen: an order of unknown outcome
    that never fills unless a test fills it. The broker holds 4 (on the ideas' side), the
    ledger 3."""
    sign = 1 if side == PositionSide.LONG else -1
    h = Harness(tmp_path, policy=MockPolicy(quantity=3, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)),
                **({} if sign > 0 else {"risk_families": ((SYMBOL, "STK", "1"),)}))
    for idea in ("p1", "p2"):
        out = h.execute(idea, open_action(entry="50.02" if sign > 0 else "49.98",
                                          stop="47.29" if sign > 0 else "52.63", target=None,
                                          side=side))
        assert out.filled_quantity == 3
    v = exit_unseen_by(h, Unseen, Action.CLOSE, side=side)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cycles(h, 2)
    lagging_declaration(h, 3, first.price, shows=3 * sign)
    SimBroker.cancel(h.broker, XREF)  # the rest of p1's exit ends at the broker
    yref = order_ref_for("c2", 1, "y1")
    w = Unseen(h, yref)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c2", action("y1", Action.REDUCE, idea="p2:open", fraction=THIRD, side=side))
    cycles(h, 1)
    assert h.coord.intent(yref).state in UNRESOLVED_STATES
    assert (contract_ledger(h), broker_of(h)) == (3 * sign, 4 * sign)
    return h, v, w, yref, first


def assert_held_beside_another_order(h, band: str) -> None:
    """Held (AMBIGUOUS): the declared rest of 2 still counts. The broker's position holds the
    rest given back only if p2's order filled, so nothing comes back."""
    d = declared_row(h)
    assert (d["quantity"], d["declared_quantity"], d["declared_state"]) == (2, 3, "PARTIAL")
    assert ledger_of(h) == 0, "never given back on another order's possible fill"
    detail = held_record(h).detail
    assert "only if another order of unknown outcome in the contract has filled" in detail
    assert band in detail and "may be without a stop" in detail  # the broker holds one more
    assert "DECLARED_FILL_REPLACED" not in h.events(XREF)


@pytest.mark.parametrize("restart", [None, "before", "after"])
@pytest.mark.parametrize("other", ["never_fills", "then_fills", "then_ends_unfilled"])
def test_another_orders_possible_fill_never_gives_back_what_the_broker_does_not_hold(
        tmp_path, other, restart):
    # The review of 602dfc3, section 8 item 1. p1's close of 3 truly sold 2; the operator
    # declared 3; the broker shows the order over with ONE execution: the declared rest is 2. The
    # broker holds 4; the ledger 3 with the declaration, 5 with the rest given back. Only p2's
    # sell of 1 having filled would make 4 fit the give-back, and it never filled: 602dfc3 gave
    # back 2 and left the ledger at 5 against a broker at 4 for good. Now that sell counts only
    # as possibly filled: held (AMBIGUOUS), the declaration still counts and the contract stays
    # blocked. When the sell then fills, or ends unfilled, the position agrees with neither (the
    # true rest, 1, would be a partial give-back, which is not built): still held, the ledger
    # below the broker, never above.
    h, v, w, yref, first = two_ideas_band(tmp_path)
    both = Controls(v, w)
    if restart == "before":
        both.restart()
    v.rows, v.shown = False, {first.exec_id}
    cycles(h, 1)
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 0
    if restart == "before":  # the window starts again at each restart: the decision waits
        assert "being confirmed over the reconciliation window" in held_record(h).detail
        cycles(h, 1)
        both.restart()
        cycles(h, 1)
        assert ledger_of(h) == 0
    cycles(h, 3)
    assert_held_beside_another_order(h, "(-1 to +0)")
    assert (contract_ledger(h), broker_of(h)) == (3, 4)
    cycles(h, 4, restart_at=1 if restart == "after" else None, v=both)
    assert_held_beside_another_order(h, "(-1 to +0)")
    if other == "then_fills":
        SimBroker.fill(h.broker, yref, quantity=1)
        w.rows, w.execs = False, True
    elif other == "then_ends_unfilled":
        SimBroker.cancel(h.broker, yref)
        w.rows = False
    if restart == "before":
        both.restart()
    cycles(h, 5, restart_at=1 if restart == "after" else None, v=both)
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"], ledger_of(h)) == (2, "PARTIAL", 0)
    assert "DECLARED_FILL_REPLACED" not in h.events(XREF)
    if other == "never_fills":
        assert_held_beside_another_order(h, "(-1 to +0)")
        assert (contract_ledger(h), broker_of(h)) == (3, 4)
    else:
        sold = 1 if other == "then_fills" else 0
        assert h.coord.intent(yref).state not in UNRESOLVED_STATES
        assert (contract_ledger(h), broker_of(h)) == (3 - sold, 4 - sold)  # below, never above
        detail = held_record(h).detail
        assert (f"agrees neither with the ledger with the declaration ({3 - sold}) nor with the "
                f"shares given back ({5 - sold})") in detail and "may be without a stop" in detail
    h.coord.close()


@pytest.mark.parametrize("restart", [None, "before", "after"])
@pytest.mark.parametrize("state", ["KEPT", "GIVE_BACK", "NEITHER", "AMBIGUOUS"])
def test_a_short_idea_goes_through_every_state_of_the_gate(tmp_path, state, restart):
    # The review of 602dfc3, section 8 item 2: a SHORT idea, its exit a BUY. The ledger's net
    # position is negative and the rest given back makes it more negative. Every state, its
    # numbers signed, with a restart before the deciding step (the window starts again: the
    # gate passes through UNCONFIRMED) and after it. KEPT: a close of 2, both bought back.
    # GIVE_BACK: one bought back, the rest ended at the broker, declared 2 on a lagging read.
    # NEITHER: a reduce of 2 of 4, both bought back, then another client buys 1 back by hand.
    # AMBIGUOUS: the band case mirrored (p2's buy of 1 of unknown outcome).
    kept, given, held = {"KEPT": (0, -1, 0), "GIVE_BACK": (0, -1, -1),
                         "NEITHER": (-2, -3, -1), "AMBIGUOUS": (-3, -5, -4)}[state]
    if state == "AMBIGUOUS":
        h, ctl, w, _yref, first = two_ideas_band(tmp_path, SHORT)
        rs = Controls(ctl, w)
    else:
        shares = 4 if state == "NEITHER" else 2
        h = Harness(tmp_path, policy=MockPolicy(quantity=shares, quantity_per_add=2,
                                                max_notional_usd=Decimal(1000)),
                    risk_families=((SYMBOL, "STK", "1"),))
        assert h.execute("p1", open_action(entry="49.98", stop="52.63", target=None,
                                           side=SHORT)).filled_quantity == shares
        ctl = rs = (exit_unseen_by(h, HiddenHand, Action.REDUCE, "0.5", side=SHORT)
                    if state == "NEITHER" else exit_unseen_by(h, Unseen, Action.CLOSE,
                                                              side=SHORT))
        SimBroker.fill(h.broker, XREF, quantity=1)
        if state != "GIVE_BACK":
            SimBroker.fill(h.broker, XREF, quantity=1)
        first = own_execs(h)[0]
        cycles(h, 2)
        if state == "GIVE_BACK":
            lagging_declaration(h, 2, first.price)  # the read lags: it shows the short gone
            SimBroker.cancel(h.broker, XREF)
        else:
            declare(h, 2, first.price)
        cycles(h, 2)
        if state == "NEITHER":
            hand_sell(h, 1, side=OrderSide.BUY)  # another client buys 1 back, unseen by the bot
    if restart == "before":
        rs.restart()
    ctl.rows, ctl.shown = False, {first.exec_id}
    cycles(h, 1)
    if restart == "before":
        [unconfirmed] = [x.detail for x in h.coord.store.journal(XREF)
                         if x.event == C.DECLARED_FILL_HELD]
        assert unconfirmed["verdict"] == "UNCONFIRMED"
        assert (f"the shares come back if it holds {given}, they stay counted if it holds "
                f"{kept}") in held_record(h).detail
        cycles(h, 1)
        rs.restart()
        cycles(h, 1)
        assert declared_row(h)["declared_state"] == "PARTIAL"
    cycles(h, 3)
    gate_rows = [x.detail for x in h.coord.store.journal(XREF)
                 if x.event in (C.DECLARED_FILL_HELD, C.DECLARED_FILL_KEPT)]
    assert gate_rows or state == "GIVE_BACK"  # decided at once when the window had run
    assert {(r["ledger_with_declaration"], r["ledger_given_back"], r["broker_held"])
            for r in gate_rows} <= {(kept, given, held)}  # the gate's numbers, signed
    for k in range(2):
        d = declared_row(h)
        if state == "KEPT":
            assert (d["quantity"], d["declared_quantity"], d["declared_state"]) == (1, 2, "KEPT")
            assert ledger_of(h) == 0 == broker_of(h) and bot_stop(h) == 0
            [e] = open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
            assert "agrees with the declaration" in e.detail and "contract (0, the same" in e.detail
        elif state == "GIVE_BACK":
            assert (d["quantity"], d["declared_state"]) == (0, "REPLACED")
            assert ledger_of(h) == 1 and contract_ledger(h) == -1 == broker_of(h)
            assert bot_stop(h) <= 1
            [e] = open_records(h, C.SETTLEMENT_DIFFERS_FROM_BROKER)
            assert "contract (-1, the same" in e.detail and "they count again" in e.detail
            assert "or another difference in the contract" in e.detail
        elif state == "NEITHER":
            assert (d["quantity"], d["declared_state"]) == (1, "PARTIAL") and ledger_of(h) == 2
            detail = held_record(h).detail
            assert ("agrees neither with the ledger with the declaration (-2) nor with the shares "
                    "given back (-3)") in detail
            assert "may be without a stop" not in detail  # the broker holds less, not more
            assert bot_stop(h) == 1 == -broker_of(h)  # resized once the position is confirmed
        else:
            assert_held_beside_another_order(h, "(+0 to +1)")
            assert (contract_ledger(h), broker_of(h)) == (-3, -4)
        if k == 0:  # the same after more cycles, a restart included
            cycles(h, 4, restart_at=1 if restart == "after" else None, v=rs)
    assert h.events(XREF).count(C.DECLARED_FILL_KEPT) == (state == "KEPT")
    assert h.events(XREF).count("DECLARED_FILL_REPLACED") == (state == "GIVE_BACK")
    h.coord.close()


def correct(h, total: int, price, rid: str):
    return S.settle_intent(h.coord, request_id=rid, order_ref=XREF, outcome="FILLED",
                           quantity=total, avg_price=str(price),
                           confirmation=cat.settle_phrase(XREF, "FILLED", total, str(price)),
                           note=NOTE, operator=OP)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("side", [PositionSide.LONG, SHORT], ids=["long", "short"])
def test_a_correction_giving_shares_back_needs_the_broker_to_hold_them_without_another_order(
        tmp_path, side, restart):
    # The same hole in the operator's correction (the review of 602dfc3, section 7): it gave
    # declared shares back on one position read plus the allowance for other orders of unknown
    # outcome. In the band case, a total of 1 (the execution shown) gives 2 back: the ledger
    # would be 5 against a broker at 4 (on the ideas' side), the fit resting on p2's order
    # having filled. Refused, naming that order; the true total, 2, gives 1 back, which the
    # broker's position holds: accepted, the ledger then equal to the broker.
    sign = 1 if side == PositionSide.LONG else -1
    h, v, w, yref, first = two_ideas_band(tmp_path, side)
    both = Controls(v, w)
    both.restart()  # the window starts again: the gate does not decide before the correction
    v.rows, v.shown = False, {first.exec_id}
    cycles(h, 1)  # the order shown over: the rest held while the position is being confirmed
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 0
    assert "being confirmed over the reconciliation window" in held_record(h).detail
    if restart:
        both.restart()
    res = correct(h, 1, first.price, "inv-rq-band-1")
    assert res.status == "REFUSED" and res.reasons == [
        (f"BROKER_POSITION_HOLDS_IT_ONLY_IF_FILLED:{yref}:follower_after={5 * sign},"
         f"broker={4 * sign}")]
    assert ledger_of(h) == 0 and declared_row(h)["declared_quantity"] == 3
    res = correct(h, 2, first.price, "inv-rq-band-2")
    assert res.status == "APPLIED", res.reasons
    assert ledger_of(h) == 1 and contract_ledger(h) == 4 * sign == broker_of(h)
    cycles(h, 4)
    assert ledger_of(h) == 1 and contract_ledger(h) == 4 * sign == broker_of(h)
    h.coord.close()
