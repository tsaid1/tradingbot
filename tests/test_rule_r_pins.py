"""Rule R: the conditions the round-5 mutant run left untested, each pinned by one sequence."""

# (Comments, not strings: tests/_decision_corpus.py reads every string literal as a post.)
#
# Each test below kills one mutant of the round-5 run (orchestration evidence, worker A): the
# held-back exit's record survives its partial evidence; case D journals every change of its
# executions; never two without-a-stop records, also on a sync outside the cycle; flat but
# exposed before the first decision; the alert resolves at the cycle's end once flat (review
# round 5: a plain sync leaves it as the last cycle left it); the bounded
# mode keeps main's refusal; the replacement's proof is this sync's reads; another idea's
# attribution takes nothing over; and the stop that comes back waits for the window, for the
# broker to equal the ledger, for the idea's own exits, for orders that are not the bot's, and
# for exit fills the ledger has not applied.
#
# SimBroker (strict), invented ticker and levels, no network.

from __future__ import annotations

from decimal import Decimal

from execution_harness import INSTRUMENT as INSTRUMENT_ZZQ
from execution_harness import Harness, open_action
from test_exit_resend_hidden_original import (
    BOUNDED,
    REF,
    RREF,
    SYMBOL,
    World,
    action,
    count,
    cycle,
    harness,
    held,
    kinds,
    lost_ack_close,
    opened,
    quote_now,
    stops_now,
)
from test_rule_r_reduce import _hand_sale_attributed_to_a, _reduce_hidden, _stop_of

from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
from tradingbot.execution.coordinator import (
    EXIT_FOUND_BEFORE_RESEND,
    EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
    HELD_WITHOUT_WORKING_STOP,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    WITHOUT_STOP_KINDS,
)
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import IntentState, OrderRow, Role
from tradingbot.models import Action, MockPolicy


def _without(h, idea="p1:open") -> list[str]:
    return [e.kind for e in h.coord.store.exceptions(open_only=True)
            if e.idea_id == idea and e.kind in WITHOUT_STOP_KINDS]


def _manual(h, ref: str, side: OrderSide, quantity: int, kind=OrderType.MKT, limit=None):
    h.broker.submit(OrderIntent(order_ref=ref, contract=h.broker.resolve(INSTRUMENT_ZZQ),
                                side=side, quantity=quantity, order_type=kind,
                                limit_price=Decimal(limit) if limit else None))


def _attribute(h, ref: str, idea: str, quantity: int) -> None:
    """Worker B's applied attribution, written as B writes it (its function is not on this
    branch): the ledger fill of the broker's own execution and its journal row."""
    [fill] = [f for f in SimBroker.executions(h.broker) if f.order_ref == ref]
    now = h.clock.now()
    row = OrderRow(order_ref=ref, intent_ref=ref, idea_id=idea, role=Role.EXIT, symbol=SYMBOL,
                   contract_key=fill.contract.contract_key, side=fill.side.value,
                   quantity=quantity, order_type="MKT", status="Filled", updated_at=now)
    h.coord.store.apply_fill(exec_id=fill.exec_id, order=row, quantity=quantity,
                             price=fill.price, executed_at=fill.executed_at, at=now)
    h.coord.store.log(now, "OPERATOR_EXECUTION_ATTRIBUTED", idea_id=idea, exec_id=fill.exec_id,
                      quantity=quantity, price=str(fill.price), status="APPLIED")


def _two(tmp_path):
    h = harness(tmp_path)
    opened(h)
    assert h.execute("p2", open_action(entry="50.02", stop="47.29", target="55.73")) \
        .filled_quantity == 2
    return h


def _cut_p2(h):
    """A hand sale of 2 (for p1) lowers the broker to 2 against a ledger of 4: once the window
    confirms it, p2's stop is cut (the broker's 2 go to p1 first)."""
    _manual(h, "MANUAL-inv-pin-1", OrderSide.SELL, 2)
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [] and _stop_of(h, "p1:open") == [2]


# ------------------------------------------------------------------ R1, R4


def test_pin_a_held_back_exits_record_survives_partial_evidence(tmp_path):
    """A03: the close is held back (its record open); then its hidden order part-fills and the
    execution shows without the order's row (case D). The broker's evidence does not settle the
    order: its blocking record stays open (only an adoption that settles it resolves it)."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(3):
        cycle(h)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    w.fill(w.original().broker_order_id, 1)
    ex = SimBroker.executions
    h.broker.executions = lambda since=None: list(ex(h.broker, since))
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED and held(h) == 1
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    h.coord.close()


def test_pin_case_d_journals_each_new_execution(tmp_path):
    """A05: a close of 3, its row hidden, its executions shown: 1 fills, then 1 more. Each new
    execution is a change: adopted (and journaled) again; nothing more while it stays."""
    h = Harness(tmp_path, policy=MockPolicy(quantity=3, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)))
    w = World(h)
    assert h.execute("p1", open_action(entry="50.02", stop="47.29", target="55.73")) \
        .filled_quantity == 3
    lost_ack_close(h, w)
    ex = SimBroker.executions
    h.broker.executions = lambda since=None: list(ex(h.broker, since))
    w.fill(w.original().broker_order_id, 1)
    for _ in range(3):
        cycle(h)
    assert count(h, "ADOPTED_FROM_BROKER") == 1
    w.fill(w.original().broker_order_id, 1)
    for _ in range(3):
        cycle(h)
    assert count(h, "ADOPTED_FROM_BROKER") == 2 and h.coord.ledger()[0].quantity == 1
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    h.coord.close()


def test_pin_never_two_without_stop_records_even_after_a_plain_sync(tmp_path):
    """A12, moved by review round 5: the REDUCE case; the hidden fill makes the broker differ,
    and UNPROTECTED_POSITION opens in a plain sync (outside a reconciliation cycle, as the
    settlement's verification makes). It is the protection check's own record, not of the
    alert's class: the one HELD_WITHOUT_WORKING_STOP stays open, the same record, beside it
    (before: resolved in that sync, and UNPROTECTED_POSITION, led by the count, took its place:
    a second record for one stretch without a stop)."""
    h, w = _reduce_hidden(tmp_path)
    for _ in range(8):
        quote_now(h)
        cycle(h)
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == HELD_WITHOUT_WORKING_STOP]
    w.fill(w.original().broker_order_id)
    h.clock.advance(5)
    h.coord.sync()
    assert WITHOUT_STOP_KINDS == (HELD_WITHOUT_WORKING_STOP,)
    assert [e.id for e in h.coord.store.exceptions(open_only=True)
            if e.kind in WITHOUT_STOP_KINDS] == [alert.id]
    [unp] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "UNPROTECTED_POSITION"]
    assert unp.detail.startswith("ledger holds 2") and "WITHOUT a working stop" not in unp.detail
    h.coord.close()


def test_pin_flat_but_exposed_before_the_first_decision(tmp_path):
    """A14: a close that never reached the broker loses its acknowledgement; before the first
    decision (inside the settle period) the operator's hand sale is attributed to the idea, which
    is flat. The first cycle opens the close's blocking record with the flat text (the order may
    still execute; the account short by up to 2; the release by its phrase)."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w, placed=False)
    _manual(h, "MANUAL-inv-pin-2", OrderSide.SELL, 2)
    _attribute(h, "MANUAL-inv-pin-2", "p1:open", 2)
    cycle(h)
    assert h.coord.ledger()[0].quantity == 0
    assert count(h, "RESEND_CANCEL_REQUESTED") == 0  # before the decision
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert rec.detail.startswith(f"The idea p1:open is flat; the order {REF} for 2 may still "
                                 "execute; if it does the account is short by up to 2")
    assert f"RELEASE {REF} ABSENT_AT_BROKER_ALL_CLIENTS" in rec.detail
    h.coord.close()


def test_pin_the_alert_resolves_at_the_end_of_the_cycle_once_flat(tmp_path):
    """A16, moved by review round 5 (only the end of the cycle opens, updates or resolves the
    alert): the alert for a resting close is open; the close fills; a plain sync (not a cycle)
    leaves the record as the last cycle left it; the next cycle's end resolves it, nothing being
    held. One record throughout."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    h.broker.script_next_submit("REST")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    cycle(h)
    assert _without(h) == [HELD_WITHOUT_WORKING_STOP]
    h.broker.fill(REF)
    h.clock.advance(5)
    h.coord.sync()
    assert held(h) == 0 and _without(h) == [HELD_WITHOUT_WORKING_STOP]
    cycle(h)
    assert not _without(h)
    assert len([e for e in h.coord.store.exceptions()
                if e.kind == HELD_WITHOUT_WORKING_STOP]) == 1
    h.coord.close()


def test_pin_the_bounded_mode_refuses_beside_an_unknown_exit_with_mains_code(tmp_path):
    """A20: the bounded mode keeps main's refusal beside an exit of unknown outcome: the plain
    EXIT_EXCEEDS_UNCOMMITTED_POSITION, no UNCONFIRMED_EXIT_WOULD_OVERCOMMIT and no c20a alert."""
    h = harness(tmp_path, **BOUNDED)
    World(h)
    opened(h)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.REDUCE, idea="p1:open", fraction="1"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("EXIT_EXCEEDS_UNCOMMITTED_POSITION") for r in out.reasons)
    assert not any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    assert EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT not in h.events()
    h.coord.close()


# ------------------------------------------------------------------ R2


def test_pin_the_replacements_proof_is_this_syncs_reads(tmp_path):
    """A23: the held-back close ended (cancelled by hand, adopted from its row), but an order
    that is not the bot's kept the replacement back until the terminal row was older than the
    completed orders the bot reads (a 60 s horizon here). Once that order is gone, the end is no
    longer in this sync's reads: nothing is sent, the record says the terminal row is missing."""
    h = harness(tmp_path, lookup_horizon_seconds=60)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(3):
        quote_now(h)
        cycle(h)
    w.cancel_mode = None
    _manual(h, "MANUAL-inv-pin-3", OrderSide.SELL, 1, OrderType.LMT, "99.37")
    h.broker.cancel(REF)
    for _ in range(14):
        quote_now(h)
        cycle(h)
    h.broker.cancel("MANUAL-inv-pin-3")
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert h.coord.intent(RREF) is None
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == EXIT_FOUND_BEFORE_RESEND]
    assert "terminal record of 0 of the 1" in rec.detail
    h.coord.close()


def test_pin_another_ideas_attribution_takes_nothing_over(tmp_path):
    """A31: p1's close is held back; the operator attributes a hand sale to p2 (applied). That is
    no takeover of p1's exit: once p1's original is shown ended, its replacement goes."""
    h = _two(tmp_path)
    w = World(h, until_terminal=True)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(3):
        quote_now(h)
        cycle(h)
    w.cancel_mode = None
    _manual(h, "MANUAL-inv-pin-4", OrderSide.SELL, 1)
    _attribute(h, "MANUAL-inv-pin-4", "p2:open", 1)
    h.broker.cancel(REF)
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert h.coord.intent(RREF) is not None
    assert h.coord.intent(RREF).state == IntentState.FILLED
    h.coord.close()


# ------------------------------------------------------------------ R5: the stop that comes back


def test_pin_the_cut_stop_waits_for_the_window(tmp_path):
    """A43: p2's stop was cut; the operator buys the 2 back by hand, so the broker equals the
    ledger again (4): p2's stop comes back only once that position has been read over the window,
    not at the first agreeing read."""
    h = _two(tmp_path)
    _cut_p2(h)
    _manual(h, "MANUAL-inv-pin-5", OrderSide.BUY, 2)
    quote_now(h)
    cycle(h)
    assert held(h) == 4 and _stop_of(h, "p2:open") == []
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [2]
    h.coord.close()


def test_pin_the_cut_stop_waits_for_the_broker_to_equal_the_ledger(tmp_path):
    """A44: p2's stop was cut, and the operator then cancels p1's stop and target by hand: the
    broker's 2 are uncovered, but the broker (2) still differs from the ledger (4), so p2's stop does not
    come back (which idea's shares were sold is not established), not even to be cut again by
    the cover rule in the same sync."""
    h = _two(tmp_path)
    _cut_p2(h)
    p1 = next(p for p in h.coord.ledger() if p.idea_id == "p1:open")
    h.broker.cancel(p1.stop_ref)
    h.broker.cancel(p1.target_ref)
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [] and held(h) == 2
    assert count(h, "PROTECTIVE_STOP_RETURN_SUBMIT", None) == 0  # not placed and cut again
    h.coord.close()


def test_pin_the_cut_stop_waits_for_the_ideas_own_unresolved_exit(tmp_path):
    """A45: p2's REDUCE of 1 never reached the broker (held back under rule R); a hand sale of 2
    (for p1) cuts p2's stop; attributed to p1, the broker equals the ledger again, but p2's own
    REDUCE may still sell: p2's stop does not come back while it counts."""
    h = _two(tmp_path)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c2", action("reduce2", Action.REDUCE, idea="p2:open", fraction="0.5"))
    _manual(h, "MANUAL-inv-pin-6", OrderSide.SELL, 2)
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == []
    _attribute(h, "MANUAL-inv-pin-6", "p1:open", 2)
    h.coord._maintain_protection("p1:open")  # worker B's upkeep of the idea it flattened
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 0, "p2:open": 2}
    assert _stop_of(h, "p2:open") == [] and len(_without(h, "p2:open")) == 1
    h.coord.close()


def test_pin_the_cut_stop_waits_for_an_order_that_is_not_the_bots(tmp_path):
    """A47: after the attribution the broker equals the ledger, but an order that is not the
    bot's rests on the exit side: protection stays with the operator (no smaller stop of the
    bot's beside it); once it is gone, p2's stop comes back at its 2."""
    h = _two(tmp_path)
    _cut_p2(h)
    _manual(h, "MANUAL-inv-pin-7", OrderSide.SELL, 1, OrderType.LMT, "99.41")
    _attribute(h, "MANUAL-inv-pin-1", "p1:open", 2)
    h.coord._maintain_protection("p1:open")
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == []
    h.broker.cancel("MANUAL-inv-pin-7")
    for _ in range(2):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [2]
    h.coord.close()


def test_pin_the_cut_stop_waits_for_exit_fills_the_ledger_has_not_applied(tmp_path):
    """A48 (review B1 (b)): the REDUCE case; the broker shows the reduce's completed row (Filled)
    while its execution is still not reported AND the position read lags at the ledger's 2: the
    broker and the ledger seem to agree, but the row says a share is gone. No stop is placed on
    that; once the execution is applied, the stop comes back for the 1 held."""
    h, w = _reduce_hidden(tmp_path)
    ex = h.broker.executions
    for k in range(1, 13):
        if k == 9:
            w.fill(w.original().broker_order_id)
        quote_now(h)
        cycle(h)
    assert stops_now(h) == []  # cut at sync 11
    orig = w.original().broker_order_id
    w.hidden.clear()
    h.broker.executions = lambda since=None: [f for f in ex(since) if f.broker_order_id != orig]
    real = h.broker.positions
    h.broker.positions = lambda: [p.model_copy(update={"quantity": 2}) for p in real()]
    for _ in range(5):
        quote_now(h)
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.FILLED and stops_now(h) == []
    h.broker.executions = ex
    h.broker.positions = real
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert held(h) == 1 and h.coord.ledger()[0].quantity == 1 and stops_now(h) == [1]
    h.coord.close()


def test_pin_the_shared_contract_helper_is_exact(tmp_path):
    """The DECIDED 64 helper itself on A 2 / B 3 (tests/test_rule_r_reduce.py) leaves the ledger
    as the owner's example: after attributing 1 of a hand sale to A, A 1 and B 3."""
    from test_rule_r_reduce import _a2_b3
    h = _a2_b3(tmp_path)
    _hand_sale_attributed_to_a(h, 1, "MANUAL-inv-pin-8")
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 1, "p2:open": 3}
    h.coord.close()
