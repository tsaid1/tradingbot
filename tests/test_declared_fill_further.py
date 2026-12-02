"""The review of e26e2c6, its further items and missing tests (correction 1).

What moved and what was replaced is said (a reversal with a replaced part, the FILL row); a fill
that moves nothing keeps the position's protection; the settlement reads its total inside its own
transaction; a correction never takes an exit through zero and a declared remainder that would is
a LEDGER_REVERSAL, not a silent zero; the average is replayed in execution order; the store's
per-order invariant is checked at each start; and the missing cases: an explicit duplicate
delivery, an entry reported first and then its total declared, a fault after the replacement
proving the rollback, a correction raising an exit's total. Invented sequences, the simulated
broker, an invented ticker; nothing imports the broker SDK."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal

import pytest
from execution_harness import Harness
from test_declared_fill_counted_once import (
    P1,
    THIRD,
    XREF,
    broker_of,
    cyc,
    declare,
    ledger_of,
    own_execs,
    unseen_exit,
    unseen_harness,
)
from test_operator_settlement import _declared, _late, filled_beyond_horizon, settle

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import Fill, OrderSide
from tradingbot.execution.sim_broker import SimBroker, SimulatedCrash
from tradingbot.execution.store import OrderRow, Role
from tradingbot.models import Action


def declared_row(h, ref=XREF) -> dict:
    [d] = [r for r in h.coord.store.fills(ref) if r["declared_quantity"] is not None]
    return d


def inject(h, *fills: Fill):
    """The broker's executions read also returns these (invented)."""
    real = h.broker.executions
    h.broker.executions = lambda since=None: [*real(since), *fills]


def exit_fill(h, exec_id: str, quantity: int, price="49.98") -> Fill:
    return Fill(exec_id=exec_id, broker_order_id="99", order_ref=XREF,
                contract=h.broker.positions()[0].contract, side=OrderSide.SELL,
                quantity=quantity, price=Decimal(price), executed_at=h.clock.now())


def declared_reduce(tmp_path, shares=2):
    """``shares`` held; a reduce of 1 fills unseen; settled FILLED 1 (ledger ``shares`` - 1)."""
    h = unseen_harness(tmp_path, shares)
    v = unseen_exit(h, Action.REDUCE, THIRD if shares == 3 else "0.5")
    SimBroker.fill(h.broker, XREF)
    cyc(h, 2)
    [f] = own_execs(h)
    declare(h, 1, f.price)
    cyc(h, 2)
    return h, v, f


# ------------------------------------------------- the reversal and the FILL row say what moved


def test_a_reversal_with_a_replaced_part_says_what_moved_and_what_was_replaced(tmp_path):
    # 2 held, a reduce of 1 settled FILLED 1 (ledger 1); the broker then reports an execution of
    # 3 under the reduce's ref: 1 replaces the declaration, 2 move the ledger, 1 beyond what is
    # held. The text gives the 2 that moved, the 1 replaced and the declared row's id; before,
    # "SELL 3 ... against a follower position of 1" (a reader computes 2 through flat).
    h, _v, _f = declared_reduce(tmp_path)
    assert ledger_of(h) == 1
    big = exit_fill(h, "INV-BIG-1", 3)
    inject(h, big)
    cyc(h)
    decl = declared_row(h)
    [e] = [x for x in h.coord.store.exceptions(open_only=True) if x.kind == C.LEDGER_REVERSAL]
    assert f"of which 1 replaced the declared fill {decl['exec_id']} still counted and 2 moved " \
           "the ledger against a follower position of 1: the account went through flat by 1" \
           in e.detail
    [rev] = [x.detail for x in h.coord.store.journal(XREF) if x.event == C.LEDGER_REVERSAL]
    assert (rev["fill_quantity"], rev["execution_quantity"], rev["replaced"], rev["excess"]) \
        == (2, 3, 1, 1) and rev["declared_exec_ids"] == [decl["exec_id"]]
    [fill] = [x.detail for x in h.coord.store.journal(XREF)
              if x.event == "FILL" and x.detail["exec_id"] == "INV-BIG-1"]
    assert (fill["quantity"], fill["moved"], fill["replaced"]) == (3, 2, 1)
    assert fill["declared_exec_ids"] == [decl["exec_id"]]
    h.coord.close()


def test_a_fill_row_that_replaced_nothing_is_as_before(tmp_path):
    # Identity for every execution that replaces no declaration: no new fields.
    h = unseen_harness(tmp_path, 2)
    [row] = [x.detail for x in h.coord.store.journal() if x.event == "FILL"]
    assert "moved" not in row and "replaced" not in row
    h.coord.close()


def test_a_fill_that_moves_nothing_keeps_the_protection(tmp_path):
    h, _v, f = declared_reduce(tmp_path, 3)
    pos = h.coord.store.position(P1)
    assert pos.protection == "CONFIRMED"
    row = h.coord.store.order(XREF)
    h.coord.store.apply_fill(exec_id=f.exec_id, order=row, quantity=1, price=f.price,
                             executed_at=f.executed_at, at=h.clock.now())
    pos = h.coord.store.position(P1)
    assert (pos.quantity, pos.protection) == (2, "CONFIRMED")  # wholly a declared fill counted
    other = OrderRow(order_ref="INV-OTHER", intent_ref="INV-OTHER", idea_id=P1, role=Role.EXIT,
                     symbol=pos.symbol, side="SELL", quantity=1, order_type="MKT",
                     status="Filled", updated_at=h.clock.now())
    h.coord.store.apply_fill(exec_id="INV-OTHER-1", order=other, quantity=1, price=f.price,
                             executed_at=h.clock.now(), at=h.clock.now())
    assert h.coord.store.position(P1).protection == "UNKNOWN"  # a fill that moved resets it
    h.coord.close()


def test_the_same_execution_delivered_twice_is_applied_once(tmp_path):
    h, v, _f = declared_reduce(tmp_path, 3)
    v.rows, v.execs = False, True
    twice = next(x for x in SimBroker.executions(h.broker) if x.order_ref == XREF)
    inject(h, twice, twice)  # the read returns it three times in all
    for _ in range(3):
        cyc(h)
    assert [r["exec_id"] for r in h.coord.store.fills(XREF)].count(twice.exec_id) == 1
    assert ledger_of(h) == 2 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 1
    assert declared_row(h)["declared_state"] == "REPLACED"
    assert [x.event for x in h.coord.store.journal(XREF)].count("FILL") == 1
    h.coord.close()


# -------------------------------------------------------------- the settlement's own transaction


def test_the_settlement_reads_its_total_inside_its_own_transaction(tmp_path):
    # An execution of the order written by the caller's transaction (not committed yet) counts
    # towards the declaration's total: before, another connection read the committed state.
    h = unseen_harness(tmp_path, 3)
    unseen_exit(h, Action.REDUCE, "0.66666666666666666666666666666667")
    intent = h.coord.intent(XREF)
    rows = h.coord.store.orders(XREF)
    store = h.coord.store
    with store.tx() as c:
        store.apply_fill(exec_id="INV-IN-TX-1", order=rows[0], quantity=1,
                         price=Decimal("49.98"), executed_at=h.clock.now(), at=h.clock.now(),
                         c=c)
        S._apply_settlement(h.coord, intent, rows, "FILLED", 1, Decimal("49.98"),
                            "inv-rq-in-tx", "inv-op", "invented: in one transaction", {}, c=c)
    d = declared_row(h)
    assert (d["quantity"], d["declared_quantity"]) == (1, 2)
    h.coord.close()


# ------------------------------------------------------------------------------ the floor


def test_a_correction_never_takes_an_exit_through_zero(tmp_path):
    # 4 held, a reduce of 3: 2 executed unseen, settled FILLED 2; one execution shown (PARTIAL);
    # then the stop sells the 2 left. Raising the declaration to 3 would take the idea through
    # zero: refused as a first settlement is (before: the ledger stopped at zero silently, or the
    # broker's position check refused it, depending on the contract).
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.75")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first = own_execs(h)[0]
    cyc(h, 2)
    declare(h, 2, first.price)
    v.shown = {first.exec_id}
    cyc(h, 2)
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 2
    h.broker.set_quote("ZZQ", "47.00", "47.04")  # the stop (47.29) sells the 2 left
    cyc(h, 2)
    assert ledger_of(h) == 0
    res = S.settle_intent(h.coord, request_id="inv-rq-raise", order_ref=XREF, outcome="FILLED",
                          quantity=3, avg_price=str(first.price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", 3, str(first.price)),
                          note="invented: checked every client at the teal desk",
                          operator="inv-op-teal")
    assert res.status == "REFUSED" and res.reasons == ["EXIT_FILL_EXCEEDS_FOLLOWER_POSITION"]
    h.coord.close()


def test_a_correction_raising_an_exits_total_moves_the_ledger_once(tmp_path):
    # 4 held, a reduce of 3: 2 executed unseen, settled FILLED 2; then the third executes and
    # one execution is shown (PARTIAL). The operator corrects the total to 3: the ledger moves
    # by 1; the other executions, once shown, replace the rest: 1 held, as at the broker.
    h = unseen_harness(tmp_path, 4)
    v = unseen_exit(h, Action.REDUCE, "0.75")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first = own_execs(h)[0]
    cyc(h, 2)
    declare(h, 2, first.price)
    SimBroker.fill(h.broker, XREF, quantity=1)
    v.shown = {first.exec_id}
    cyc(h, 2)
    assert declared_row(h)["declared_state"] == "PARTIAL" and ledger_of(h) == 2
    assert broker_of(h) == 1
    res = S.settle_intent(h.coord, request_id="inv-rq-raise", order_ref=XREF, outcome="FILLED",
                          quantity=3, avg_price=str(first.price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", 3, str(first.price)),
                          note="invented: checked every client at the teal desk",
                          operator="inv-op-teal")
    assert res.status == "APPLIED", res.reasons
    d = declared_row(h)
    assert (d["quantity"], d["declared_quantity"], d["declared_state"]) == (2, 3, "PARTIAL")
    assert ledger_of(h) == 1 == broker_of(h)
    v.rows, v.execs = False, True
    cyc(h, 3)
    assert declared_row(h)["declared_state"] == "REPLACED"
    assert ledger_of(h) == 1 == broker_of(h) and h.coord.store.filled_quantity(XREF) == 3
    h.coord.close()


def test_an_entrys_rest_beyond_the_position_is_a_reversal_not_a_silent_zero(tmp_path):
    # An entry settled FILLED 4; 3 of the idea's shares are then sold (an exit applied); the
    # broker shows the entry over with 2 executions. Dropping the rest of 2 takes the idea
    # through zero by 1: LEDGER_REVERSAL opens, the idea is REVERSED (before: 0, silently).
    h = Harness(tmp_path)
    ref = _declared(h, quantity=4)
    pos = h.coord.store.position(P1)
    sold = OrderRow(order_ref="INV-SOLD", intent_ref="INV-SOLD", idea_id=P1, role=Role.EXIT,
                    symbol=pos.symbol, side="SELL", quantity=3, order_type="MKT",
                    status="Filled", updated_at=h.clock.now())
    h.coord.store.apply_fill(exec_id="INV-SOLD-1", order=sold, quantity=3,
                             price=Decimal("50.00"), executed_at=h.clock.now(), at=h.clock.now())
    assert h.coord.store.position(P1).quantity == 1
    _late(h, ref, (2, "50.02"), done=2)
    h.coord.sync()
    pos = h.coord.store.position(P1)
    assert (pos.quantity, pos.status) == (0, "REVERSED")
    [e] = [x for x in h.coord.store.exceptions(open_only=True) if x.kind == C.LEDGER_REVERSAL]
    assert "went through flat by 1" in e.detail
    h.coord.close()


# ------------------------------------------------------------------------------ the average


@pytest.mark.parametrize("add_executed", ["after the sale", "before the sale"])
def test_the_average_is_replayed_in_execution_order(tmp_path, add_executed):
    # The review's example: 4 bought (at 50.02), 2 sold, 2 added at 52.00 declared and then
    # replaced by the broker's execution. Executed after the sale: 51.01, as the incremental
    # average (before: 50.68, the sold shares weighed in). Executed before it (the broker's time
    # of the execution): the add was averaged in before the sale.
    h = Harness(tmp_path)
    from execution_harness import open_action
    assert h.execute("p1", open_action(entry="50.02", stop="48", target=None)
                     ).filled_quantity == 4
    store = h.coord.store
    pos = store.position(P1)
    t0 = h.clock.now()
    h.clock.advance(10)
    sold = OrderRow(order_ref="INV-SOLD", intent_ref="INV-SOLD", idea_id=P1, role=Role.EXIT,
                    symbol=pos.symbol, side="SELL", quantity=2, order_type="MKT",
                    status="Filled", updated_at=h.clock.now())
    store.apply_fill(exec_id="INV-SOLD-1", order=sold, quantity=2, price=Decimal(51),
                     executed_at=h.clock.now(), at=h.clock.now())
    add = OrderRow(order_ref="INV-ADD", intent_ref="INV-ADD", idea_id=P1, role=Role.ENTRY,
                   symbol=pos.symbol, side="BUY", quantity=2, order_type="LMT",
                   status="Filled", updated_at=h.clock.now())
    h.clock.advance(10)
    store.apply_fill(exec_id="OPERATOR:inv-add", order=add, quantity=2, price=Decimal(52),
                     executed_at=h.clock.now(), at=h.clock.now(), declared=True,
                     declared_total=2)
    when = h.clock.now() if add_executed == "after the sale" else t0
    store.apply_fill(exec_id="INV-ADD-1", order=add, quantity=2, price=Decimal(52),
                     executed_at=when, at=h.clock.now())
    pos = store.position(P1)
    assert pos.quantity == 4
    assert pos.avg_price == ("51.0100" if add_executed == "after the sale" else "50.6800")
    h.coord.close()


# ---------------------------------------------- an entry reported first, then its total declared


def test_an_entry_reported_first_then_its_total_declared_counts_each_share_once(tmp_path):
    # An entry of 4 of unknown outcome; 2 of its shares are reported first (applied); the
    # operator settles the TOTAL 4; the other 2 are reported later and replace the declaration.
    h = Harness(tmp_path)
    ref = filled_beyond_horizon(h, stop=None, target=None)
    row = h.coord.store.order(ref)
    h.coord.store.apply_fill(exec_id="INV-FIRST-1", order=row, quantity=2,
                             price=Decimal("50.02"), executed_at=h.clock.now(),
                             at=h.clock.now())
    assert h.coord.store.position(P1).quantity == 2
    res = settle(h, ref, "FILLED", quantity=4, avg_price="50.02", request_id="inv-rq-first")
    assert res.status == "APPLIED", res.reasons
    d = declared_row(h, ref)
    assert (d["quantity"], d["declared_quantity"]) == (2, 4)  # the total, not the part
    assert h.coord.store.position(P1).quantity == 4
    _late(h, ref, (2, "50.02"))
    h.coord.sync()
    d = declared_row(h, ref)
    assert (d["quantity"], d["declared_state"]) == (0, "REPLACED")
    assert h.coord.store.position(P1).quantity == 4 and h.coord.store.filled_quantity(ref) == 4
    h.coord.close()


# ------------------------------------------------ a fault after the replacement rolls it all back


def test_a_fault_after_the_replacement_rolls_the_whole_fill_back(tmp_path, monkeypatch):
    h, v, f = declared_reduce(tmp_path, 3)
    store = h.coord.store
    real_tx = store.tx
    seen: list[str] = []
    armed = {"on": True}

    class Faulty:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            seen.append(sql.split()[0] + " " + sql.split()[1] + " " + sql.split()[2])
            if armed["on"] and sql.lstrip().startswith("INSERT INTO exec_fills") \
                    and any(s.startswith("UPDATE exec_fills") for s in seen):
                armed["on"] = False
                raise SimulatedCrash("invented: the process dies after the replacement")
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    @contextmanager
    def tx():
        with real_tx() as conn:
            yield Faulty(conn)

    monkeypatch.setattr(store, "tx", tx)
    v.rows, v.execs = False, True
    with pytest.raises(SimulatedCrash):
        cyc(h)
    monkeypatch.setattr(store, "tx", real_tx)
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"]) == (1, "DECLARED")  # the replacement undone
    assert not store.has_fill(f.exec_id) and ledger_of(h) == 2
    v.restart()
    cyc(h, 2)
    assert declared_row(h)["declared_state"] == "REPLACED" and store.has_fill(f.exec_id)
    assert ledger_of(h) == 2 == broker_of(h) and store.filled_quantity(XREF) == 1
    h.coord.close()


# --------------------------------------------------------------------- the startup invariant


def test_an_order_whose_fills_disagree_with_its_row_is_named_at_start(tmp_path):
    import sqlite3
    h = unseen_harness(tmp_path, 2)
    ref = h.coord.store.orders()[0].order_ref
    h.coord.close()
    con = sqlite3.connect(str(tmp_path / "exec.sqlite3"))
    con.execute("UPDATE exec_orders SET filled_quantity=filled_quantity+1 WHERE order_ref=?",
                (ref,))
    con.commit()
    con.close()
    h.restart()
    cyc(h, 2)
    [e] = [x for x in h.coord.store.exceptions(open_only=True)
           if x.kind == C.ORDER_FILLS_DISAGREE]
    assert e.order_ref == ref and "says 3 filled" in e.detail and "sum to 2" in e.detail
    assert e.kind in C.INSTRUMENT_BLOCKING_KINDS and cat.action_for(e.kind)[0] == cat.CLEAR
    assert h.events(ref).count(C.ORDER_FILLS_DISAGREE) == 1
    h.restart()
    cyc(h)
    assert len([x for x in h.coord.store.exceptions(open_only=True)
                if x.kind == C.ORDER_FILLS_DISAGREE]) == 1
    h.coord.close()


def test_every_order_agrees_with_its_fills_after_the_declared_cases(tmp_path):
    # The invariant holds through a declaration, a replacement and a give-back.
    h, v, _f = declared_reduce(tmp_path, 3)
    v.rows, v.execs = False, True
    cyc(h, 3)
    assert h.coord.store.order_fill_mismatches() == []
    h.coord.close()


def test_apply_fill_never_replaces_a_row_an_earlier_version_wrote(tmp_path):
    # The sync holds such an order's executions (DECLARED_FILL_FROM_EARLIER_VERSION); the store
    # itself also never lets an execution replace an unmarked row's quantity.
    from test_declared_fill_upgrade import from_main
    h = from_main(tmp_path, "class1")
    store = h.coord.store
    row = store.order(XREF)
    store.apply_fill(exec_id="INV-DIRECT-1", order=row, quantity=1, price=Decimal("49.98"),
                     executed_at=h.clock.now(), at=h.clock.now())
    d = declared_row(h)
    assert (d["quantity"], d["declared_state"], d["declared_rule"]) == (1, "DECLARED", None)
    h.coord.close()
