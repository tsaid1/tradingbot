"""Rule R, decision 2 of DECIDED 61 with DECIDED 62's points 1 and 2: the late replacement."""

# (Comments, not strings: tests/_decision_corpus.py reads every string literal as a post.)
#
# A publisher exit whose acknowledgement was lost is held back under rule R (never a second
# order under its ref). Once the broker's own records prove it ended (a terminal row for every
# order sent under the ref, none listed working), the position is confirmed over the window,
# nothing that is not the bot's works on the exit side and the publisher's exit still applies,
# ONE replacement goes under ``replacement_ref`` (written ahead with EXIT_REPLACEMENT_RECORDED).
# Never a third order: not after the replacement's own lost acknowledgement, a restart, a
# duplicate delivery or a replay. An operator's applied settlement, release or attribution takes
# the exit over for good; an acknowledgement or a refused request does not.
#
# SimBroker (strict), invented ticker and levels, no network.

from __future__ import annotations

from decimal import Decimal

import pytest
from execution_harness import INSTRUMENT
from test_exit_resend_hidden_original import (
    REF,
    RREF,
    SYMBOL,
    World,
    action,
    cycle,
    harness,
    held,
    kinds,
    lost_ack_close,
    opened,
    quote_now,
    stop_or_alert,
    stops_now,
)

from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement
from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
from tradingbot.execution.coordinator import (
    EXIT_FOUND_BEFORE_RESEND,
    EXIT_REPLACEMENT_NOT_SENT,
    EXIT_REPLACEMENT_RECORDED,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    ExecutionCoordinator,
    order_ref_for,
    replacement_ref,
)
from tradingbot.execution.sim_broker import SimBroker, SimulatedCrash
from tradingbot.execution.store import UNRESOLVED_STATES, ExecutionStore, IntentState
from tradingbot.models import Action


def _withheld(tmp_path, kind=Action.CLOSE):
    """The publisher's exit: placed, acknowledgement lost, hidden while it works; the bot's cancel
    before a resend fails, so it is held back under rule R (record open)."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    if kind == Action.CLOSE:
        lost_ack_close(h, w)
    else:
        w.hidden.add(REF)
        h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
        h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    w.cancel_mode = "fail"
    for _ in range(3):
        quote_now(h)
        cycle(h)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h) and h.coord.intent(REF).attempts == 1
    w.cancel_mode = None
    return h, w


def _orders(h, ref=REF) -> int:
    return len(SimBroker.orders_with_ref(h.broker, ref))


def _cycles(h, n=4):
    for _ in range(n):
        quote_now(h)
        cycle(h)


def _not_sent(h, ref=REF) -> list[str]:
    return [e.detail["why"] for e in h.coord.store.journal(ref)
            if e.event == EXIT_REPLACEMENT_NOT_SENT]


# ------------------------------------------------------------------ sent once, after proof


@pytest.mark.parametrize("kind", [Action.CLOSE, Action.REDUCE])
def test_r2_one_replacement_after_a_broker_proven_end(tmp_path, kind):
    """The operator cancels the held-back order at the broker: its terminal row shows, so its end
    is proven by the broker. In that same sync the stop comes back, then the replacement (same
    side, the original's unfilled quantity capped at what is held, priced from a fresh quote) is
    written ahead with EXIT_REPLACEMENT_RECORDED in one transaction, then sent: the publisher's
    exit is carried out. Exactly two orders ever exist for this exit."""
    h, _w = _withheld(tmp_path, kind)
    h.broker.cancel(REF)  # by hand at the broker; the row is terminal, so it shows
    _cycles(h, 3)
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    r = h.coord.intent(RREF)
    assert r is not None and r.quantity == (2 if kind == Action.CLOSE else 1)
    assert r.side == OrderSide.SELL.value and r.action == kind
    assert _orders(h) == 1 and _orders(h, RREF) == 1 and r.attempts == 1
    journal = h.coord.store.journal()
    rec = next(e for e in journal if e.event == EXIT_REPLACEMENT_RECORDED)
    intent_row = next(e for e in journal if e.event == "INTENT_RECORDED" and e.order_ref == RREF)
    submit = next(e for e in journal if e.event == "SUBMIT" and e.order_ref == RREF)
    assert intent_row.seq == rec.seq - 1 and rec.seq < submit.seq  # one transaction, then sent
    assert rec.detail["replacement_ref"] == RREF == replacement_ref(REF)
    assert held(h) == (0 if kind == Action.CLOSE else 1)
    assert EXIT_FOUND_BEFORE_RESEND not in kinds(h) and not _not_sent(h)
    h.coord.close()


def test_r2_the_replacement_waits_for_every_proof(tmp_path):
    """Each missing piece keeps the replacement back, with EXIT_FOUND_BEFORE_RESEND saying what
    is missing: an order that is not the bot's on the exit side, then a position read that
    differs from the ledger. Once both are gone it is sent (the stop worked for what is held
    meanwhile)."""
    h, _w = _withheld(tmp_path)
    manual = OrderIntent(order_ref="MANUAL-inv-larch-1", contract=h.broker.resolve(INSTRUMENT),
                         side=OrderSide.SELL, quantity=1, order_type=OrderType.LMT,
                         limit_price=Decimal("99.31"))
    h.broker.submit(manual)
    h.broker.cancel(REF)
    _cycles(h, 3)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == EXIT_FOUND_BEFORE_RESEND]
    assert "MANUAL-inv-larch-1" in rec.detail and h.coord.intent(RREF) is None
    h.broker.cancel("MANUAL-inv-larch-1")
    real = h.broker.positions
    h.broker.positions = lambda: [p.model_copy(update={"quantity": 1}) for p in real()]
    _cycles(h, 3)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == EXIT_FOUND_BEFORE_RESEND]
    assert "differs from the ledger" in rec.detail and h.coord.intent(RREF) is None
    assert [e.event for e in h.coord.store.journal(REF)].count("EXIT_REPLACEMENT_WAITING") == 1
    h.broker.positions = real
    _cycles(h, 4)
    assert h.coord.intent(RREF).state == IntentState.FILLED and held(h) == 0
    assert EXIT_FOUND_BEFORE_RESEND not in kinds(h)
    h.coord.close()


# ------------------------------------------------------------------ never a third order


def test_r2_the_replacements_own_lost_acknowledgement_earns_no_third_order(tmp_path):
    """DECIDED 62, point 1: the replacement's acknowledgement is lost and it is hidden too: rule
    R holds it back (counted as committed, never sent again, its own record). When it then ends
    (cancelled by hand, its row shown), no third order: EXIT_REPLACEMENT_NOT_SENT says
    ALREADY_REPLACED. A duplicate delivery of the post, a replay through the broker replay and a
    restart (the journal read again) add nothing."""
    h, w = _withheld(tmp_path)
    hide = set()
    oo, ex, co = h.broker.open_orders, h.broker.executions, h.broker.completed_orders

    def reinstall():
        h.broker.open_orders = lambda: [o for o in oo() if o.broker_order_id not in hide]
        h.broker.executions = lambda since=None: [f for f in ex(since)
                                                  if f.broker_order_id not in hide]
        h.broker.completed_orders = lambda since=None: [
            o for o in co(since) if o.broker_order_id not in hide or o.status.value
            not in ("Submitted", "PreSubmitted", "PendingCancel")]
    reinstall()
    real_submit = SimBroker.submit

    def submit(order, children=()):
        if order.order_ref == RREF:
            h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
            try:
                return real_submit(h.broker, order, children)
            finally:  # placed, then hidden from every report while it works
                hide.update(o.broker_order_id
                            for o in SimBroker.orders_with_ref(h.broker, RREF))
        return real_submit(h.broker, order, children)
    h.broker.submit = submit
    h.broker.cancel(REF)
    _cycles(h, 1)
    assert h.coord.intent(RREF).state == IntentState.UNRESOLVED
    w.cancel_mode = "fail"  # the bot's cancel of the replacement fails too
    _cycles(h, 6)
    r = h.coord.intent(RREF)
    assert r.state == IntentState.UNRESOLVED and r.attempts == 1 and _orders(h, RREF) == 1
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h) and stops_now(h) == []
    w.cancel_mode = None
    SimBroker.cancel(h.broker, RREF)  # by hand: its terminal row shows (only working is hidden)
    _cycles(h, 3)
    assert h.coord.intent(RREF).state == IntentState.CANCELLED
    assert _not_sent(h, RREF) == ["ALREADY_REPLACED"] and stops_now(h) == [2]
    for attempt in range(2):
        h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))  # duplicate delivery
        h.post("c1", action("close1", Action.CLOSE, idea="p1:open"))  # replay
        w.restart()  # a new process reads the journal again
        reinstall()
        _cycles(h, 3)
    assert _orders(h) == 1 and _orders(h, RREF) == 1
    assert _orders(h, replacement_ref(RREF)) == 0
    assert h.coord.intent(replacement_ref(RREF)) is None
    assert _not_sent(h, RREF) == ["ALREADY_REPLACED"]
    h.coord.close()


CRASH_POINTS = ["recorded_row", "before_submit", "before_mark", "after_mark", "after_broker",
                "ack_row"]


@pytest.mark.parametrize("crashes", [1, 3])
@pytest.mark.parametrize("point", CRASH_POINTS)
def test_r2_a_crash_anywhere_between_the_proof_and_the_ack_sends_it_at_most_once(
        tmp_path, monkeypatch, point, crashes):
    """The process dies at ``point`` (``crashes`` times in a row, a restart after each): inside
    the write-ahead transaction (nothing recorded), after it and before the netting, before the
    attempt is counted, after it is counted and before the request, after the broker took the
    order, before its ACK row. Whatever happens,
    at most one order ever exists under the replacement ref and the publisher's exit never has a
    third; a replacement the broker took is adopted, one counted but never sent is held back
    under rule R."""
    armed = {"n": crashes}

    def hit():
        if armed["n"] > 0:
            armed["n"] -= 1
            raise SimulatedCrash(f"invented: the process dies at {point}")

    real_log, real_mark = ExecutionStore.log, ExecutionStore.mark_submitted
    real_exit, real_submit = ExecutionCoordinator._submit_exit, SimBroker.submit

    def log(self, at, event, **kw):
        if (point == "recorded_row" and event == EXIT_REPLACEMENT_RECORDED) or (
                point == "ack_row" and event == "ACK" and kw.get("order_ref") == RREF):
            hit()
        return real_log(self, at, event, **kw)

    def mark(self, order_ref, at):
        if point == "before_mark" and order_ref == RREF:
            hit()
        out = real_mark(self, order_ref, at)
        if point == "after_mark" and order_ref == RREF:
            hit()
        return out

    def submit_exit(self, intent, order):
        if point == "before_submit" and intent.order_ref == RREF:
            hit()
        return real_exit(self, intent, order)

    def submit(self, order, children=()):
        out = real_submit(self, order, children)
        if point == "after_broker" and order.order_ref == RREF:
            hit()
        return out

    monkeypatch.setattr(ExecutionStore, "log", log)
    monkeypatch.setattr(ExecutionStore, "mark_submitted", mark)
    monkeypatch.setattr(ExecutionCoordinator, "_submit_exit", submit_exit)
    monkeypatch.setattr(SimBroker, "submit", submit)
    h, w = _withheld(tmp_path)
    h.broker.cancel(REF)
    for _ in range(12):
        quote_now(h)
        try:
            cycle(h)
        except SimulatedCrash:
            w.restart()
    assert _orders(h, RREF) <= 1 and _orders(h) + _orders(h, RREF) <= 2
    r = h.coord.intent(RREF)
    if point == "recorded_row" or r is None:
        assert r is not None  # recorded at a later cycle, once the crashes stop
    assert r.attempts <= 1
    if point == "after_mark":
        # Counted, never sent: rule R holds it (nothing at the broker, its record open).
        assert _orders(h, RREF) == 0 and r.state in UNRESOLVED_STATES
        assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h) and held(h) == 2
    else:
        assert _orders(h, RREF) == 1 and r.state == IntentState.FILLED and held(h) == 0
    assert [e.event for e in h.coord.store.journal(REF)].count(EXIT_REPLACEMENT_RECORDED) == 1
    h.coord.close()


# ------------------------------------------------------------------ when it no longer applies


def test_r2_a_refused_later_exit_does_not_supersede_it(tmp_path):
    """A later publisher close arrives while the original is held back: refused beside it
    (decision 5, with the owner's alert), nothing sent. The owner's DECIDED 66: a refused later
    exit does not supersede the held-back one (before: SUPERSEDED, no replacement, neither exit
    carried out). When the original's end is proven, its one replacement goes and closes the
    position; the refused close is never sent; one order under the original's ref, one under its
    replacement's, nothing else."""
    h, _w = _withheld(tmp_path)
    late = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert late.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in late.reasons)
    h.broker.cancel(REF)
    _cycles(h, 4)
    assert not _not_sent(h) and h.coord.intent(RREF).state == IntentState.FILLED
    assert held(h) == 0 and not stops_now(h)
    assert _orders(h) == 1 and _orders(h, RREF) == 1 and _orders(h, late.order_ref) == 0
    assert h.coord.intent(late.order_ref).state == IntentState.REFUSED
    h.coord.close()


def test_r2_an_idea_flat_before_the_proof_gets_no_replacement(tmp_path):
    """The original ended while a foreign order kept the replacement back; the restored stop then
    sells the 2 (the price falls through it): the idea is flat, EXIT_REPLACEMENT_NOT_SENT says
    IDEA_FLAT, nothing is sent."""
    h, _w = _withheld(tmp_path)
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-larch-2", contract=h.broker.resolve(INSTRUMENT),
                                side=OrderSide.SELL, quantity=1, order_type=OrderType.LMT,
                                limit_price=Decimal("99.31")))
    h.broker.cancel(REF)
    _cycles(h, 2)
    assert h.coord.intent(RREF) is None and stops_now(h)
    h.broker.cancel("MANUAL-inv-larch-2")
    h.broker.set_quote(SYMBOL, "46.71", "46.75")  # through the stop
    cycle(h)
    cycle(h)
    assert h.coord.ledger()[0].quantity == 0 and held(h) == 0
    assert h.coord.intent(RREF) is None and _orders(h, RREF) == 0
    assert _not_sent(h) == ["IDEA_FLAT"]
    h.coord.close()


@pytest.mark.parametrize("how", ["settled", "release", "attribution_all", "attribution_part"])
def test_r2_operator_intervention_takes_the_exit_over_for_good(tmp_path, how):
    """DECIDED 62, point 2: an applied settlement of the exit, a release of it (worker B's
    OPERATOR_RELEASE_ATTESTED, journaled here as B writes it) or an attribution of executions to
    its idea suppresses the replacement for good, even though the broker's terminal row proves
    the end afterwards. OPERATOR_SATISFIED only when the operator completed the exit (attributed
    executions covering it); OPERATOR_TOOK_OVER otherwise."""
    h, w = _withheld(tmp_path)
    h.broker.cancel(REF)  # the row is terminal, but hidden for this test until after the step
    w.until_terminal = False
    if how == "settled":
        res = settlement.settle_intent(
            h.coord, request_id="inv-rq-sorrel-9", order_ref=REF, outcome="CANCELLED",
            confirmation=cat.settle_phrase(REF, "CANCELLED"),
            note="invented: cancelled by hand at the yarrow desk", operator="inv-op-tansy")
        assert res.status == "APPLIED", res.reasons
    elif how == "release":
        h.coord.store.log(h.clock.now(), "OPERATOR_RELEASE_ATTESTED", order_ref=REF,
                          idea_id="p1:open", status="APPLIED", request_id="inv-rq-sorrel-9")
    else:
        h.coord.store.log(h.clock.now(), "OPERATOR_EXECUTION_ATTRIBUTED", idea_id="p1:open",
                          exec_id="inv-exec-77", status="APPLIED", price="49.98",
                          quantity=2 if how == "attribution_all" else 1)
    if how != "settled":
        h.coord.store.set_state(REF, IntentState.CANCELLED, h.clock.now(),
                                reasons=["INVENTED_TAKEN_OVER"])
    w.until_terminal = True  # the terminal row shows: the end is proven by the broker
    _cycles(h, 6)
    want = "OPERATOR_SATISFIED" if how == "attribution_all" else "OPERATOR_TOOK_OVER"
    assert _not_sent(h) == [want]
    assert h.coord.intent(RREF) is None and _orders(h, RREF) == 0
    h.coord.close()


@pytest.mark.parametrize("how", ["acknowledged", "refused_settlement", "refused_release"])
def test_r2_an_acknowledgement_or_a_refused_request_is_no_takeover(tmp_path, how):
    """Acknowledging an alert, or an operator request that was refused, takes nothing over: the
    replacement goes once the end is proven."""
    h, _w = _withheld(tmp_path)
    if how == "acknowledged":
        h.coord.store.log(h.clock.now(), "OPERATOR_ACKNOWLEDGED", order_ref=REF,
                          idea_id="p1:open", status="APPLIED", request_id="inv-rq-aster-1")
    elif how == "refused_settlement":
        res = settlement.settle_intent(
            h.coord, request_id="inv-rq-aster-2", order_ref=REF, outcome="CANCELLED",
            confirmation="SETTLE something else", note="invented: a typo at the aster desk",
            operator="inv-op-tansy")
        assert res.status == "REFUSED"
    else:
        h.coord.store.log(h.clock.now(), "OPERATOR_RELEASE_ATTESTED", order_ref=REF,
                          idea_id="p1:open", status="REFUSED", request_id="inv-rq-aster-3")
    h.broker.cancel(REF)
    _cycles(h, 3)
    assert h.coord.intent(RREF).state == IntentState.FILLED and not _not_sent(h)
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["settle_replacement", "release", "attribution", "acknowledged"])
def test_r2_intervention_between_recording_and_submission(tmp_path, monkeypatch, how, restart):
    """DECIDED 62, point 2: the replacement is written ahead (EXIT_REPLACEMENT_RECORDED), then
    the process dies before it is submitted. The operator intervenes (settles the recorded
    replacement, releases the exit, attributes executions to the idea) before the next cycle,
    with or without a restart: the recorded replacement is never submitted; it ends in a
    terminal state and EXIT_REPLACEMENT_NOT_SENT says why. An acknowledgement is no
    intervention: the recorded replacement is sent."""
    real_exit = ExecutionCoordinator._submit_exit
    armed = {"on": True}

    def submit_exit(self, intent, order):
        if intent.order_ref == RREF and armed["on"]:
            armed["on"] = False
            raise SimulatedCrash("invented: the process dies before the replacement is sent")
        return real_exit(self, intent, order)

    monkeypatch.setattr(ExecutionCoordinator, "_submit_exit", submit_exit)
    h, w = _withheld(tmp_path)
    h.broker.cancel(REF)
    quote_now(h)
    with pytest.raises(SimulatedCrash):
        cycle(h)
    if restart:
        w.restart()
    r = h.coord.intent(RREF)
    assert r.state == IntentState.RECORDED and r.attempts == 0
    if how == "settle_replacement":
        res = settlement.settle_intent(
            h.coord, request_id="inv-rq-heath-1", order_ref=RREF, outcome="NOT_AT_BROKER",
            confirmation=cat.settle_phrase(RREF, "NOT_AT_BROKER"),
            note="invented: the heath desk exits by hand", operator="inv-op-tansy")
        assert res.status == "APPLIED", res.reasons
    elif how == "release":
        h.coord.store.log(h.clock.now(), "OPERATOR_RELEASE_ATTESTED", order_ref=REF,
                          idea_id="p1:open", status="APPLIED", request_id="inv-rq-heath-2")
    elif how == "attribution":
        h.coord.store.log(h.clock.now(), "OPERATOR_EXECUTION_ATTRIBUTED", idea_id="p1:open",
                          exec_id="inv-exec-81", status="APPLIED", price="49.98", quantity=1)
    else:
        h.coord.store.log(h.clock.now(), "OPERATOR_ACKNOWLEDGED", order_ref=REF,
                          idea_id="p1:open", status="APPLIED", request_id="inv-rq-heath-3")
    _cycles(h, 3)
    r = h.coord.intent(RREF)
    if how == "acknowledged":
        assert r.state == IntentState.FILLED and _orders(h, RREF) == 1 and not _not_sent(h)
    else:
        assert _orders(h, RREF) == 0 and r.attempts == 0
        assert r.state in (IntentState.REFUSED, IntentState.CANCELLED)
        assert _not_sent(h) == ["OPERATOR_TOOK_OVER"]
    h.coord.close()


# ------------------------------------------------------------------ refused, and what follows


def test_r2_a_replacement_refused_by_its_netting_is_told_and_never_tried_again(tmp_path):
    """Every cancel at this broker takes 30 s: the replacement's own netting cannot confirm the
    stop's cancel, so it is refused (nothing sent). EXIT_REPLACEMENT_NOT_SENT carries the
    refusing check's code, once; no second replacement is ever recorded; the stop comes back."""
    h, _w = _withheld(tmp_path)
    h.broker.cancel(REF)
    h.broker.pending_seconds = 30.0
    _cycles(h, 12)
    [why] = _not_sent(h)
    assert why.startswith("EXIT_NOT_NETTED:PROTECTIVE_CANCEL_UNCONFIRMED")
    assert h.coord.intent(RREF).state == IntentState.REFUSED and _orders(h, RREF) == 0
    assert [e.event for e in h.coord.store.journal(REF)].count(EXIT_REPLACEMENT_RECORDED) == 1
    assert stops_now(h) == [2] and held(h) == 2
    h.coord.close()


def test_r2_a_new_publisher_instruction_gets_its_own_decision(tmp_path):
    """DECIDED 62, point 1: a REDUCE 1 of 2 is held back, ends, and its replacement loses its
    acknowledgement too (never placed): rule R holds the replacement, counted as committed. A
    NEW publisher CLOSE is refused beside it (the outstanding 1 and this 2 exceed the 2 held,
    with the alert naming the replacement); a NEW REDUCE of 1 fits and is sent: a new original
    with its own ref, filled. Never a third order for the first REDUCE."""
    h, _w = _withheld(tmp_path, Action.REDUCE)
    h.broker.cancel(REF)
    real = h.broker.submit

    def submit(order, children=()):
        if order.order_ref == RREF:
            h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
        return real(order, children)
    h.broker.submit = submit
    _cycles(h, 3)
    r = h.coord.intent(RREF)
    assert r.state == IntentState.UNRESOLVED and _orders(h, RREF) == 0
    quote_now(h)
    close = h.execute("c8", action("close8", Action.CLOSE, idea="p1:open"))
    assert close.state == IntentState.REFUSED
    assert any(x.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") and RREF in x
               for x in close.reasons)
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    assert f"RELEASE {RREF} ABSENT_AT_BROKER_ALL_CLIENTS" in alert.detail
    quote_now(h)
    new = h.execute("c7", action("reduce7", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert new.state == IntentState.FILLED and held(h) == 1
    assert new.order_ref == order_ref_for("c7", 1, "reduce7") != RREF
    assert _orders(h) == 1 and _orders(h, replacement_ref(RREF)) == 0
    _cycles(h, 2)
    stop_or_alert(h)
    h.coord.close()
