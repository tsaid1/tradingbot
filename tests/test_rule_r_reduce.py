"""Rule R and the reviewer's predicted REDUCE case (DECIDED 61, the reviewer's round 4, section 2)."""

# (Kept as comments, as in test_exit_resend_hidden_original.py: every string literal of a test
# module is read as an invented post by tests/_decision_corpus.py.)
#
# The shape: ZZQ held 2 long with the bot's stop for 2 and a target. The publisher REDUCEs 1; the
# netting sizes the stop to the 1 not committed to it; the reduce's acknowledgement is lost and
# the broker hides it from every report (the residual broker: its cancel is answered "not
# found"). Under rule R it is never sent again. At sync 9 it fills, still hidden: the broker holds
# 1, the ledger 2, and the reduce still counts as committed. The reviewer derived (not run) that
# about 10 s later the stop on the remaining share is cut and never placed again. These tests
# reproduce that cut, show the stop coming back once the evidence permits (the fill reported;
# the terminal row with its executions; a release, worker B's hook), and print nothing but
# assert the times.
#
# SimBroker (strict), invented ticker and levels only, no network.

from __future__ import annotations

from datetime import timedelta

from execution_harness import INSTRUMENT as INSTRUMENT_ZZQ
from execution_harness import START
from test_exit_resend_hidden_original import (
    FALLEN,
    REF,
    SYMBOL,
    World,
    action,
    cycle,
    harness,
    held,
    kinds,
    opened,
    quote_now,
    stops_now,
)

from tradingbot.execution.coordinator import (
    EXIT_REPLACEMENT_NOT_SENT,
    HELD_WITHOUT_WORKING_STOP,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    UNPROTECTED_POSITION,
    ExecutionCoordinator,
)
from tradingbot.execution.store import IntentState
from tradingbot.models import Action

WITHOUT = {HELD_WITHOUT_WORKING_STOP, UNPROTECTED_POSITION}


def _reduce_hidden(tmp_path):
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert stops_now(h) == [1]
    return h, w


def _run(h, w, *, report_at=13, fall_at=None, until=16, report="all"):
    """Sync k at START + 5 k s. The hidden reduce fills at sync 9; at ``report_at`` the broker
    reports it (``all``: its row and its executions; ``row``: its completed row only, the
    executions two syncs later). Returns per sync (k, seconds, broker, ledger, stops, open
    without-stop kinds, other open kinds)."""
    out = []
    ex = h.broker.executions
    for k in range(1, until + 1):
        if k == 9:
            w.fill(w.original().broker_order_id)
        if fall_at == k:
            h.broker.set_quote(SYMBOL, *FALLEN)
        if k == report_at:
            if report == "all":
                w.hidden.clear()
            else:  # the terminal row only: its executions stay hidden two syncs longer
                orig = w.original().broker_order_id
                w.hidden.clear()
                h.broker.executions = lambda since=None, o=orig: [
                    f for f in ex(since) if f.broker_order_id != o]
        if report == "row" and k == report_at + 2:
            h.broker.executions = ex
        if fall_at is None or k < fall_at:
            quote_now(h)
        cycle(h)
        recs = kinds(h)
        out.append((k, (h.clock.now() - START) / timedelta(seconds=1), held(h),
                    h.coord.ledger()[0].quantity, stops_now(h),
                    sorted(r for r in recs if r in WITHOUT),
                    sorted(r for r in recs if r not in WITHOUT)))
    return out


def test_r5_the_reviewers_prediction_reproduced_without_the_return(tmp_path, monkeypatch):
    """The prediction, reproduced on rule R alone (the stop's return switched off): 10 s after
    the hidden fill (sync 11, t+55 s) the stop on the remaining share is cut ("the broker holds
    nothing this order may cover") and is never placed again, not even once the fill is
    reported; UNPROTECTED_POSITION opens and stays, beside the one alert (review round 5: the
    protection check's record is not of the alert's class). A loss of protection, never a
    reversal."""
    monkeypatch.setattr(ExecutionCoordinator, "_return_cut_stops", lambda self, *a: None)
    h, w = _reduce_hidden(tmp_path)
    rows = _run(h, w)
    stops = {k: s for k, _, _, _, s, _, _ in rows}
    assert all(stops[k] == [1] for k in range(1, 11)) and stops[11] == []
    assert all(stops[k] == [] for k in range(11, 17))  # never placed again
    assert rows[-1][5] == [HELD_WITHOUT_WORKING_STOP, UNPROTECTED_POSITION]
    assert rows[-1][2] == 1 == rows[-1][3]
    assert min(r[2] for r in rows) >= 0
    h.coord.close()


def test_r5_protection_returns_when_the_fill_is_reported(tmp_path):
    """With the return: the same cut at sync 11 (nothing of the bot's can safely protect that
    share then: the hidden reduce that filled and a hidden reduce still working beside another
    seller read alike, and in the second case a stop could sell what is not held); the operator
    is alerted from the first cycle (HELD_WITHOUT_WORKING_STOP, "1 of 2 ... WITHOUT a working
    stop; 1 may still be sold by" the reduce); when the broker's position differs (sync 9)
    UNPROTECTED_POSITION opens beside it (review round 5: the protection check's own record,
    blocking, not the alert), and the same alert record reads "2 of 2" once the stop is cut; the
    stop for the 1 held comes back in the sync that sees the fill reported (sync 13, t+65 s),
    exactly one without-a-stop record is open at every sync until then (one record for the whole
    stretch), none after."""
    h, w = _reduce_hidden(tmp_path)
    rows = _run(h, w)
    by_k = {r[0]: r for r in rows}
    assert by_k[1][5] == [HELD_WITHOUT_WORKING_STOP] and by_k[1][1] == 5.0
    assert all(by_k[k][4] == [1] for k in range(1, 11))
    assert all(by_k[k][5] == [HELD_WITHOUT_WORKING_STOP, UNPROTECTED_POSITION]
               for k in range(9, 13))
    alerts = [e for e in h.coord.store.exceptions() if e.kind == HELD_WITHOUT_WORKING_STOP]
    assert len(alerts) == 1 and alerts[0].resolved_at is not None
    assert by_k[11][4] == [] and by_k[12][4] == [] and by_k[11][1] == 55.0
    assert by_k[13][4] == [1] and by_k[13][1] == 65.0 and by_k[13][5] == []
    assert all(by_k[k][4] == [1] and by_k[k][5] == [] for k in range(13, 17))
    assert by_k[16][2] == by_k[16][3] == 1
    assert h.coord.intent(REF).state == IntentState.FILLED
    assert EXIT_REPLACEMENT_NOT_SENT not in kinds(h) and UNKNOWN_OUTCOME_EXIT_NOT_RESENT \
        not in kinds(h)
    [cut] = [e for e in h.coord.store.journal() if e.event == "PROTECTIVE_CANCELLED"
             and e.order_ref.endswith(".STP")
             and e.detail.get("reason") == "the broker holds nothing this order may cover"]
    assert cut.at == START + timedelta(seconds=55)
    [back] = [e for e in h.coord.store.journal() if e.event == "PROTECTIVE_STOP_RETURN_SUBMIT"]
    assert back.at == START + timedelta(seconds=65) and back.detail["quantity"] == 1
    h.coord.close()


def test_r5_a_fall_through_the_stop_while_it_is_cut_never_reverses(tmp_path):
    """The price falls through the stop level at sync 12, while the stop is cut: nothing
    sells; when the fill is reported the returned stop is through the market and sells the 1
    at once: flat, never short."""
    h, w = _reduce_hidden(tmp_path)
    rows = _run(h, w, fall_at=12)
    assert min(r[2] for r in rows) >= 0
    assert rows[-1][2] == 0 and rows[-1][3] == 0 and rows[-1][5] == []
    h.coord.close()


def test_r5_the_terminal_row_alone_waits_for_the_executions(tmp_path):
    """The broker shows the reduce's completed row (Filled) but not yet its executions: the
    reduce is adopted FILLED, but the ledger (2) still differs from the broker (1), so no stop is
    placed on the row's word (the alert stays, UNPROTECTED_POSITION beside it); two syncs later
    the executions arrive, the ledger reads 1 and the stop comes back in that sync."""
    h, w = _reduce_hidden(tmp_path)
    rows = _run(h, w, report="row")
    by_k = {r[0]: r for r in rows}
    assert h.coord.intent(REF).state == IntentState.FILLED
    assert by_k[13][4] == [] and by_k[14][4] == []
    assert by_k[14][5] == [HELD_WITHOUT_WORKING_STOP, UNPROTECTED_POSITION]
    assert by_k[13][3] == 2
    assert by_k[15][4] == [1] and by_k[15][3] == 1 and by_k[15][5] == []
    h.coord.close()


def _release(h, ref: str) -> None:
    """Worker B's release, as this branch reads it (invented here: B builds it): the attested
    exit leaves the unresolved states, the attestation and the cycle's release are journaled
    under its ref, and its record is resolved."""
    store = h.coord.store
    now = h.clock.now()
    store.set_state(ref, IntentState.CANCELLED, now, reasons=["INVENTED_RELEASED_ABSENT"])
    store.log(now, "OPERATOR_RELEASE_ATTESTED", order_ref=ref, idea_id="p1:open",
              status="APPLIED", request_id="inv-rq-quince-1")
    store.log(now, "ATTESTED_EXIT_RELEASED", order_ref=ref, idea_id="p1:open")
    store.resolve_exceptions(now, UNKNOWN_OUTCOME_EXIT_NOT_RESENT, idea_id="p1:open",
                             order_ref=ref)


def test_r5_the_release_hook_brings_a_reduces_stop_back_and_sends_no_replacement(tmp_path):
    """The release (the hook named for worker B): the reduce never reached the broker, the
    position is intact (the operator attests it is absent for every client). Once the exit no
    longer counts, the next normal sync sizes the stop from 1 back to the 2 held, the alert
    resolves, and no replacement is ever sent for an exit the operator took over."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    for _ in range(10):
        quote_now(h)
        cycle(h)
    assert stops_now(h) == [1] and HELD_WITHOUT_WORKING_STOP in kinds(h)
    _release(h, REF)
    quote_now(h)
    cycle(h)
    assert stops_now(h) == [2] and not ({HELD_WITHOUT_WORKING_STOP} & set(kinds(h)))
    [row] = [e for e in h.coord.store.journal(REF) if e.event == EXIT_REPLACEMENT_NOT_SENT]
    assert row.detail["why"] == "OPERATOR_TOOK_OVER"
    assert not h.broker.orders_with_ref(REF + ".R1")
    h.coord.close()


def test_r5_the_release_hook_gives_a_closes_cancelled_stop_back(tmp_path):
    """The same hook for a CLOSE whose netting cancelled the stop: the stop is owed back, but an
    attempt of unknown outcome was pending; ATTESTED_EXIT_RELEASED clears it, so the stop is
    placed again for the 2 held. Without that row (the exit only taken out of the unresolved
    states) the stop stays away: a pending attempt may still work."""
    for with_row in (False, True):
        h = harness(tmp_path / str(with_row))
        World(h)
        opened(h)
        h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
        h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
        for _ in range(10):
            quote_now(h)
            cycle(h)
        assert stops_now(h) == []
        if with_row:
            _release(h, REF)
        else:
            h.coord.store.set_state(REF, IntentState.CANCELLED, h.clock.now(),
                                    reasons=["INVENTED_RELEASED_ABSENT"])
        quote_now(h)
        cycle(h)
        assert stops_now(h) == ([2] if with_row else [])
        h.coord.close()


# ---------------------------------------------------------------- two ideas in one contract
#
# The same mechanism where two ideas share the contract (worker B's gap 14): when the broker
# holds less than the ledger, the cover rule shares what it holds among the ideas in idea order,
# so the LATER idea's stop is the one cut once the window confirms the lower position. It is owed
# back as soon as the broker and the ledger agree again over the window and nothing unresolved
# may still sell those shares: whether the difference is explained by a reported fill or by the
# operator's attribution (worker B's; its effect is written here by hand: the ledger fill of the
# hand execution for p1 and its OPERATOR_EXECUTION_ATTRIBUTED row with status APPLIED).


def _two_ideas(tmp_path):
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    from execution_harness import open_action
    assert h.execute("p2", open_action(entry="50.02", stop="47.29", target="55.73")) \
        .filled_quantity == 2
    return h, w


def _stop_of(h, idea):
    pos = next(p for p in h.coord.ledger() if p.idea_id == idea)
    return [o.remaining for o in h.broker.open_orders() if o.order_ref == pos.stop_ref]


def test_r5_two_ideas_the_later_ideas_cut_stop_returns_when_the_fill_is_reported(tmp_path):
    """p1's close is held back under rule R and fills hidden: the broker holds p2's 2 against a
    ledger of 4, p1's close still counted. 10 s later p2's stop is cut (nothing of the broker's
    position is left for it once p1's committed close is taken first); when p1's fill is
    reported the ledger reads 2 = the broker, and p2's stop for 2 comes back in that sync. One
    without-a-stop alert per idea throughout; never short."""
    h, w = _two_ideas(tmp_path)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    seen = []
    for k in range(1, 15):
        if k == 9:
            w.fill(w.original().broker_order_id)
        if k == 13:
            w.hidden.clear()
        quote_now(h)
        cycle(h)
        seen.append((k, held(h), _stop_of(h, "p2:open")))
    by_k = {k: s for k, _, s in seen}
    assert by_k[10] == [2] and by_k[11] == [] and by_k[12] == []
    assert by_k[13] == [2] and by_k[14] == [2]
    assert min(x for _, x, _ in seen) >= 0
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 0, "p2:open": 2}
    h.coord.close()


def test_r5_two_ideas_the_later_ideas_cut_stop_returns_after_an_attribution(tmp_path):
    """Worker B's gap 14: the operator sells 2 by hand for p1; the broker holds 2 against a
    ledger of 4; 10 s later p2's stop is cut. The operator then attributes the hand execution to
    p1 (applied): p1 is flat, its stop goes, the broker and the ledger agree, and p2's stop for
    its 2 comes back. Before this change nothing placed it back."""
    from decimal import Decimal

    from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
    from tradingbot.execution.store import OrderRow, Role
    h, _w = _two_ideas(tmp_path)
    contract = h.broker.resolve(INSTRUMENT_ZZQ)
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-sloe-1", contract=contract,
                                side=OrderSide.SELL, quantity=2, order_type=OrderType.MKT))
    assert held(h) == 2
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [] and _stop_of(h, "p1:open") == [2]
    [fill] = [f for f in h.broker.executions() if f.order_ref == "MANUAL-inv-sloe-1"]
    now = h.clock.now()
    row = OrderRow(order_ref="MANUAL-inv-sloe-1", intent_ref="MANUAL-inv-sloe-1",
                   idea_id="p1:open", role=Role.EXIT, symbol=SYMBOL,
                   contract_key=contract.contract_key, side="SELL", quantity=2,
                   order_type="MKT", status="Filled", updated_at=now)
    h.coord.store.apply_fill(exec_id=fill.exec_id, order=row, quantity=2,
                             price=Decimal(str(fill.price)), executed_at=fill.executed_at, at=now)
    h.coord.store.log(now, "OPERATOR_EXECUTION_ATTRIBUTED", idea_id="p1:open",
                      exec_id=fill.exec_id, quantity=2, price=str(fill.price), status="APPLIED")
    h.coord._maintain_protection("p1:open")  # worker B's upkeep of the idea it flattened
    for _ in range(2):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p1:open") == [] and _stop_of(h, "p2:open") == [2]
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 0, "p2:open": 2}
    assert held(h) == 2 and UNPROTECTED_POSITION not in kinds(h)
    h.coord.close()


def test_r5_two_ideas_no_stop_returns_beside_another_ideas_unresolved_exit(tmp_path):
    """The other side of the rule. p1's close of 2 never reached the broker and is held back
    under rule R (counted unfilled, not listed); the operator sells 2 by hand and attributes them
    to p1: the ledger (p2's 2) equals the broker (2) again, but p1's close may still sell 2. p2's
    cut stop does not come back beside it (with it, it could sell 4 of the 2 held); p2's alert
    stays, and p1, flat, keeps its close's blocking record with the flat text (the separate
    risk). Pinned against the room rule: counting only listed orders, the stop would return."""
    from decimal import Decimal

    from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
    from tradingbot.execution.store import OrderRow, Role
    h, _w = _two_ideas(tmp_path)
    contract = h.broker.resolve(INSTRUMENT_ZZQ)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-sloe-2", contract=contract,
                                side=OrderSide.SELL, quantity=2, order_type=OrderType.MKT))
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == []
    [fill] = [f for f in h.broker.executions() if f.order_ref == "MANUAL-inv-sloe-2"]
    now = h.clock.now()
    row = OrderRow(order_ref="MANUAL-inv-sloe-2", intent_ref="MANUAL-inv-sloe-2",
                   idea_id="p1:open", role=Role.EXIT, symbol=SYMBOL,
                   contract_key=contract.contract_key, side="SELL", quantity=2,
                   order_type="MKT", status="Filled", updated_at=now)
    h.coord.store.apply_fill(exec_id=fill.exec_id, order=row, quantity=2,
                             price=Decimal(str(fill.price)), executed_at=fill.executed_at, at=now)
    h.coord.store.log(now, "OPERATOR_EXECUTION_ATTRIBUTED", idea_id="p1:open",
                      exec_id=fill.exec_id, quantity=2, price=str(fill.price), status="APPLIED")
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 0, "p2:open": 2}
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED and held(h) == 2
    assert _stop_of(h, "p2:open") == []
    opened_ = h.coord.store.exceptions(open_only=True)
    assert [e.kind for e in opened_ if e.idea_id == "p2:open" and e.kind in WITHOUT]
    [flat] = [e for e in opened_ if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert flat.idea_id == "p1:open" and flat.detail.startswith(
        f"The idea p1:open is flat; the order {REF} for 2 may still execute")
    h.coord.close()


def _a2_b3(tmp_path):
    """Idea A (p1) holds 2 and idea B (p2) holds 3 in one contract, each with its stop."""
    from decimal import Decimal

    from execution_harness import open_action

    from tradingbot.models import MockPolicy
    h = harness(tmp_path)
    opened(h)
    h.coord.policy = MockPolicy(quantity=3, quantity_per_add=2, max_notional_usd=Decimal(1000))
    assert h.execute("p2", open_action(entry="50.02", stop="47.29", target="55.73")) \
        .filled_quantity == 3
    assert _stop_of(h, "p1:open") == [2] and _stop_of(h, "p2:open") == [3]
    return h


def _hand_sale_attributed_to_a(h, quantity: int, ref: str) -> None:
    """The operator sells ``quantity`` by hand; after the window has cut the cover, the sale is
    attributed to idea A (worker B's applied attribution, written as B writes it: the ledger fill
    of the broker's own execution for A and its OPERATOR_EXECUTION_ATTRIBUTED row, status
    APPLIED; then B's upkeep of the idea it changed)."""
    from decimal import Decimal

    from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
    from tradingbot.execution.store import OrderRow, Role
    contract = h.broker.resolve(INSTRUMENT_ZZQ)
    h.broker.submit(OrderIntent(order_ref=ref, contract=contract, side=OrderSide.SELL,
                                quantity=quantity, order_type=OrderType.MKT))
    for _ in range(3):  # the reconciliation window confirms the lower position
        quote_now(h)
        cycle(h)
    [fill] = [f for f in h.broker.executions() if f.order_ref == ref]
    now = h.clock.now()
    row = OrderRow(order_ref=ref, intent_ref=ref, idea_id="p1:open", role=Role.EXIT,
                   symbol=SYMBOL, contract_key=contract.contract_key, side="SELL",
                   quantity=quantity, order_type="MKT", status="Filled", updated_at=now)
    h.coord.store.apply_fill(exec_id=fill.exec_id, order=row, quantity=quantity,
                             price=Decimal(str(fill.price)), executed_at=fill.executed_at, at=now)
    h.coord.store.log(now, "OPERATOR_EXECUTION_ATTRIBUTED", idea_id="p1:open",
                      exec_id=fill.exec_id, quantity=quantity, price=str(fill.price),
                      status="APPLIED")
    h.coord._maintain_protection("p1:open")


def test_r5_shared_contract_a_hand_sale_attributed_to_the_other_idea_full(tmp_path):
    """DECIDED 64: A holds 2, B holds 3; the operator sells 2 by hand (for A). The broker holds 3
    against a ledger of 5: once the window confirms it, the cover rule shares the 3 in idea
    order (A 2, B 1) and B's stop is cut to 1 (B's alert opens). The sale is attributed to A: A is
    flat and its stop cancelled; the broker and the ledger agree (3), and B's stop is back at
    exactly the 3 B holds; B's alert resolves."""
    h = _a2_b3(tmp_path)
    _hand_sale_attributed_to_a(h, 2, "MANUAL-inv-rowan-1")
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 0, "p2:open": 3}
    assert _stop_of(h, "p1:open") == [] and _stop_of(h, "p2:open") == [3] and held(h) == 3
    assert not [e for e in h.coord.store.exceptions(open_only=True) if e.kind in WITHOUT]
    h.coord.close()


def test_r5_shared_contract_a_hand_sale_attributed_to_the_other_idea_partial(tmp_path):
    """DECIDED 64, the partial case: A 2, B 3; a hand sale of 1 (for A). The window cuts B's
    cover to 2 (the broker's 4 shared A 2, B 2). Attributed to A: A holds 1 and its stop is
    resized to 1; B's stop is back at exactly its 3; no without-a-stop alert stays open."""
    h = _a2_b3(tmp_path)
    _hand_sale_attributed_to_a(h, 1, "MANUAL-inv-rowan-2")
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert {p.idea_id: p.quantity for p in h.coord.ledger()} == {"p1:open": 1, "p2:open": 3}
    assert _stop_of(h, "p1:open") == [1] and _stop_of(h, "p2:open") == [3] and held(h) == 4
    assert not [e for e in h.coord.store.exceptions(open_only=True) if e.kind in WITHOUT]
    h.coord.close()


def test_r5_shared_contract_the_cut_is_visible_before_the_attribution(tmp_path):
    """Before the attribution the cut stop is alerted (exactly one without-a-stop record for B,
    led by what B holds without a working stop), never more than what the broker holds. B's
    UNPROTECTED_POSITION (the broker's position differs) is open beside it with the protection
    check's own text, no count of shares without a stop (review round 5)."""
    h = _a2_b3(tmp_path)
    from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-rowan-3",
                                contract=h.broker.resolve(INSTRUMENT_ZZQ), side=OrderSide.SELL,
                                quantity=2, order_type=OrderType.MKT))
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert _stop_of(h, "p2:open") == [1] and _stop_of(h, "p1:open") == [2]
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.idea_id == "p2:open" and e.kind == HELD_WITHOUT_WORKING_STOP]
    assert rec.detail.startswith("2 of 3 ZZQ held by p2:open WITHOUT a working stop")
    [unp] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.idea_id == "p2:open" and e.kind == UNPROTECTED_POSITION]
    assert unp.detail.startswith("ledger holds 3") and "WITHOUT a working stop" not in unp.detail
    h.coord.close()
