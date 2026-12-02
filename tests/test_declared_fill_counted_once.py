"""A fill the operator declares and the broker later reports is ONE fill.

An exit fills while the broker hides it; the operator settles it FILLED; later the broker reports that
same fill. Before this change the ledger was reduced a second time (3 held, a reduce of 1: 3, 2, 0
while the broker held 2; the stop cancelled; no record), and for a close a false LEDGER_REVERSAL
opened. The declaration and the report are one fill, whichever arrives first, across a restart, for a
reduce, a close and an entry, in the default and the bounded exit mode. Invented sequences, the
simulated broker, an invented ticker; nothing imports the broker SDK."""

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import SYMBOL, Harness, action, open_action

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import WORKING_STATUSES, BrokerError
from tradingbot.execution.coordinator import order_ref_for
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import UNRESOLVED_STATES
from tradingbot.models import Action, MockPolicy

WORKING = {s.value for s in WORKING_STATUSES}
THIRD = "0.33333333333333333333333333333333"
NOTE = "invented: checked every client at the alder desk"
OP = "inv-op-alder"


class Unseen:
    """Test control: the order under ``ref`` is left out of the open and the completed orders,
    and its executions out of the executions except those in ``shown`` (``rows`` False: its rows
    shown; ``execs`` True: all its executions shown). The bot's cancel of it fails. The broker's
    position is never hidden. Reinstalled after a restart."""

    def __init__(self, h, ref: str):
        self.h, self.ref = h, ref
        self.rows, self.execs, self.shown = True, False, set()
        self.install()

    def install(self):
        b = self.h.broker
        oo, co, ex, cancel = b.open_orders, b.completed_orders, b.executions, b.cancel

        def open_orders():
            return [o for o in oo() if not (self.rows and o.order_ref == self.ref)]

        def completed_orders(since=None):
            return [o for o in co(since) if not (self.rows and o.order_ref == self.ref)]

        def executions(since=None):
            return [f for f in ex(since) if f.order_ref != self.ref or self.execs
                    or f.exec_id in self.shown]

        def cancel_(r):
            if r == self.ref and self.rows:
                raise BrokerError("invented: the cancel request of the alder desk failed")
            return cancel(r)
        b.open_orders, b.completed_orders, b.executions, b.cancel = (open_orders,
                                                                      completed_orders,
                                                                      executions, cancel_)

    def restart(self):
        self.h.restart()
        self.install()


DECLARE_STOP = "47.29"
XREF = order_ref_for("c1", 1, "x1")
P1 = "p1:open"


def unseen_harness(tmp_path, shares: int, bounded: bool = False) -> Harness:
    config = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0} if bounded else {}
    h = Harness(tmp_path, policy=MockPolicy(quantity=shares, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)), **config)
    out = h.execute("p1", open_action(entry="50.02", stop=DECLARE_STOP, target=None))
    assert out.filled_quantity == shares
    return h


def cyc(h, n: int = 1) -> None:
    for _ in range(n):
        h.clock.advance(5)
        h.broker.set_quote(SYMBOL, "49.98", "50.02")
        h.coord.recover()
        S.lift_verified_blocks(h.coord)


def unseen_exit(h, kind, fraction=None) -> Unseen:
    # The publisher's exit is sent, its acknowledgement lost, the order rests unseen.
    v = Unseen(h, XREF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    out = h.execute("c1", action("x1", kind, idea=P1, fraction=fraction))
    assert out.order_ref == XREF
    cyc(h)
    assert h.coord.intent(XREF).state in UNRESOLVED_STATES
    return v


def own_execs(h) -> list:
    return [f for f in SimBroker.executions(h.broker) if f.order_ref == XREF]


def declare(h, q: int, price, rid="inv-rq-declared") -> None:
    res = S.settle_intent(h.coord, request_id=rid, order_ref=XREF, outcome="FILLED", quantity=q,
                          avg_price=str(price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", q, str(price)),
                          note=NOTE, operator=OP)
    assert res.status == "APPLIED", res.reasons


def ledger_of(h) -> int:
    return h.coord.store.position(P1).quantity


def broker_of(h) -> int:
    return sum(p.quantity for p in SimBroker.positions(h.broker) if p.contract.symbol == SYMBOL)


def bot_stop(h) -> int:
    pos = h.coord.store.position(P1)
    return sum(o.remaining for o in SimBroker.all_orders(h.broker)
               if o.order_ref == pos.stop_ref and o.status.value in WORKING
               and o.status.value != "PendingCancel")


def fill_rows(h) -> list[dict]:
    return [e.detail for e in h.coord.store.journal(XREF) if e.event == "FILL"]


def declared_kinds(h) -> set[str]:
    return {e.kind for e in h.coord.store.exceptions(open_only=True)}


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_a_reduce_settled_filled_then_reported_is_one_fill(tmp_path, restart, bounded):
    # The reproduction of the defect: 3 held, a reduce of 1 fills unseen, the operator settles it
    # FILLED 1 at its price, then the broker reports it. Both exit modes (the store's change).
    h = unseen_harness(tmp_path, 3, bounded)
    v = unseen_exit(h, Action.REDUCE, THIRD)
    SimBroker.fill(h.broker, XREF)
    cyc(h, 2)
    [f] = own_execs(h)
    declare(h, 1, f.price)
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h)
    if restart:
        v.restart()
    v.rows, v.execs = False, True
    for k in range(4):
        cyc(h)
        if restart and k == 0:
            v.restart()
        assert ledger_of(h) == 2 == broker_of(h)
    assert h.coord.store.filled_quantity(XREF) == 1
    assert [r["ledger_quantity"] for r in fill_rows(h)] == [2]
    events = h.events(XREF)
    assert events.count("DECLARED_FILL_REPLACED") == 1
    assert events.count("OPERATOR_SETTLEMENT_VERIFIED") == 1
    assert not declared_kinds(h) & {C.LEDGER_REVERSAL, C.SETTLEMENT_DIFFERS_FROM_BROKER,
                               C.OPERATOR_SETTLEMENT_UNVERIFIED}
    assert bot_stop(h) == 2
    [d] = [r for r in h.coord.store.fills(XREF) if r["declared_quantity"] is not None]
    assert (d["quantity"], d["declared_quantity"], d["declared_state"]) == (0, 1, "REPLACED")
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("bounded", [False, True], ids=["default", "bounded"])
def test_a_close_settled_filled_then_reported_opens_no_false_reversal(tmp_path, restart, bounded):
    # The full close: declared, then reported, with and without a restart on either side of the
    # report, in both exit modes. The position ends closed once, with no reversal.
    h = unseen_harness(tmp_path, 2, bounded)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF)
    cyc(h, 2)
    [f] = own_execs(h)
    declare(h, 2, f.price)
    cyc(h, 2)
    assert ledger_of(h) == 0 == broker_of(h)
    if restart:
        v.restart()
    v.rows, v.execs = False, True
    for k in range(3):
        cyc(h)
        if restart and k == 0:
            v.restart()
        assert ledger_of(h) == 0 == broker_of(h)
    pos = h.coord.store.position(P1)
    assert (pos.quantity, pos.status) == (0, "CLOSED") and broker_of(h) == 0
    assert C.LEDGER_REVERSAL not in declared_kinds(h) and "LEDGER_REVERSAL" not in h.events()
    assert [r["ledger_quantity"] for r in fill_rows(h)] == [0]
    assert h.coord.store.filled_quantity(XREF) == 2
    h.coord.close()


def test_a_settled_price_that_differs_is_said_and_the_fill_still_counted_once(tmp_path):
    h = unseen_harness(tmp_path, 3)
    v = unseen_exit(h, Action.REDUCE, THIRD)
    SimBroker.fill(h.broker, XREF)
    cyc(h, 2)
    [f] = own_execs(h)
    declare(h, 1, f.price + Decimal("0.01"))
    v.rows, v.execs = False, True
    cyc(h, 3)
    assert ledger_of(h) == 2 == broker_of(h) and bot_stop(h) == 2
    [e] = [x for x in h.coord.store.exceptions(open_only=True)
           if x.kind == C.SETTLEMENT_DIFFERS_FROM_BROKER]
    assert e.detail.startswith("PRICE_DIFFERS")
    h.coord.close()


def test_reported_first_then_settled_is_refused_and_applied_once(tmp_path):
    # The other order of arrival: the broker reports the fill before the operator settles.
    h = unseen_harness(tmp_path, 3)
    v = unseen_exit(h, Action.REDUCE, THIRD)
    SimBroker.fill(h.broker, XREF)
    v.rows, v.execs = False, True
    cyc(h, 2)
    [f] = own_execs(h)
    res = S.settle_intent(h.coord, request_id="inv-rq-declared-late", order_ref=XREF,
                          outcome="FILLED", quantity=1, avg_price=str(f.price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", 1, str(f.price)),
                          note=NOTE, operator=OP)
    assert res.status == "REFUSED"
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 1
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
def test_part_reported_first_then_the_total_settled_then_the_rest(tmp_path, restart):
    # Part of the exit's fill is reported before the operator settles (its order row unseen: the
    # intent stays of unknown outcome); the operator settles the TOTAL; the rest is reported
    # later. The declaration counts what the broker had not reported yet, never the part it had:
    # before, that part "replaced" the declaration at once and the ledger fell below the broker.
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    v.shown = {first.exec_id}
    cyc(h, 2)
    assert ledger_of(h) == 3 and h.coord.intent(XREF).state in UNRESOLVED_STATES
    declare(h, 2, first.price)
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h)
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED in declared_kinds(h)  # 1 of the 2 declared shown
    assert "DECLARED_FILL_PARTIAL" in h.events(XREF)
    if restart:
        v.restart()
    v.rows, v.execs = False, True
    cyc(h, 3)
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 2
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED not in declared_kinds(h)
    assert "DECLARED_FILL_REPLACED" in h.events(XREF)
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
def test_settled_then_reported_in_two_parts(tmp_path, restart):
    # The declaration first, then one of the two executions (the declared remainder still
    # counts: PARTIAL), a restart, then the other.
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, second = own_execs(h)
    cyc(h, 2)
    declare(h, 2, first.price)
    cyc(h)
    assert ledger_of(h) == 2
    v.shown = {first.exec_id}
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h)
    assert "DECLARED_FILL_PARTIAL" in h.events(XREF)
    if restart:
        v.restart()
    v.shown = {first.exec_id, second.exec_id}
    cyc(h, 2)
    v.rows = False
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 2
    assert [r["ledger_quantity"] for r in fill_rows(h)] == [2, 2]
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED not in declared_kinds(h)
    h.coord.close()


def test_a_partial_declaration_and_a_later_fuller_report(tmp_path):
    # The operator settles FILLED 1 of a reduce of 2 (what had filled then); the order goes on
    # filling unseen; the broker reports both executions. One of them replaces the declaration,
    # the other moves the position: 2 in all, as at the broker, and the difference is said.
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    cyc(h, 2)
    [first] = own_execs(h)
    declare(h, 1, first.price)
    cyc(h)
    assert ledger_of(h) == 3 == broker_of(h)
    SimBroker.fill(h.broker, XREF, quantity=1)
    v.rows, v.execs = False, True
    cyc(h, 3)
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 2
    [e] = [x for x in h.coord.store.exceptions(open_only=True)
           if x.kind == C.SETTLEMENT_DIFFERS_FROM_BROKER]
    assert e.detail.startswith(C.QUANTITY_DIFFERS)
    h.coord.close()


def test_the_order_over_with_fewer_executions_shown_gives_the_rest_back(tmp_path):
    # A close of 2 settled FILLED 2; the broker then shows the order's completed row but only one
    # of its two executions. Correction 1 (the review's case 5, the lead's decision): the rest
    # is given back only when the broker's confirmed position holds it. Here the broker holds 0,
    # as declared: the rest stays counted (KEPT, ledger 0, never 1 while the broker holds 0) and
    # the difference blocks; the second execution, once shown, replaces it: flat, never a
    # reversal. (Before correction 1 this test asserted the ledger at 1 at this point.)
    h = unseen_harness(tmp_path, 2)
    v = unseen_exit(h, Action.CLOSE)
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = own_execs(h)
    cyc(h, 2)
    declare(h, 2, first.price)
    cyc(h)
    assert ledger_of(h) == 0
    v.rows, v.shown = False, {first.exec_id}
    cyc(h)
    assert ledger_of(h) == 0 == broker_of(h)
    [e] = [x for x in h.coord.store.exceptions(open_only=True)
           if x.kind == C.SETTLEMENT_DIFFERS_FROM_BROKER]
    assert e.detail.startswith(C.QUANTITY_DIFFERS) and "agrees with the declaration" in e.detail
    v.execs = True
    cyc(h, 2)
    pos = h.coord.store.position(P1)
    assert (pos.quantity, pos.status) == (0, "CLOSED") and broker_of(h) == 0
    assert "LEDGER_REVERSAL" not in h.events()
    h.coord.close()


def test_an_entry_declared_then_reported_never_counts_twice_even_for_a_moment(tmp_path):
    # The entry's case (review F10's own tests are unchanged): the broker's executions replace
    # the declaration as they are applied, so the ledger never holds both, even inside the sync
    # (its FILL rows). Before, the ledger went to 6 and back to 4 within the sync.
    from test_operator_settlement import _declared, _late
    h = Harness(tmp_path)
    ref = _declared(h, quantity=4)
    _late(h, ref, (2, "50.02"))
    h.coord.sync()
    assert h.coord.store.position("p1:open").quantity == 4
    _late(h, ref, (2, "50.02"), (2, "50.02"))
    h.coord.sync()
    assert h.coord.store.position("p1:open").quantity == 4
    assert [e.detail["ledger_quantity"] for e in h.coord.store.journal(ref)
            if e.event == "FILL"] == [4, 4]
    assert h.coord.store.filled_quantity(ref) == 4
    h.coord.close()
