"""Rule R and the two operator releases: the corrections after the round-5 review."""

# (Comments, not strings: tests/_decision_corpus.py reads every string literal as a post.)
#
# The independent review of the joined change and the acceptance runs found a few defects of the
# default exit mode. Each test below pins one correction and failed on the commit before it:
#
# * the attribution's position cap is read again inside its transaction (review section 3): two
#   requests that each pass alone and together would move the ledger past the broker's position
#   are not both applied;
# * the alert's identity (review section 4; acceptance F1 and O3): HELD_WITHOUT_WORKING_STOP is
#   the whole class, opened, updated and resolved only at the end of the cycle. An idea whose
#   stop covers what it holds has no record of the class, even while the broker's position
#   differs; one stretch without a stop is one record, across a stop placed and cancelled again
#   in one cycle, the protection check's switch at a hidden fill, and a restart. Records are
#   counted across kinds: any open record that states the alert's lead counts;
# * the alert's text in a contract ideas share (review section 5; DECIDED 61, point 3): the alert
#   of the idea whose stop was cut names every other idea's exit in the contract, on the same
#   side, that may still sell, with its ref and quantity, and never says that no order of the
#   bot's may still sell the shares while one may;
# * the owner's DECIDED 66 (review R-1): a later publisher exit refused (or halted, or never
#   sent) does not supersede the held-back exit; only one actually submitted does. Both branches,
#   across a restart between the proof and the submission and with the later close delivered
#   again; in every branch the broker receives one order under the original's ref, at most one
#   under its replacement's, and nothing else for that exit;
# * acceptance N-1 (must-fix 2 for the bot's other working orders): in a contract ideas share the
#   alert also counts every idea's working stops and targets; it says how many the broker holds,
#   how many the bot's working orders there may still sell, and so how many could be sold by
#   hand without one of them selling too; "No order of the bot's may still sell them" only when
#   that covers every share without a stop; and, the broker below the ledger, the attribution.
#
# SimBroker (strict), invented ticker ZZQ, invented levels and wording only, no network.

from __future__ import annotations

import threading
from contextlib import contextmanager
from decimal import Decimal

import pytest
from execution_harness import INSTRUMENT, Harness, action, open_action
from test_exit_resend_hidden_original import REF, RREF, quote_now
from test_rule_r_reduce import _reduce_hidden, _two_ideas
from test_rule_r_release_seams import a2_b3, cycle, held, stop_of, withheld
from test_rule_r_release_seams import hand_sale as market_sale

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
from tradingbot.execution.coordinator import ExecutionCoordinator, order_ref_for
from tradingbot.execution.sim_broker import SimBroker, SimulatedCrash
from tradingbot.execution.store import IntentState
from tradingbot.models import Action, MockPolicy

SYMBOL = "ZZQ"
NOTE = "invented: the avocet desk checked every client"
OP = "inv-op-avocet"


def harness(tmp_path) -> Harness:
    return Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                               max_notional_usd=Decimal(1000)))


def opened(h, idea: str, qty: int) -> None:
    h.coord.policy = h.coord.policy.model_copy(update={"quantity": qty})
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute(idea, open_action(entry="50.02", stop="47.29", target="55.73"))
    assert out.filled_quantity == qty


def manual(h, ref: str, side: OrderSide, qty: int) -> str:
    # The operator's own order at the broker (not under the bot's prefix), filled at once.
    h.broker.script_next_submit("REST")
    h.broker.submit(OrderIntent(order_ref=ref, contract=h.broker.resolve(INSTRUMENT), side=side,
                                quantity=qty, order_type=OrderType.LMT,
                                limit_price=Decimal("49.98" if side == OrderSide.SELL
                                                    else "50.02")))
    h.broker.fill(ref, qty)
    [ex] = [f.exec_id for f in SimBroker.executions(h.broker) if f.order_ref == ref]
    return ex


def attribute(h, idea: str, execs: dict[str, int], rid: str):
    return S.attribute_executions(h.coord, request_id=rid, idea_id=idea, executions=execs,
                                  confirmation=cat.attribute_phrase(idea, execs), note=NOTE,
                                  operator=OP)


def broker_held(h) -> int:
    return sum(p.quantity for p in SimBroker.positions(h.broker) if p.contract.symbol == SYMBOL)


def ledger(h) -> int:
    return sum(p.quantity for p in h.coord.ledger())


# ================================================ K4.2: the position cap read again inside
#
# The review's example: the broker holds 4, the ledger 5, one hand execution E1 of 2. Requests
# "A: E1=1" and "B: E1=1" each pass alone (5 - 1 = 4, not past the broker's 4) and together pass
# the execution's sum cap (1 + 1 <= 2). Both reach the applying transaction after their checks;
# the second to take the store's write lock reads the ledger the first moved and is refused
# ATTRIBUTION_NOT_SUPPORTED_BY_POSITION. Before: both applied, the ledger ended at 3, past the
# broker's 4.


def test_k4_two_concurrent_attributions_never_move_the_ledger_past_the_broker(tmp_path):
    h = harness(tmp_path)
    opened(h, "pa", 2)
    opened(h, "pb", 3)
    # An idea in another contract: its holding is no part of this contract's ledger.
    h.coord.policy = h.coord.policy.model_copy(update={"quantity": 2})
    h.broker.set_quote("ZZR", "49.98", "50.02")
    assert h.execute("q1", open_action(entry="50.02", stop="47.29", target="55.73",
                                       symbol="ZZR")).filled_quantity == 2
    e1 = manual(h, "MANUAL-inv-avocet-1", OrderSide.SELL, 2)  # the broker: 5 - 2 = 3
    manual(h, "MANUAL-inv-avocet-2", OrderSide.BUY, 1)  # the broker: 4
    assert (broker_held(h), ledger(h)) == (4, 7)
    store = h.coord.store
    real = store.tx_immediate
    arrived = threading.Semaphore(0)
    go = threading.Event()

    @contextmanager
    def gated():
        # Each request has passed every check made before the transaction; it waits here until
        # the other one has too, then both race for the write lock.
        arrived.release()
        assert go.wait(10)
        with real() as c:
            yield c

    store.tx_immediate = gated
    results: dict[str, object] = {}

    def run(idea, rid):
        results[idea] = attribute(h, idea, {e1: 1}, rid)

    try:
        ta = threading.Thread(target=run, args=("pa:open", "inv-rq-avocet-a"))
        ta.start()
        assert arrived.acquire(timeout=10)  # A passed its checks; B's run only now
        tb = threading.Thread(target=run, args=("pb:open", "inv-rq-avocet-b"))
        tb.start()
        assert arrived.acquire(timeout=10)
        go.set()
        ta.join(30)
        tb.join(30)
    finally:
        store.tx_immediate = real
    outcomes = sorted((r.status, r.reasons) for r in results.values())
    assert [s for s, _ in outcomes] == ["APPLIED", "REFUSED"], outcomes
    reason = outcomes[1][1][0]
    assert reason.startswith("ATTRIBUTION_NOT_SUPPORTED_BY_POSITION:ledger=4,after=3,broker=4"), \
        reason
    assert ledger(h) - h.coord.store.position("q1:open").quantity == 4 == broker_held(h)
    assert store.attributed_quantity(e1) == 1
    # Each request alone: the same request for the other idea, now, is refused before the lock.
    loser = next(i for i, r in results.items() if r.status == "REFUSED")
    again = attribute(h, loser, {e1: 1}, "inv-rq-avocet-c")
    assert again.status == "REFUSED" and any(
        r.startswith("ATTRIBUTION_NOT_SUPPORTED_BY_POSITION") for r in again.reasons)
    h.coord.close()


# ================================================ K1: the alert's identity
#
# What counts as "the alert" when records are counted: every open record of the idea that is of
# the class, or that states its lead ("<n> of <held> ... WITHOUT a working stop (the bot's stop
# covers <s>)", as UNPROTECTED_POSITION's text did before this round). Counting kinds' raises
# alone missed the switch from one kind to the other.

LEAD = "WITHOUT a working stop (the bot's stop covers"


def alert_ids(h, idea="p1:open") -> set[int]:
    return {e.id for e in h.coord.store.exceptions(open_only=True) if e.idea_id == idea
            and (e.kind in C.WITHOUT_STOP_KINDS or LEAD in e.detail)}


def test_k1_a_stop_covering_what_is_held_has_no_alert_while_the_position_differs(tmp_path):
    # Acceptance F1, the owner's shared contract: A holds 2 and B 3, each with its stop; a hand
    # sale of 2, not attributed yet. Until the window confirms the lower position both stops
    # cover what each idea holds: no record of the class for either (before: UNPROTECTED_POSITION
    # was of the class and was open for both). UNPROTECTED_POSITION is left as main raises it:
    # open for both, blocking, its own text with no count of shares without a stop, and the
    # protection reported UNPROTECTED.
    h = a2_b3(tmp_path)
    market_sale(h, 2)
    cycle(h)
    open_ = h.coord.store.exceptions(open_only=True)
    for idea, holds in (("p1:open", 2), ("p2:open", 3)):
        assert stop_of(h, idea) == holds
        assert not [e for e in open_ if e.idea_id == idea and e.kind in C.WITHOUT_STOP_KINDS]
        assert not alert_ids(h, idea)
        [unp] = [e for e in open_ if e.idea_id == idea and e.kind == C.UNPROTECTED_POSITION]
        assert unp.detail.startswith(f"ledger holds {holds} ({holds} not committed to exits); "
                                     f"working stop covers {holds}")
        assert "BROKER_POSITION_DIFFERS" in unp.detail and "WITHOUT" not in unp.detail
        assert h.coord._protection(idea) == "UNPROTECTED"
    assert C.UNPROTECTED_POSITION in C.INSTRUMENT_BLOCKING_KINDS
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("p7", open_action(entry="50.02", stop="47.29", target="55.73"))
    assert out.state == IntentState.REFUSED and not out.filled_quantity
    assert any(r.startswith("INSTRUMENT_BLOCKED_UNPROTECTED_POSITION") for r in out.reasons)
    h.coord.close()


def _replacement_rests(h) -> None:
    # The one replacement rests at the broker when it is sent (its fill is a later event).
    real = h.broker.submit

    def submit(order, children=()):
        if order.order_ref == RREF:
            h.broker.script_next_submit("REST")
        return real(order, children)
    h.broker.submit = submit


@pytest.mark.parametrize("restart", [False, True])
def test_k1_the_original_s_end_and_its_replacement_in_one_cycle_are_one_record(tmp_path,
                                                                             restart):
    # Acceptance O3: the held-back close's end is proven and, in the same cycle, its stop is
    # placed again (the check confirms it) and then cancelled by the replacement's netting; the
    # replacement rests. One stretch without a stop: one record, from the first cycle to the
    # replacement's fill (before: the stop's confirmation resolved the alert mid-cycle and the
    # end of the cycle opened a second one). With restarts inside the stretch, the same record
    # (the first one early enough for the window to fill again before the end is proven).
    h, w = withheld(tmp_path)
    _replacement_rests(h)
    seen = set(alert_ids(h))
    assert len(seen) == 1
    if restart:
        w.restart()
        _replacement_rests(h)
        w.cancel_mode = "fail"  # still held back: the bot's own cancels do not reach it
        for _ in range(3):
            cycle(h)
            seen |= alert_ids(h)
        w.cancel_mode = None
    h.broker.cancel(REF)  # by hand at the broker; its terminal row shows
    for _ in range(6):
        cycle(h)
        seen |= alert_ids(h)
        if h.coord.intent(RREF) is not None:
            break
    rows = h.coord.store.journal()
    [placed] = [e for e in rows if e.event == "PROTECTIVE_STOP_REPLACE_SUBMIT"]
    [recorded] = [e for e in rows if e.event == C.EXIT_REPLACEMENT_RECORDED]
    assert placed.at == recorded.at  # the stop back and the replacement in one cycle
    assert h.coord.intent(RREF).state == IntentState.WORKING and stop_of(h) == 0
    if restart:
        w.restart()
        _replacement_rests(h)
    for _ in range(2):
        cycle(h)
        seen |= alert_ids(h)
    assert len(seen) == 1 and alert_ids(h) == seen
    h.broker.fill(RREF)
    cycle(h)
    assert not alert_ids(h) and len(seen) == 1
    assert len([e for e in h.coord.store.exceptions()
                if e.kind == C.HELD_WITHOUT_WORKING_STOP]) == 1
    h.coord.close()


@pytest.mark.parametrize("restart_at", [None, 6, 11])
def test_k1_the_switch_at_a_hidden_fill_keeps_one_record_for_the_stretch(tmp_path, restart_at):
    # The REDUCE case (acceptance V5): the alert opens at the first cycle (the reduce commits 1 of
    # 2); the reduce fills hidden at sync 9, so the broker's position differs and the protection
    # check opens UNPROTECTED_POSITION; the window cuts the remaining share's stop at sync 11; the
    # fill is reported at sync 13 and the stop comes back. One record from the first cycle until
    # the stop covers what is held (before: the alert was resolved at sync 9 and
    # UNPROTECTED_POSITION, led by the count, took its place). A restart before the fill or after
    # the cut keeps the same record.
    h, w = _reduce_hidden(tmp_path)
    seen: set[int] = set()
    back = None
    for k in range(1, 21):
        if k == 9:
            w.fill(w.original().broker_order_id)
        if k == 13:
            w.hidden.clear()
        cycle(h)
        now = alert_ids(h)
        seen |= now
        if k < 13:
            assert len(now) == 1, (k, now)
        if k >= 9 and k < 13:
            [unp] = [e for e in h.coord.store.exceptions(open_only=True)
                     if e.kind == C.UNPROTECTED_POSITION]
            assert LEAD not in unp.detail
        if k == 11 or (restart_at == 11 and k == 12):
            assert stop_of(h) == 0
        if restart_at == k:
            w.restart()
        if k >= 13 and not now:
            back = k
            break
    assert back is not None and stop_of(h) == 1 and h.coord.ledger()[0].quantity == 1
    assert len(seen) == 1
    assert len([e for e in h.coord.store.exceptions()
                if e.kind == C.HELD_WITHOUT_WORKING_STOP]) == 1
    h.coord.close()


# ================================================ K2: the alert's text in a shared contract
#
# Acceptance run r2's shape: p1 and p2 hold 2 each in ZZQ with their stops; p1's close loses its
# acknowledgement, is hidden by the broker and held back under rule R; it fills, still hidden, at
# sync 9 (the broker holds p2's 2 against a ledger of 4). Once the window confirms the lower
# position p2's stop is cut (p1's close still counts first). p2's alert must not invite a hand
# sale: if p1's close were in fact live (another seller having sold), selling p2's 2 by hand
# would leave the account short by 2. Before: "No order of the bot's may still sell them:
# protect or exit them by hand."


def _alert(h, idea):
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.idea_id == idea and e.kind == C.HELD_WITHOUT_WORKING_STOP]
    return rec.detail


def test_k2_the_cut_ideas_alert_names_the_other_ideas_exit_that_may_still_sell(tmp_path):
    h, w = _two_ideas(tmp_path)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    texts = {}
    for k in range(1, 13):
        if k == 9:
            w.fill(w.original().broker_order_id)
        cycle(h)
        if stop_of(h, "p2:open") == 0:
            texts[k] = _alert(h, "p2:open")
    assert sorted(texts) == [11, 12]
    for text in texts.values():
        assert text.startswith("2 of 2 ZZQ held by p2:open WITHOUT a working stop (the bot's "
                               "stop covers 0)")
        assert "No order of the bot's may still sell" not in text
        assert (f"2 may still be sold by: {REF} (2 unfilled, outcome unknown: never sent again "
                "under its ref; an exit of p1:open, which shares this contract)") in text
        assert "short by up to 2" in text and "not safe to sell by hand either" in text
        assert ("In this contract the broker holds 2 ZZQ; the bot's working orders there, of "
                "every idea, may still sell 2 of them (stops and targets: none; exits: 2), so 0 "
                "could be sold by hand") in text
        [unp] = [e for e in h.coord.store.exceptions(open_only=True)
                 if e.idea_id == "p2:open" and e.kind == C.UNPROTECTED_POSITION]
        assert "No order of the bot's" not in unp.detail and LEAD not in unp.detail
    own = _alert(h, "p1:open")  # p1's own alert names its close once, as its own
    assert own.count(f"{REF} (") == 1 and "which shares this contract" not in own
    h.coord.close()


def test_k2_only_exits_of_the_same_contract_and_side_that_may_still_sell_are_named(tmp_path):
    # p1 and p2 hold 2 each in ZZQ, q1 holds 2 in another contract (ZZR). p2 reduces by 1 (it
    # fills: an exit that can no longer sell) and a close of p2 is halted (never sent); then p1,
    # p2 and q1 each place a close that rests.
    # p1's alert names its own close, and p2's resting close as another idea's in the contract;
    # never q1's (another contract) nor p2's filled reduce. p2's names p1's likewise.
    h = harness(tmp_path)
    opened(h, "p1", 2)
    opened(h, "p2", 2)
    h.broker.set_quote("ZZR", "49.98", "50.02")
    assert h.execute("q1", open_action(entry="50.02", stop="47.29", target="55.73",
                                       symbol="ZZR")).filled_quantity == 2
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    red = h.execute("r2", action("reduce2", Action.REDUCE, idea="p2:open", fraction="0.5"))
    assert red.state == IntentState.FILLED
    h.halt()  # an exit that ended unsent (halted): it can no longer sell either
    stopped = h.execute("r3", action("close3", Action.CLOSE, idea="p2:open"))
    assert stopped.state == IntentState.HALTED
    h.unhalt()
    refs = {}
    for idea, src, sym in (("p1:open", "c1", SYMBOL), ("p2:open", "c2", SYMBOL),
                           ("q1:open", "c3", "ZZR")):
        h.broker.set_quote(sym, "49.98", "50.02")
        h.broker.script_next_submit("REST")
        out = h.execute(src, action(f"close{src}", Action.CLOSE, idea=idea, symbol=sym))
        assert out.state == IntentState.WORKING
        refs[idea] = out.order_ref
    h.clock.advance(5)
    h.coord.recover()
    p1, p2 = _alert(h, "p1:open"), _alert(h, "p2:open")
    assert (f"{refs['p1:open']} (2 unfilled, resting at the broker); {refs['p2:open']} (1 "
            "unfilled, resting at the broker; an exit of p2:open, which shares this contract)") \
        in p1
    assert f"{refs['p1:open']} (2 unfilled, resting at the broker; an exit of p1:open" in p2
    for text in (p1, p2):
        assert refs["q1:open"] not in text and red.order_ref not in text
        assert stopped.order_ref not in text
    assert "which shares this contract" not in _alert(h, "q1:open")
    h.coord.close()


def test_k2_an_exit_the_store_counts_is_named_once(tmp_path, monkeypatch):
    # An exit of another idea can be both resting (the store counts it) and listed among the
    # exits that may still work after their end (an unconfirmed cancel of a revived or surplus
    # order keeps the intent working): it is named once, with the quantity counted once.
    h = harness(tmp_path)
    opened(h, "p1", 2)
    opened(h, "p2", 2)
    refs = {}
    for idea, src in (("p1:open", "c1"), ("p2:open", "c2")):
        h.broker.set_quote(SYMBOL, "49.98", "50.02")
        h.broker.script_next_submit("REST")
        out = h.execute(src, action(f"close{src}", Action.CLOSE, idea=idea))
        assert out.state == IntentState.WORKING
        refs[idea] = out.order_ref
    real = h.coord._maybe_live_exits

    def live(**kw):
        out = dict(real(**kw))
        if kw.get("idea_id") in (None, "p1:open"):
            out[refs["p1:open"]] = (2, "its cancel is unconfirmed", True)
        return out
    monkeypatch.setattr(h.coord, "_maybe_live_exits", live)
    h.clock.advance(5)
    h.coord.recover()
    text = _alert(h, "p2:open")
    assert text.count(f"{refs['p1:open']} (") == 1
    h.coord.close()


def test_k2_another_ideas_settled_exit_not_proven_ended_is_named(tmp_path):
    # p1's close never reached the broker, is held back and settled NOT_AT_BROKER by the
    # operator: it counts until the broker proves its end (it never can: no order exists), so it
    # may still sell in the bot's view. p2's own close rests: p2's alert names p1's settled
    # close as well, as another idea's exit in the contract.
    h, _w = _two_ideas(tmp_path)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    for _ in range(4):
        cycle(h)
    res = S.settle_intent(h.coord, request_id="inv-rq-avocet-s", order_ref=REF,
                          outcome="NOT_AT_BROKER",
                          confirmation=cat.settle_phrase(REF, "NOT_AT_BROKER"), note=NOTE,
                          operator=OP)
    assert res.status == "APPLIED", res.reasons
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    h.broker.script_next_submit("REST")
    out = h.execute("c2", action("close2", Action.CLOSE, idea="p2:open"))
    assert out.state == IntentState.WORKING
    cycle(h)
    text = _alert(h, "p2:open")
    assert (f"{REF} (2 unfilled, settled by you; the broker has not shown that it ended; an "
            "exit of p1:open, which shares this contract)") in text
    h.coord.close()


# ================================================ DECIDED 66: only a submitted later exit supersedes

C2 = order_ref_for("c9", 1, "close9")


def per_ref(h) -> dict[str, int]:
    out: dict[str, int] = {}
    for o in SimBroker.all_orders(h.broker):
        out[o.order_ref] = out.get(o.order_ref, 0) + 1
    return out


def later_close(h):
    quote_now(h)
    return h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))


def _crash_before_the_replacement_is_sent(monkeypatch) -> None:
    # The process dies after EXIT_REPLACEMENT_RECORDED is written, before the submission.
    real = ExecutionCoordinator._submit_exit
    armed = {"on": True}

    def submit_exit(self, intent, order):
        if intent.order_ref == RREF and armed["on"]:
            armed["on"] = False
            raise SimulatedCrash("invented: the process dies before the replacement is sent")
        return real(self, intent, order)
    monkeypatch.setattr(ExecutionCoordinator, "_submit_exit", submit_exit)


@pytest.mark.parametrize("restart", [False, True])
def test_d66_a_refused_later_close_leaves_the_original_its_one_replacement(tmp_path,
                                                                         monkeypatch, restart):
    # Branch a. CLOSE c1 held back; the publisher's CLOSE c9 refused because of it (and
    # delivered again: nothing); the operator cancels c1 at the broker, its row shows: its end
    # is proven, and c1's ONE replacement goes and closes the position. With a restart between
    # the proof and the submission (the process dies once the replacement is written ahead): it
    # is sent once, after the restart. c9 stays refused and is never sent; its alert resolves
    # with the idea flat, its EXIT_NOT_NETTED (to acknowledge) says it was not sent.
    if restart:
        _crash_before_the_replacement_is_sent(monkeypatch)
    h, w = withheld(tmp_path)
    late = later_close(h)
    assert late.state == IntentState.REFUSED and late.order_ref == C2
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in late.reasons)
    assert later_close(h).state == IntentState.REFUSED  # a duplicate delivery: nothing
    h.broker.cancel(REF)
    if restart:
        with pytest.raises(SimulatedCrash):
            cycle(h)
        assert h.coord.intent(RREF).attempts == 0
        w.restart()
    for _ in range(3):
        cycle(h)
    assert later_close(h).state == IntentState.REFUSED  # delivered again after the proof
    assert h.coord.intent(RREF).state == IntentState.FILLED and held(h) == 0
    refs = per_ref(h)
    assert refs[REF] == 1 and refs[RREF] == 1 and C2 not in refs and RREF + ".R1" not in refs
    assert not [e for e in h.coord.store.journal(REF) if e.event == C.EXIT_REPLACEMENT_NOT_SENT]
    assert h.coord.intent(C2).state == IntentState.REFUSED
    open_ = {e.kind: e for e in h.coord.store.exceptions(open_only=True) if e.order_ref == C2}
    assert C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT not in open_
    assert open_["EXIT_NOT_NETTED"].detail.startswith("CLOSE 2 not sent")
    h.coord.close()


@pytest.mark.parametrize("shape", ["close_after_the_end", "reduce_beside"])
def test_d66_a_submitted_later_exit_supersedes_the_original(tmp_path, shape):
    # Branch b, the two shapes the code reaches. (1) CLOSE c1 held back; the operator cancels it
    # at the broker; a restart (between the proof and the submission: the window starts again,
    # so the replacement waits for it); the next cycle proves c1's end; before the window is
    # complete the publisher's CLOSE c9 arrives: nothing counts beside it any more, it is sent
    # and fills. (2) REDUCE c1 of 1 held back; the publisher's REDUCE c9 of 1 fits beside it and
    # is sent; then c1's end is proven. Either way c9 was submitted: c1 is SUPERSEDED, no
    # replacement, the operator told once ("that exit decides"), protection reconciled. A
    # duplicate delivery of c9 sends nothing.
    if shape == "close_after_the_end":
        h, w = withheld(tmp_path)
        h.broker.cancel(REF)
        w.restart()
        cycle(h)
        assert h.coord.intent(REF).state == IntentState.CANCELLED and stop_of(h) == 2
        assert h.coord.intent(RREF) is None
        late = later_close(h)
        assert late.state == IntentState.FILLED and held(h) == 0
    else:
        h, w = withheld(tmp_path, Action.REDUCE)
        quote_now(h)
        late = h.execute("c9", action("close9", Action.REDUCE, idea="p1:open", fraction="0.5"))
        assert late.state == IntentState.FILLED and held(h) == 1
        h.broker.cancel(REF)
    assert h.execute("c9", action("close9", late.action, idea="p1:open",
                                  fraction=None if shape == "close_after_the_end" else "0.5")
                     ).duplicate
    for _ in range(3):
        cycle(h)
    [row] = [e for e in h.coord.store.journal(REF) if e.event == C.EXIT_REPLACEMENT_NOT_SENT]
    assert row.detail["why"] == C.SUPERSEDED and h.coord.intent(RREF) is None
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.EXIT_REPLACEMENT_NOT_SENT]
    assert f"was sent since ({C2}): that exit decides" in rec.detail
    refs = per_ref(h)
    assert refs[REF] == 1 and refs[C2] == 1 and RREF not in refs
    want = 0 if shape == "close_after_the_end" else 1
    assert held(h) == want and stop_of(h) == want and not alert_ids(h)
    h.coord.close()


@pytest.mark.parametrize("restart", [False, True])
def test_d66_a_close_refused_beside_a_held_back_reduce(tmp_path, monkeypatch, restart):
    # Branch c. REDUCE c1 of 1 (of 2) held back; the publisher's CLOSE c9 is refused beside it
    # (1 + 2 > 2) and delivered again (nothing); c1's end is proven: its replacement goes for
    # min(unfilled 1, held 2) = 1 and fills. Afterwards the bot holds 1 with its stop for 1 and
    # no alert; the publisher is flat. What the operator sees of c9: its EXIT_NOT_NETTED (to
    # acknowledge: "CLOSE 2 not sent"); its EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT resolved once
    # nothing counted beside the stop any more. The same across a restart between the proof and
    # the submission.
    if restart:
        _crash_before_the_replacement_is_sent(monkeypatch)
    h, w = withheld(tmp_path, Action.REDUCE)
    late = later_close(h)
    assert late.state == IntentState.REFUSED
    assert later_close(h).state == IntentState.REFUSED
    refused = [e for e in h.coord.store.exceptions(open_only=True)
               if e.order_ref == C2 and e.kind == C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    assert len(refused) == 1
    h.broker.cancel(REF)
    if restart:
        with pytest.raises(SimulatedCrash):
            cycle(h)
        w.restart()
    for _ in range(3):
        cycle(h)
    r1 = h.coord.intent(RREF)
    assert r1.quantity == 1 and r1.state == IntentState.FILLED
    assert held(h) == 1 and h.coord.ledger()[0].quantity == 1 and stop_of(h) == 1
    assert not alert_ids(h)
    refs = per_ref(h)
    assert refs[REF] == 1 and refs[RREF] == 1 and C2 not in refs and RREF + ".R1" not in refs
    open_ = {e.kind: e for e in h.coord.store.exceptions(open_only=True) if e.order_ref == C2}
    assert set(open_) == {"EXIT_NOT_NETTED"}
    assert open_["EXIT_NOT_NETTED"].detail.startswith("CLOSE 2 not sent")
    assert h.coord.intent(C2).state == IntentState.REFUSED
    h.coord.close()


def test_d66_another_ideas_submitted_exit_supersedes_nothing(tmp_path):
    # p1 and p2 hold 2 each in ZZQ. p1's close is held back (placed, hidden, its cancels fail);
    # p2's own close is sent and fills beside it (the account check counts p1's close: 2 + 2 is
    # within the 4 held). Only a later exit of the SAME idea supersedes: once p1's close is
    # proven ended, its one replacement goes and flattens p1.
    from test_exit_resend_hidden_original import lost_ack_close
    h, w = _two_ideas(tmp_path)
    w.until_terminal = True
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    w.cancel_mode = None
    quote_now(h)
    other = h.execute("c8", action("close8", Action.CLOSE, idea="p2:open"))
    assert other.state == IntentState.FILLED
    SimBroker.cancel(h.broker, REF)  # by hand at the broker; its terminal row shows
    for _ in range(5):
        cycle(h)
    assert not [e for e in h.coord.store.journal(REF) if e.event == C.EXIT_REPLACEMENT_NOT_SENT]
    assert h.coord.intent(RREF).state == IntentState.FILLED and held(h) == 0
    refs = per_ref(h)
    assert refs[REF] == 1 and refs[RREF] == 1 and refs[other.order_ref] == 1
    h.coord.close()


# ================================================ N-1: the bot's other working orders count too
#
# The owner's shared contract: A (p1) holds 2 and B (p2) 3, each with its stop and target; a hand
# sale, not attributed yet. Once the window confirms the lower position B's stop is resized (to 1
# after a sale of 2, to 2 after a sale of 1); A's stop stays 2. The bot's stops then cover all the
# broker holds, so selling B's "uncovered" shares by hand would leave the stops above the
# position. Before: B's alert said "No order of the bot's may still sell them: protect or exit
# them by hand".

SENTENCE = "No order of the bot's may still sell them"


@pytest.mark.parametrize("sale", [2, 1])
def test_n1_another_ideas_stop_counts_in_what_could_be_sold_by_hand(tmp_path, sale):
    h = a2_b3(tmp_path)
    # An idea in another contract with its own stop: no part of this contract's count.
    h.coord.policy = h.coord.policy.model_copy(update={"quantity": 2})
    h.broker.set_quote("ZZR", "49.98", "50.02")
    assert h.execute("q1", open_action(entry="50.02", stop="47.29", target="55.73",
                                       symbol="ZZR")).filled_quantity == 2
    execs = market_sale(h, sale)
    seen = 0
    for _ in range(5):
        cycle(h)
        recs = [e for e in h.coord.store.exceptions(open_only=True)
                if e.idea_id == "p2:open" and e.kind == C.HELD_WITHOUT_WORKING_STOP]
        if not recs:
            continue
        seen += 1
        text = recs[0].detail
        broker = 5 - sale
        stops = stop_of(h, "p1:open") + stop_of(h, "p2:open")
        assert stops == broker  # the bot's stops cover all the broker holds
        assert SENTENCE not in text
        assert (f"In this contract the broker holds {broker} ZZQ; the bot's working orders "
                f"there, of every idea, may still sell {broker} of them (stops and targets: "
                f"p1:open 2, p2:open {3 - sale}; exits: 0), so 0 could be sold by hand without "
                "an order of the bot's selling them too: selling more by hand can leave the "
                "account short") in text
        assert (f"The broker holds {broker} where the ledger of this contract's ideas holds 5: "
                "if you sold by hand, attribute that sale by its execution id to the idea it "
                f"was for ({cat.attribute_hint('<idea>')}) rather than selling again") in text
    assert seen >= 2
    assert attribute(h, "p1:open", execs, "inv-rq-avocet-n1").status == "APPLIED"
    for _ in range(2):
        cycle(h)
    assert not [e for e in h.coord.store.exceptions(open_only=True)
                if e.kind == C.HELD_WITHOUT_WORKING_STOP]
    h.coord.close()


def test_n1_one_idea_without_its_stop_keeps_the_sentence(tmp_path):
    # One idea, its stop and target cancelled by hand at the broker: nothing of the bot's may
    # sell its 2, and the broker holds the 2 the ledger holds. The sentence is true and stays;
    # no count of the contract is added (one idea, nothing else to count).
    h = harness(tmp_path)
    opened(h, "p1", 2)
    pos = h.coord.store.position("p1:open")
    for ref in (pos.stop_ref, pos.target_ref):
        SimBroker.cancel(h.broker, ref)
    cycle(h)
    text = _alert(h, "p1:open")
    assert text.startswith("2 of 2 ZZQ held by p1:open WITHOUT a working stop (the bot's stop "
                           "covers 0). " + SENTENCE + ": protect or exit them by hand. ")
    assert "In this contract" not in text and "if you sold by hand" not in text
    h.coord.close()


def test_n1_one_idea_the_broker_below_the_ledger(tmp_path):
    # One idea holding 2, a hand sale of 1 not attributed: once the window confirms the lower
    # position the idea's stop is cut to the 1 the broker holds. Nothing of the bot's may sell the
    # share without a stop, but it is not there to sell: no sentence; 0 could be sold by hand;
    # the attribution is named.
    h = harness(tmp_path)
    opened(h, "p1", 2)
    execs = market_sale(h, 1)
    for _ in range(4):
        cycle(h)
    assert stop_of(h, "p1:open") == 1
    text = _alert(h, "p1:open")
    assert text.startswith("1 of 2 ZZQ held by p1:open WITHOUT a working stop")
    assert SENTENCE not in text
    assert ("In this contract the broker holds 1 ZZQ; the bot's working orders there, of every "
            "idea, may still sell 1 of them (stops and targets: p1:open 1; exits: 0), so 0 could "
            "be sold by hand") in text
    assert "if you sold by hand, attribute that sale by its execution id" in text
    assert attribute(h, "p1:open", execs, "inv-rq-avocet-n1").status == "APPLIED"
    cycle(h)
    assert not [e for e in h.coord.store.exceptions(open_only=True)
                if e.kind == C.HELD_WITHOUT_WORKING_STOP]
    h.coord.close()


def test_n1_shared_contract_the_sentence_stays_where_it_is_true(tmp_path):
    # A holds 2 and B 3 with their stops; B's stop and target are cancelled by hand at the
    # broker, which still holds the 5 the ledger holds. A's stop may sell only A's 2: B's 3 could
    # all be sold by hand without an order of the bot's selling them too. The count is given (a
    # contract ideas share) and the sentence is true, so it stays.
    h = a2_b3(tmp_path)
    pos = h.coord.store.position("p2:open")
    for ref in (pos.stop_ref, pos.target_ref):
        SimBroker.cancel(h.broker, ref)
    cycle(h)
    text = _alert(h, "p2:open")
    assert ("In this contract the broker holds 5 ZZQ; the bot's working orders there, of every "
            "idea, may still sell 2 of them (stops and targets: p1:open 2; exits: 0), so 3 could "
            "be sold by hand without an order of the bot's selling them too. " + SENTENCE) in text
    assert "if you sold by hand" not in text
    h.coord.close()


def test_n1_nothing_is_claimed_when_the_broker_position_is_unknown(tmp_path):
    # The owner's shared contract after a hand sale of 2, B's stop resized to 1. Then a cycle in
    # which the protection check cannot read the broker's positions (the sync's own reads
    # succeed): the alert stays open with B's count, but neither the count of the contract nor
    # "No order of the bot's may still sell them" is said, since what the broker holds is unknown.
    from tradingbot.execution.broker import BrokerError
    h = a2_b3(tmp_path)
    market_sale(h, 2)
    for _ in range(4):
        cycle(h)
    assert stop_of(h, "p2:open") == 1
    real = h.broker.positions
    calls = {"n": 0}

    def positions():
        calls["n"] += 1
        if calls["n"] > 1:  # the sync's own read succeeds, every later one fails
            raise BrokerError("invented: the positions read of the bittern desk failed")
        return real()
    h.broker.positions = positions
    cycle(h, check=False)
    h.broker.positions = real
    text = _alert(h, "p2:open")
    assert text.startswith("2 of 3 ZZQ held by p2:open WITHOUT a working stop")
    assert SENTENCE not in text and "In this contract" not in text
    h.coord.close()


def test_n1_an_idea_flattened_counts_none_of_its_cancelled_stop(tmp_path):
    # A (p1) and B (p2) hold 2 each; a hand sale of 2: once the window confirms the lower
    # position the broker's 2 go to A first and B's stop is cut. The sale is attributed to A and
    # the process restarts, so B's cut stop comes back only once the window has filled again.
    # In the first cycle A is flat and its stop is cancelled: no order of A counts any more (no
    # other idea holds shares or has an order left in the contract), B's 2 could be sold by hand
    # without an order of the bot's selling them too, and the sentence is true.
    h, _w = _two_ideas(tmp_path)
    execs = market_sale(h, 2)
    for _ in range(4):
        cycle(h)
    assert stop_of(h, "p1:open") == 2 and stop_of(h, "p2:open") == 0
    assert attribute(h, "p1:open", execs, "inv-rq-avocet-n1b").status == "APPLIED"
    h.restart()
    cycle(h)
    assert stop_of(h, "p1:open") == 0 and stop_of(h, "p2:open") == 0
    text = _alert(h, "p2:open")
    assert text.startswith("2 of 2 ZZQ held by p2:open WITHOUT a working stop (the bot's stop "
                           "covers 0). " + SENTENCE)
    assert "In this contract" not in text and "if you sold by hand" not in text
    h.coord.close()
