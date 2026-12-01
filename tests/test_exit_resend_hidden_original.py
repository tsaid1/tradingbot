"""Default exit mode: the resend of an exit of unknown outcome and the surplus exit order (review
S2 and NOTE D1 of the stale-read review). The rule and the world model are described below."""

# (Kept as comments: every string literal of a test module is read as an invented post by the
# interpreter corpus of tests/_decision_corpus.py, and this prose is not one.)
#
# Default exit mode: the resend of an exit of unknown outcome, and an exit order that can only
# open the other side (review S2 and NOTE D1 of the stale-read review; the owner's words: "a hidden
# original cannot leave a second working exit beside a flat position, and repeated reconciliation
# stops adding duplicate journal rows").
#
# The rule under test (``ExecutionCoordinator._original_cancelled_before_resend`` and
# ``_cancel_surplus_exits``):
#
# * Before an exit of unknown outcome is sent again under its ref, the bot asks the broker to cancel
#   it and reads the broker again. The broker shows it now: adopted, never sent again
#   (EXIT_FOUND_BEFORE_RESEND while the idea holds a position). The broker answers that no such order
#   works and still shows nothing: sent again, except an exit seen working after its end, which is
#   never sent again. Anything else: nothing is sent (UNKNOWN_OUTCOME_EXIT_NOT_RESENT), asked again
#   after a new run of no-trace lookups, at most three times counted from the journal (then
#   EXIT_NOT_RESENT). An exit already sent the most times is held back the same way.
# * An order listed working under an exit's ref while the idea is flat, after the exit filled, beside
#   a second order under that ref, or (for a resent exit) beyond what the broker holds is cancelled
#   and the cancel confirmed by the broker's own order ids; the operator is told once
#   (SURPLUS_EXIT_ORDER). A FILLED exit is never revived. That cancel is evidence for every attempt
#   only when it ended as many orders as the exit had submissions.
#
# World model (test controls around the SimBroker, never inside the code under test): the FIRST order
# placed under the close's ref, the original, is left out of open orders, executions and completed
# orders while ``hidden`` holds the ref ("the broker shows no trace of it"); positions are never
# hidden. ``residual``: a cancel of a hidden working order is answered "not found" and does nothing
# (the one broker misbehaviour this fix cannot see through).
#
# SimBroker (strict), invented data only: the invented ticker of execution_harness, deliberately odd
# levels and invented wording.
#

from __future__ import annotations

import contextlib
import itertools
from decimal import Decimal

import pytest
from execution_harness import INSTRUMENT as INSTRUMENT_ZZQ
from execution_harness import SYMBOL, Harness, action, open_action

from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement
from tradingbot.execution.broker import (
    WORKING_STATUSES,
    AckLost,
    BrokerError,
    OrderNotFound,
    OrderSide,
    OrderStatus,
)
from tradingbot.execution.coordinator import (
    EXIT_FOUND_BEFORE_RESEND,
    EXIT_NOT_RESENT,
    EXIT_REPLACEMENT_NOT_SENT,
    EXIT_REPLACEMENT_RECORDED,
    EXIT_SEEN_AFTER_ITS_END,
    HELD_WITHOUT_WORKING_STOP,
    INSTRUMENT_BLOCKING_KINDS,
    RESEND_CANCEL_ATTEMPTS,
    RESEND_CANCEL_REQUESTED,
    RESEND_CANCEL_RESULT,
    SURPLUS_EXIT_CANCEL_ATTEMPTS,
    SURPLUS_EXIT_CANCEL_REQUESTED,
    SURPLUS_EXIT_ORDER,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    WITHOUT_STOP_KINDS,
    BrokerUnreadable,
    ExecutionCoordinator,
    _ExitMarks,
    order_ref_for,
    replacement_ref,
)
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import UNRESOLVED_STATES, IntentState
from tradingbot.models import Action, MockPolicy

STOP, TARGET = "47.29", "55.73"
FALLEN = ("46.71", "46.75")  # through the stop
REF = order_ref_for("c1", 1, "close1")
WORKING = {s.value for s in WORKING_STATUSES}
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}


# ------------------------------------------------------------------ the world

class World:
    """The broker controls of this file, reinstalled after every restart."""

    def __init__(self, h: Harness, *, residual: bool = False, until_terminal: bool = False):
        self.h, self.residual, self.until_terminal = h, residual, until_terminal
        self.hidden: set[str] = set()
        self.cancel_mode: str | None = None
        self.resend_rests = True
        self.install()

    def original(self):
        rows = self.h.broker.orders_with_ref(REF)
        return rows[0] if rows else None

    def hidden_ids(self) -> set[str]:
        o = self.original()
        if REF not in self.hidden or o is None:
            return set()
        if self.until_terminal and o.status.value not in WORKING:
            return set()
        return {o.broker_order_id}

    def install(self) -> None:
        b = self.h.broker
        oo, ex, co, cancel, submit = (b.open_orders, b.executions, b.completed_orders, b.cancel,
                                      b.submit)

        def open_orders():
            ids = self.hidden_ids()
            return [o for o in oo() if o.broker_order_id not in ids]

        def executions(since=None):
            ids = self.hidden_ids()
            return [f for f in ex(since) if f.broker_order_id not in ids]

        def completed_orders(since=None):
            ids = self.hidden_ids()
            return [o for o in co(since) if o.broker_order_id not in ids]

        def cancel_(ref):
            if self.cancel_mode == "fail":
                raise BrokerError("invented: the cancel request of the marigold desk failed")
            if self.cancel_mode == "acklost":
                raise AckLost("invented: the cancel's acknowledgement went astray")
            if self.cancel_mode == "noop":
                return None
            if self.residual:
                live = [o for o in b.orders_with_ref(ref) if o.status.value in WORKING]
                if live and live[-1].broker_order_id in self.hidden_ids():
                    raise OrderNotFound("invented: not found (a live order the broker hides)")
            return cancel(ref)

        def submit_(order, children=()):
            if order.order_ref == REF and b.orders_with_ref(REF) and self.resend_rests:
                b.script_next_submit("REST")  # the resend rests: its fill is its own event
            return submit(order, children)

        b.open_orders, b.executions, b.completed_orders = open_orders, executions, completed_orders
        b.cancel, b.submit = cancel_, submit_

    def fill(self, broker_order_id: str, qty: int | None = None) -> bool:
        b = self.h.broker
        with b._tx() as c:
            b._settle(c)
            row = c.execute("SELECT * FROM sim_orders WHERE broker_order_id=?",
                            (int(broker_order_id),)).fetchone()
            if row is None or row["status"] not in WORKING:
                return False
            q = b._quote_for(c, b._contract(row))
            b._execute(c, int(broker_order_id), qty or row["quantity"] - row["filled_quantity"],
                       Decimal(q["bid"]))
            b._match(c)
        return True

    def restart(self) -> None:
        self.h.restart()
        self.install()


def harness(tmp_path, **config) -> Harness:
    return Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                               max_notional_usd=Decimal(1000)), **config)


def opened(h: Harness) -> None:
    out = h.execute("p1", open_action(entry="50.02", stop=STOP, target=TARGET))
    assert out.filled_quantity == 2


def lost_ack_close(h: Harness, w: World, *, placed: bool = True):
    if placed:
        w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING" if placed else "LOST_ACK_NOT_PLACED")
    return h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))


def held(h: Harness) -> int:
    return sum(p.quantity for p in h.broker.positions() if p.contract.symbol == SYMBOL)


def over(h: Harness) -> int:
    """Exit-side quantity TRULY working at the broker (hidden orders included; bracket siblings
    once) less what the broker holds: above 0 the orders could open a position the other way."""
    groups: dict = {}
    for o in h.broker.all_orders():
        if o.status.value in WORKING and o.side == OrderSide.SELL:
            k = ("P", o.parent_ref) if o.parent_ref else ("O", o.broker_order_id)
            groups[k] = max(groups.get(k, 0), o.remaining)
    return sum(groups.values()) - max(held(h), 0)


def placed(h: Harness) -> int:
    """Orders the broker ever received under the close's ref (the original, any resend)."""
    return len(h.broker.orders_with_ref(REF))


def kinds(h: Harness) -> list[str]:
    return [e.kind for e in h.coord.store.exceptions(open_only=True)]


def count(h: Harness, event: str, ref: str | None = REF) -> int:
    return h.events(ref).count(event)


def cycle(h: Harness, seconds: float = 5) -> None:
    h.clock.advance(seconds)
    try:
        h.coord.recover()
    except BrokerUnreadable:  # an unreadable broker: recorded by the core; no completed cycle
        return
    stop_or_alert(h)


def stop_or_alert(h: Harness) -> None:
    """DECIDED 62, point 3, checked after EVERY completed reconciliation cycle of this file's
    tests (default mode): for every idea holding shares, either the bot's own working stop (the
    broker's true state) covers the whole held quantity and no record of WITHOUT_STOP_KINDS is
    open for the idea (review round 5, F1: not even while the broker's position differs), or
    exactly one is, its text led by "<without> of <held> ". And flat but exposed is visible: an
    idea that is flat while one of its exits of unknown outcome may still execute has a blocking
    record naming that order open."""
    if h.coord.config.exit_validity_seconds is not None:
        return
    open_ = h.coord.store.exceptions(open_only=True)
    orders = SimBroker.all_orders(h.broker)
    for pos in h.coord.ledger():
        if pos.quantity > 0:
            stop = sum(o.remaining for o in orders if o.order_ref == pos.stop_ref
                       and o.status.value in WORKING and o.status.value != "PendingCancel")
            recs = [e for e in open_ if e.idea_id == pos.idea_id and e.kind in WITHOUT_STOP_KINDS]
            if stop >= pos.quantity:
                assert not recs, (pos.idea_id, pos.quantity, stop, [e.kind for e in recs])
                continue
            assert len(recs) == 1, (pos.idea_id, pos.quantity, stop, [e.kind for e in open_])
            assert recs[0].detail.startswith(f"{pos.quantity - stop} of {pos.quantity} "), \
                recs[0].detail[:120]
            continue
        for i in h.coord.store.intents(UNRESOLVED_STATES):
            if i.idea_id == pos.idea_id and i.action in (Action.REDUCE, Action.CLOSE) \
                    and i.attempts > 0 \
                    and i.quantity > h.coord.store.filled_quantity(i.order_ref):
                assert any(e.order_ref == i.order_ref and e.kind in INSTRUMENT_BLOCKING_KINDS
                           for e in open_), (pos.idea_id, i.order_ref, [e.kind for e in open_])


def decided(h: Harness) -> bool:
    ev = h.events(REF)
    return RESEND_CANCEL_REQUESTED in ev or ev.count("SUBMIT") >= 2 \
        or "ADOPTED_FROM_BROKER" in ev


def marks_equal_journal(h: Harness) -> None:
    """The in-memory record equals a fresh pass over the journal (also after a restart)."""
    mem = h.coord._refresh_exit_marks()
    fresh: dict[str, _ExitMarks] = {}
    for e in h.coord.store.journal():
        if e.event in _ExitMarks.EVENTS and e.order_ref:
            fresh.setdefault(e.order_ref, _ExitMarks(e.idea_id)).add(e)
    for ref in set(mem) | set(fresh):
        a, b = mem.get(ref), fresh.get(ref)
        if a is None or b is None:
            assert not (a or b).events
            continue
        assert {s: getattr(a, s) for s in _ExitMarks.__slots__} == \
            {s: getattr(b, s) for s in _ExitMarks.__slots__}, ref
    assert h.coord._surplus_unconfirmed == {
        r for r in fresh if fresh[r].surplus_cancels
        and [e.event for e in h.coord.store.journal(r) if e.event in (
            SURPLUS_EXIT_CANCEL_REQUESTED, "SURPLUS_EXIT_CANCELLED",
            "SURPLUS_EXIT_NOT_CANCELLED")][-1] != "SURPLUS_EXIT_CANCELLED"}


def growth(h: Harness, syncs: int = 200) -> tuple[list[int], list[int]]:
    """Journal rows and records added by each of ``syncs`` further reconciliations."""
    rows, recs = [], []
    for _ in range(syncs):
        a, r = len(h.coord.store.journal()), len(h.coord.store.exceptions())
        cycle(h)
        rows.append(len(h.coord.store.journal()) - a)
        recs.append(len(h.coord.store.exceptions()) - r)
    return rows, recs


def quote_now(h: Harness) -> None:
    """A live quote stream: the current quote published again now (the harness sets it once, and
    an exit is never priced from a quote older than the policy allows)."""
    q = h.broker.quote(h.broker.resolve(INSTRUMENT_ZZQ))
    h.broker.set_quote(SYMBOL, str(q.bid), str(q.ask))


RREF = replacement_ref(REF)


@pytest.fixture
def legacy(monkeypatch):
    """A journal written before rule R (on 1fd724c): an exit of unknown outcome whose cancel was
    answered "not found" was sent again under its own ref. Rule R never does that; the surplus
    rule stays as the defence for such journals, so these tests replay that resend exactly as
    1fd724c made it: the record resolved, NO_TRACE_AT_BROKER, then the netting and the send."""
    real = ExecutionCoordinator._original_cancelled_before_resend

    def old(self, intent, checked, now):
        real(self, intent, checked, now)
        ref = intent.order_ref
        i = self.store.intent(ref)
        rows = [e for e in self.store.journal(ref) if e.event == RESEND_CANCEL_RESULT]
        if not rows or rows[-1].detail.get("result") != "NOT_FOUND" \
                or self._exit_marks_of(i).revived or i.state not in UNRESOLVED_STATES \
                or i.attempts >= self.config.max_submit_attempts:
            return
        if self.store.resolve_exceptions(self.clock(), UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
                                         idea_id=i.idea_id, order_ref=ref):
            self.store.log(self.clock(), "UNKNOWN_OUTCOME_SETTLED", order_ref=ref,
                           idea_id=i.idea_id, rule="no such order at the broker: resent")
        self.store.log(now, "NO_TRACE_AT_BROKER", order_ref=ref, idea_id=i.idea_id,
                       checked=checked, attempts=i.attempts, rule="resubmitting (1fd724c)")
        entry, _ = self._rebuild(i, self.store.orders(ref))
        self._submit_exit(i, entry)

    monkeypatch.setattr(ExecutionCoordinator, "_original_cancelled_before_resend", old)


def play(h: Harness, w: World, order: tuple[str, ...], restart_each: bool) -> list[tuple]:
    """The lost-acknowledgement sequence: L (the original is reported), F (the original fills),
    R (cycles until the bot reaches its resend decision), RF (the resend, if any, fills). Returns,
    after every step, (step, broker position, over-commit)."""
    seen = []

    def note(step):
        seen.append((step, held(h), over(h)))
        if restart_each:
            w.restart()
            cycle(h, 0)
            seen.append((f"{step}+restart", held(h), over(h)))

    opened(h)
    lost_ack_close(h, w)
    note("close, acknowledgement lost")
    for tok in order:
        original = w.original()
        if tok == "L":
            w.hidden.discard(REF)
            cycle(h)
        elif tok == "F":
            w.fill(original.broker_order_id)
            cycle(h)
        elif tok == "R":
            for _ in range(8):
                cycle(h)
                if decided(h):
                    break
        elif tok == "RF":
            resends = [o for o in h.broker.orders_with_ref(REF)
                       if o.broker_order_id != original.broker_order_id
                       and o.status.value in WORKING]
            if resends:
                w.fill(resends[0].broker_order_id)
            cycle(h)
        note(tok)
    h.broker.set_quote(SYMBOL, *FALLEN)
    cycle(h)
    note("the price falls through the stop")
    w.hidden.clear()
    cycle(h)
    note("everything reported")
    return seen


ORDERINGS = [p for p in itertools.permutations(("L", "F", "R", "RF")) if p.index("R") < p.index("RF")]
IDS = ["-".join(p) for p in ORDERINGS]


# ------------------------------------------------------------------ Q1

@pytest.mark.parametrize("restart_each", [False, True], ids=["", "restart_every_step"])
@pytest.mark.parametrize("until_terminal", [False, True], ids=["hidden_everywhere",
                                                               "hidden_while_working"])
@pytest.mark.parametrize("order", ORDERINGS, ids=IDS)
def test_q1_lost_ack_late_fill_never_reverses_nor_overcommits(tmp_path, order, until_terminal,
                                                              restart_each):
    """Q1: a close is placed, its acknowledgement is lost, the broker shows no trace of it, then the
    original turns out to be alive (reported working, or filling late). Every ordering of
    "reported", "fills", "resend decision" and "resend fills", with and without a restart at every
    step: the broker position never goes below zero and the exit-side orders truly working never
    exceed what is held, at any step. (With a broker whose cancel reaches the hidden order, the
    cancel before the resend ends it: no second order exists while the original lives.)"""
    h = harness(tmp_path)
    w = World(h, until_terminal=until_terminal)
    seen = play(h, w, order, restart_each)
    assert all(pos >= 0 and o <= 0 for _, pos, o in seen), seen
    assert "LEDGER_REVERSAL" not in kinds(h)
    rows, recs = growth(h, 60)
    assert sum(rows[-50:]) == 0 and sum(recs) == 0
    marks_equal_journal(h)
    h.coord.close()


@pytest.mark.parametrize("order", ORDERINGS, ids=IDS)
def test_q1_rule_r_the_residual_broker_never_reverses_in_any_ordering(tmp_path, order):
    """Rule R (DECIDED 61, decision 1): the broker that hides a WORKING original from every report
    AND answers its cancel "not found" no longer gets a second order under the ref. In every
    ordering of "reported", "fills", "the bot's decision" and "a resend fills" (there is none) the
    account never goes below zero and nothing works beyond what is held; no reversal record;
    reconciliation stops adding rows. (Before rule R two orderings ended 2 short: the legacy test
    below replays them.)"""
    h = harness(tmp_path)
    w = World(h, residual=True)
    seen = play(h, w, order, False)
    assert all(pos >= 0 and o <= 0 for _, pos, o in seen), seen
    assert "LEDGER_REVERSAL" not in kinds(h)
    assert count(h, "NO_TRACE_AT_BROKER") == 0 and placed(h) == 1 and count(h, "SUBMIT") == 1
    rows, recs = growth(h, 60)
    assert sum(rows[-50:]) == 0 and sum(recs) == 0
    marks_equal_journal(h)
    h.coord.close()


@pytest.mark.parametrize("order", ORDERINGS, ids=IDS)
def test_q1_before_rule_r_a_cancel_answered_not_found_for_a_hidden_live_order_could_reverse(
        legacy, tmp_path, order):
    """A journal written before rule R (the ``legacy`` replay of 1fd724c's resend). Q1, the risk
    rule R removes, stated exactly: a broker that hides a WORKING original from open
    orders, executions and completed orders over the whole lookup run AND answers its cancel "not
    found". The resend is then placed beside it (the bot cannot see it) and the over-commit lasts
    until the broker lists the original, or a position below the resend's remainder on the reads
    of the reconciliation window. Of the twelve orderings two end on the other side: the resend
    fills and then the hidden original fills, before the broker reports it (R, RF, F, L); and,
    since review round 2 B1 (no single position read decides), the hidden original fills and the
    resend fills one sync later, inside the window (R, F, RF, L). In every other ordering the bot
    cancels the surplus order once it can see it: two orders under the ref, a filled exit, a flat
    idea, or a resent exit beyond what the broker holds on corroborated reads."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    seen = play(h, w, order, False)
    if order in (("R", "RF", "F", "L"), ("R", "F", "RF", "L")):
        assert held(h) == -2 and "LEDGER_REVERSAL" in kinds(h)
    else:
        assert min(pos for _, pos, _ in seen) >= 0, seen
        assert held(h) >= 0 and "LEDGER_REVERSAL" not in kinds(h)
        assert over(h) <= 0
    rows, recs = growth(h, 60)
    assert sum(rows[-50:]) == 0 and sum(recs) == 0
    h.coord.close()


@pytest.mark.parametrize("restart_each", [False, True])
def test_q1_rule_r_an_original_that_never_reached_the_broker_is_never_sent_again(
        tmp_path, restart_each):
    """The cost of rule R, measured (the reviewer's run 7): the close never reached the broker.
    Before, its cancel was answered "not found" and it was sent again (flat 10 s later). Now it
    is never sent again under its ref: the cancel is asked three times, then never again; the 2
    stay held without a stop of the bot's; the one alert for them opens on the first cycle and
    the exit's own blocking record at the first decision; nothing grows per cycle."""
    h = harness(tmp_path)
    w = World(h)
    w.resend_rests = False
    opened(h)
    lost_ack_close(h, w, placed=False)
    for k in range(10):
        cycle(h)
        if k == 0:
            assert kinds(h) == [HELD_WITHOUT_WORKING_STOP]
        if restart_each:
            w.restart()
    assert held(h) == 2 and h.coord.ledger()[0].quantity == 2 and placed(h) == 0
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    assert count(h, RESEND_CANCEL_REQUESTED) == RESEND_CANCEL_ATTEMPTS
    assert count(h, EXIT_NOT_RESENT) == 1 and count(h, "NO_TRACE_AT_BROKER") == 0
    assert count(h, "SUBMIT") == 1 and not stops_now(h)
    assert sorted(kinds(h)) == [HELD_WITHOUT_WORKING_STOP, UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert rec.detail.startswith(f"2 of 2 ZZQ held by p1:open may still be sold by the unresolved "
                                 f"order {REF}")
    assert f"RELEASE {REF} ABSENT_AT_BROKER_ALL_CLIENTS" in rec.detail
    rows, recs = growth(h, 50)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


def test_q1_rule_r_a_hidden_original_ended_by_the_cancel_is_replaced_once(tmp_path):
    """Rule R, decision 2: the cancel reaches the hidden original and the broker then shows it
    cancelled: adopted, never sent again under its ref. Its end is proven by the broker's own
    record, the position is confirmed over the window and nothing else works on the exit side, so
    the publisher's close is sent once more under the replacement ref, written ahead
    (EXIT_REPLACEMENT_RECORDED) before it is submitted: the idea is flat. Before: no replacement
    and EXIT_FOUND_BEFORE_RESEND ("not sent again: exit by hand")."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(4):
        quote_now(h)
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    assert placed(h) == 1 and count(h, "SUBMIT") == 1  # never a second order under the ref
    results = [e for e in h.coord.store.journal(REF) if e.event == "RESEND_CANCEL_RESULT"]
    assert [e.detail["result"] for e in results] == ["FOUND"]
    assert count(h, EXIT_REPLACEMENT_RECORDED) == 1 and len(h.broker.orders_with_ref(RREF)) == 1
    journal = h.coord.store.journal()
    recorded = next(e.seq for e in journal if e.event == EXIT_REPLACEMENT_RECORDED)
    sent = next(e.seq for e in journal if e.event == "SUBMIT" and e.order_ref == RREF)
    assert recorded < sent
    assert h.coord.intent(RREF).state == IntentState.FILLED
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0 and not kinds(h)
    assert EXIT_FOUND_BEFORE_RESEND not in [e.kind for e in h.coord.store.exceptions()]
    rows, recs = growth(h, 30)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


# ------------------------------------------------------------------ Q2

def _revived_then_flat(h: Harness, w: World, cancel_mode=None, unconfirmed=False,
                       before_listing=None):
    """The shape of reviews c12 / c20b: the close is rejected (its stop placed again), shown working
    (revived), then hidden and listed as its old rejection; a publisher close under another ref
    flattens the idea; only then is the revived order listed working. Since the owner's decision
    on c20a (round 2) a publisher close is refused while the revived exit's cancel is unconfirmed,
    so the close comes during review S1's count of reads (2 reads: no cancel asked yet), where the
    bot still believes the old rejection. ``unconfirmed``: instead, 4 reads with the bot's cancel
    failing (review c20a), and the close is then refused (the caller checks)."""
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    cycle(h)
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1
    b = h.broker
    co = b.completed_orders
    w.hidden.add(REF)
    b.completed_orders = lambda since=None: co(since) + [
        o.model_copy(update={"status": OrderStatus.REJECTED}) for o in b.orders_with_ref(REF)
        if o.status.value in WORKING]
    w.cancel_mode = "fail"
    for _ in range(4 if unconfirmed else 2):
        cycle(h)
    w.cancel_mode = None
    h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    if unconfirmed:
        return
    assert count(h, "EXIT_REVIVED_CANCEL_REQUESTED") == 0  # during the count
    assert h.coord.ledger()[0].quantity == 0 and held(h) == 0
    assert over(h) == 2  # the revived order works, unseen, beside the flat position
    b.completed_orders = co
    w.cancel_mode = cancel_mode
    if before_listing is not None:
        before_listing()
    w.hidden.clear()
    cycle(h)


@pytest.mark.parametrize("restart_each", [False, True])
def test_q2_an_order_listed_after_its_idea_went_flat_is_cancelled_and_told_once(tmp_path,
                                                                               restart_each):
    """Q2 / D1: the revived order is listed working only after its idea went flat. It is
    cancelled and the cancel confirmed in that same sync; the operator is told once
    (SURPLUS_EXIT_ORDER, to acknowledge); it is not revived (no second EXIT_SEEN_AFTER_ITS_END)."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w)
    if restart_each:
        w.restart()
    assert over(h) <= 0 and held(h) == 0
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Cancelled"]
    assert count(h, SURPLUS_EXIT_ORDER) == 1 and count(h, "SURPLUS_EXIT_CANCELLED") == 1
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1
    assert kinds(h).count(SURPLUS_EXIT_ORDER) == 1
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" not in kinds(h)
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    [rec] = [e for e in h.coord.store.exceptions(open_only=True) if e.kind == SURPLUS_EXIT_ORDER]
    assert "its idea is flat" in rec.detail and "a second time" in rec.detail
    assert cat.action_for(SURPLUS_EXIT_ORDER)[0] == cat.ACKNOWLEDGE
    marks_equal_journal(h)
    h.coord.close()


def test_q2_a_filled_exit_is_never_revived_and_its_hidden_original_is_cancelled(legacy, tmp_path):
    """Q2 and review S2 (a14's flood): the resend filled (the intent is FILLED, the idea flat),
    then the hidden original is listed working under the same ref. Before the fix it was revived
    every sync (INTENT_FILLED and EXIT_SEEN_AFTER_ITS_END each time, without bound) and nothing
    cancelled it. Now it is cancelled, confirmed by its own broker id, told once, never revived."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    play(h, w, ("R", "RF", "L", "F"), False)
    assert held(h) == 0 and over(h) <= 0
    assert h.coord.intent(REF).state == IntentState.FILLED
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 0 and count(h, SURPLUS_EXIT_ORDER) == 1
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Cancelled", "Filled"]
    [rec] = [e for e in h.coord.store.exceptions() if e.kind == SURPLUS_EXIT_ORDER]
    assert "already filled" in rec.detail and "had not filled" not in rec.detail  # Q8
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


def test_q2_two_orders_listed_under_one_ref_are_both_cancelled(legacy, tmp_path):
    """The residual broker let the resend be placed beside the hidden original; once both are
    listed under the one ref, every listed order is cancelled and the cancel confirmed by their
    broker ids. That confirmation is broker evidence for every attempt, so the stop comes back."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(4):
        cycle(h)
    assert len([o for o in h.broker.orders_with_ref(REF) if o.status.value in WORKING]) == 2
    assert over(h) == 2  # the residual: unseen by the bot until the broker lists the original
    w.hidden.clear()
    cycle(h)
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Cancelled", "Cancelled"]
    assert over(h) <= 0 and held(h) == 2
    [rec] = [e for e in h.coord.store.exceptions(open_only=True) if e.kind == SURPLUS_EXIT_ORDER]
    assert "2 order(s)" in rec.detail and "The exit had not filled" in rec.detail  # Q8
    assert [o.remaining for o in h.broker.open_orders() if o.order_type.value == "STP"] == [2]
    h.broker.set_quote(SYMBOL, *FALLEN)
    cycle(h)
    assert held(h) == 0 and "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


def test_q2_a_resent_exit_beyond_what_the_broker_holds_is_cancelled_before_it_fills(legacy, tmp_path):
    """The residual broker again; the hidden original fills unreported, so the broker holds 0 while
    the resend works for 2. Review round 2 B1: the bot cancels the resend once that position has
    been read over the reconciliation window (3 reads over 10 s) and again on a fresh read, not
    before (here the resend does not fill meanwhile)."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(8):
        cycle(h)
        if decided(h):
            break
    w.fill(w.original().broker_order_id)  # unreported
    first = h.clock.now()
    syncs = 0
    while count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0 and syncs < 10:
        cycle(h)
        syncs += 1
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1
    assert syncs == 3 and (h.clock.now() - first).total_seconds() == 15  # reads at +5, +10, +15
    assert held(h) == 0 and over(h) <= 0
    rec = next(e for e in h.coord.store.exceptions() if e.kind == SURPLUS_EXIT_ORDER)
    assert "the broker holds 0" in rec.detail and "3 reads over 10 s" in rec.detail
    w.hidden.clear()
    cycle(h)
    assert held(h) == 0 and "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


@pytest.mark.parametrize("mode", ["fail", "acklost", "noop"])
def test_q2_an_unconfirmed_surplus_cancel_is_bounded_and_its_record_true(tmp_path, mode):
    """The surplus order's cancel is never confirmed: at most three requests,
    SURPLUS_EXIT_CANCEL_UNCONFIRMED once (its text says to cancel by hand), and then no row per
    sync; it resolves on the broker's own evidence (the order no longer listed and in the
    completed orders)."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, cancel_mode=mode)
    for _ in range(6):
        cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == SURPLUS_EXIT_CANCEL_ATTEMPTS
    assert kinds(h).count("SURPLUS_EXIT_CANCEL_UNCONFIRMED") == 1
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "SURPLUS_EXIT_CANCEL_UNCONFIRMED"]
    assert "cancel it by hand" in rec.detail
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    w.cancel_mode = None
    h.broker.cancel(REF)  # the operator cancels it by hand at the broker
    cycle(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" not in kinds(h) and over(h) <= 0
    marks_equal_journal(h)
    h.coord.close()


# ------------------------------------------------------------------ Q3

def _a14(h: Harness, w: World, *, gone: bool = False, halt: bool = False):
    """Review a14 / a14b / a14c: the close is rejected (its stop placed again), shown working
    (revived), then vanishes from every report (hidden live, or deleted: truly gone)."""
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    cycle(h)
    if gone:
        with h.broker._tx() as c:
            c.execute("DELETE FROM sim_orders WHERE order_ref=? AND status='Submitted'", (REF,))
    else:
        w.hidden.add(REF)
    if halt:
        h.halt()
    for _ in range(6):
        cycle(h)
    w.hidden.clear()
    cycle(h)


@pytest.mark.parametrize("variant", ["a14", "a14b", "a14c"])
def test_q3_the_a14_family_adds_no_rows_once_settled(tmp_path, variant):
    """Q3: a revived exit that vanishes is never resent. a14 (hidden live): the cancel before any
    resend reaches it, it is adopted cancelled, that cancel confirms its end (S1) and the stop comes
    back. a14b (truly gone) and a14c (the halt on): held back for good, one record for the operator
    to settle. In every case 200 further reconciliations add no journal row and no record."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    _a14(h, w, gone=variant == "a14b", halt=variant == "a14c")
    assert placed(h) <= 1 and count(h, "SUBMIT") == 1 and count(h, "NO_TRACE_AT_BROKER") == 0
    assert held(h) == 2 and over(h) <= 0
    if variant == "a14b":
        assert count(h, EXIT_NOT_RESENT) == 1 and UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
        [rec] = [e for e in h.coord.store.exceptions(open_only=True)
                 if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
        # Q8: held back for good from the first, and the text says so (no promise of a retry).
        assert "never sent again" in rec.detail and "asks the cancel again" not in rec.detail
    else:
        assert h.coord.intent(REF).state == IntentState.CANCELLED
        assert count(h, "EXIT_ENDED_AGAIN") == 1
        # The cancel before a resend was the confirmed end itself (no S1 cancel needed after
        # it), and a revived exit gets S1's record, not EXIT_FOUND_BEFORE_RESEND.
        assert count(h, "EXIT_REVIVED_CANCEL_REQUESTED") == 0
        assert EXIT_FOUND_BEFORE_RESEND not in [e.kind for e in h.coord.store.exceptions()]
        assert [o.remaining for o in h.broker.open_orders() if o.order_type.value == "STP"] == [2]
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0, (rows[:12], recs[:12])
    marks_equal_journal(h)
    h.coord.close()


def test_q3_c20b_and_a_listed_flat_order_add_no_rows_over_200_syncs(tmp_path):
    """Q3 for review c20b: the revived order listed after its idea went flat is cancelled once; 200
    further syncs add no row and raise nothing (before the fix nothing was cancelled at all)."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w)
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    assert over(h) <= 0
    h.coord.close()


# ------------------------------------------------------------------ Q5

@pytest.mark.parametrize("mode", ["fail", "acklost", "noop"])
@pytest.mark.parametrize("restart_each", [False, True])
def test_q5_an_unconfirmed_cancel_before_a_resend_fails_closed(tmp_path, mode, restart_each):
    """Q5: the cancel before a resend fails, loses its acknowledgement, or is accepted and never
    applied (the hidden original keeps working). Nothing new is sent, one true record
    (UNKNOWN_OUTCOME_EXIT_NOT_RESENT, blocking new exposure, the operator settles it), the cancel
    is asked again only after a new run of no-trace lookups and at most three times, then
    EXIT_NOT_RESENT and silence; the state is rebuilt from the journal after a restart."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = mode
    for _ in range(24):
        cycle(h)
        if restart_each:
            w.restart()
        marks_equal_journal(h)
    assert placed(h) == 1 and count(h, "SUBMIT") == 1  # nothing new
    assert count(h, RESEND_CANCEL_REQUESTED) == RESEND_CANCEL_ATTEMPTS
    assert count(h, EXIT_NOT_RESENT) == 1
    ev = h.events(REF)
    third = [i for i, e in enumerate(ev) if e == "RESEND_CANCEL_RESULT"][-1]
    assert "NO_TRACE_LOOKUP" not in ev[third:ev.index(EXIT_NOT_RESENT)]  # held for good at once
    assert h.events().count(UNKNOWN_OUTCOME_EXIT_NOT_RESENT) == 1
    assert kinds(h).count(UNKNOWN_OUTCOME_EXIT_NOT_RESENT) == 1
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Submitted"]
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in INSTRUMENT_BLOCKING_KINDS
    assert cat.action_for(UNKNOWN_OUTCOME_EXIT_NOT_RESENT)[0] == cat.SETTLE
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert "never sent again under this reference" in rec.detail
    assert "it asks no more" in rec.detail and "3 time(s)" in rec.detail
    w.hidden.clear()  # the broker shows the live original: adopted, the record resolves
    cycle(h)
    # DECIDED 62: the resting close commits the 2 but is no stop cover: the one alert stays.
    assert h.coord.intent(REF).state == IntentState.WORKING
    assert kinds(h) == [HELD_WITHOUT_WORKING_STOP]
    h.coord.close()


@pytest.mark.parametrize("restart_each", [False, True])
def test_q5_an_unreadable_broker_after_the_cancel_sends_nothing(tmp_path, restart_each):
    """Q5: the cancel reaches the hidden original but every read after it fails. Nothing is sent
    (BROKER_STATE_UNKNOWN and UNKNOWN_OUTCOME_EXIT_NOT_RESENT open); once the broker can be read it
    shows the original cancelled: adopted, never sent again under its ref. Rule R, decision 2:
    the failed reads restarted the reconciliation window, so once the position is confirmed
    again the publisher's close goes once more under the replacement ref and the idea is flat
    (before: EXIT_FOUND_BEFORE_RESEND and the stop back)."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)
    real = h.broker.cancel  # armed after the close: its netting cancels the stop normally
    armed = {"on": True}

    def cancel_then_unreadable(ref):
        out = real(ref)
        if armed["on"]:  # once: the cancel before a resend
            armed["on"] = False
            h.broker.lookup_failures = 10
        return out
    h.broker.cancel = cancel_then_unreadable
    for _ in range(4):
        cycle(h)
        if decided(h):
            break
    assert "BROKER_STATE_UNKNOWN" in kinds(h) and UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    for _ in range(12):
        quote_now(h)
        cycle(h)
        if restart_each:
            w.restart()
        marks_equal_journal(h)
    if restart_each:
        # The reconciliation window lives in memory: a restart every cycle never lets it fill,
        # so the replacement waits (quietly: the stop is back meanwhile). Three cycles without a
        # restart fill it.
        assert count(h, EXIT_REPLACEMENT_RECORDED) == 0 and stops_now(h) == [2]
        for _ in range(3):
            quote_now(h)
            cycle(h)
    assert placed(h) == 1 and count(h, "SUBMIT") == 1
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    assert count(h, EXIT_REPLACEMENT_RECORDED) == 1 and len(h.broker.orders_with_ref(RREF)) == 1
    assert held(h) == 0 and not kinds(h)
    assert EXIT_FOUND_BEFORE_RESEND not in [e.kind for e in h.coord.store.exceptions()]
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


def test_q5_the_operator_settles_a_held_back_exit_and_the_record_resolves(tmp_path):
    """The held-back exit's record is a SETTLE record: once the operator has cancelled the order
    at the broker by hand and settled the intent CANCELLED, the record resolves with the
    settlement."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(12):
        cycle(h)
    assert count(h, EXIT_NOT_RESENT) == 1
    w.cancel_mode = None
    h.broker.cancel(REF)
    h.broker.open_orders()
    res = settlement.settle_intent(
        h.coord, request_id="inv-juniper-4", order_ref=REF, outcome="CANCELLED",
        confirmation=cat.settle_phrase(REF, "CANCELLED"),
        note="invented: cancelled by hand at the quince desk", operator="inv-op-sorrel")
    assert res.status == "APPLIED", res.reasons
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)
    h.coord.close()


# ------------------------------------------------------------------ Q6 (modes)

def test_the_bounded_mode_never_asks_a_cancel_before_a_resend(tmp_path):
    """The bounded mode keeps its own rule (an exit of unknown outcome is never resent): no
    RESEND_CANCEL_REQUESTED, no surplus cancel, its own EXIT_OUTCOME_UNKNOWN."""
    h = harness(tmp_path, **BOUNDED)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(6):
        cycle(h)
    assert count(h, RESEND_CANCEL_REQUESTED) == 0 and "EXIT_OUTCOME_UNKNOWN" in kinds(h)
    assert not [e for e in h.events() if e.startswith("SURPLUS_EXIT")]
    h.coord.close()


# ------------------------------------------------------------------ second worker's additions
#
# Each of these was found by the second worker's own probe (orchestration/eval/resend_probes/w2)
# or by reading the first draft, and each kills a mutant of the condition it covers.


@pytest.mark.parametrize("restart_each", [False, True])
def test_q3_an_exit_sent_the_most_times_is_held_back_with_one_record_and_no_row_per_sync(legacy, 
        tmp_path, restart_each):
    """Q3 / Q5: before the fix, once both submissions of an exit were spent with no trace at the
    broker, every sync journaled a NO_TRACE_LOOKUP row (without bound) and no record told anyone
    that the position is held with no stop and no working exit. Now it is held back for good:
    one UNKNOWN_OUTCOME_EXIT_NOT_RESENT for the operator to settle, EXIT_NOT_RESENT once, and 200
    further reconciliations add no row and raise nothing; rebuilt from the journal after restarts."""
    h = harness(tmp_path)
    w = World(h)
    w.resend_rests = False
    opened(h)
    lost_ack_close(h, w, placed=False)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    for _ in range(8):
        cycle(h)
        if restart_each:
            w.restart()
            if count(h, "SUBMIT") < 2:  # the broker's script lives in memory: armed again
                h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    assert count(h, "SUBMIT") == 2 and placed(h) == 0 and held(h) == 2
    assert count(h, "NO_TRACE_RESEND_BUDGET_EXHAUSTED") == 1 and count(h, EXIT_NOT_RESENT) == 1
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert "it was sent 2 times before rule R" in rec.detail
    assert "no stop of the bot's is sized beside it" in rec.detail
    assert h.coord.ledger()[0].protection == "EXITING"  # the record says so: no stop works
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0, rows[:12]
    marks_equal_journal(h)
    # Q8 and the owner's settlement rule (round 2): once the operator settles it, the record
    # resolves; but a settlement alone never places a stop, and the broker never had this order,
    # so no terminal record can show it ended: protection is left to the operator, and the
    # record says so (another client's order or a late fill cannot be ruled out).
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-burdock-3", order_ref=REF, outcome="NOT_AT_BROKER",
        confirmation=cat.settle_phrase(REF, "NOT_AT_BROKER"),
        note="invented: nothing under that ref at the tamarack desk", operator="inv-op-vetch")
    assert res.status == "APPLIED", res.reasons
    for _ in range(4):
        cycle(h)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)
    assert not [o for o in h.broker.open_orders() if o.order_type.value == "STP"]
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "left to you" in rec.detail and "terminal record of 0 of the 2" in rec.detail
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" in INSTRUMENT_BLOCKING_KINDS
    h.coord.close()


def test_q8_a_revived_exit_held_back_and_then_settled_keeps_its_stop_away(tmp_path):
    """The cost of never resending a revived exit, pinned: review a14b (the revived close is truly
    gone). The operator settles it NOT_AT_BROKER; the held-back record resolves, but its stop does
    not come back on the operator's word (review S1 waits for a cancel it can confirm, and the
    broker has no row for the order). Round 3 (review B2): the settled close counts as working
    until the broker proves its end, so protection reads EXITING and the operator's record is
    STOP_WITHHELD_AFTER_SETTLEMENT (before: UNPROTECTED_POSITION); it stays, and adds nothing per
    sync."""
    h = harness(tmp_path)
    w = World(h)
    _a14(h, w, gone=True)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-sedge-8", order_ref=REF, outcome="NOT_AT_BROKER",
        confirmation=cat.settle_phrase(REF, "NOT_AT_BROKER"),
        note="invented: the cedar desk shows nothing under that ref", operator="inv-op-rue")
    assert res.status == "APPLIED", res.reasons
    for _ in range(12):
        cycle(h)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" in kinds(h) and held(h) == 2
    assert h.coord.ledger()[0].protection == "EXITING"
    assert not [o for o in h.broker.open_orders() if o.order_type.value == "STP"]
    rows, recs = growth(h, 200)
    assert sum(rows[-150:]) == 0 and sum(recs[-150:]) == 0
    h.coord.close()


def test_q2_a_filled_exit_listed_with_nothing_left_is_never_revived(tmp_path):
    """Q2: 'a FILLED intent is never revived', whatever the listed order has left. The revived
    close fills (its intent FILLED, the idea flat); then the broker keeps listing its row with
    nothing left. Before, each sync revived it (WORKING), took it back to FILLED (INTENT_FILLED)
    and revived it again, two rows per sync without bound. Now nothing is journaled and no order
    is cancelled (nothing is left to fill)."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    cycle(h)
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1
    w.fill(w.original().broker_order_id)
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.FILLED and held(h) == 0
    b = h.broker
    oo = b.open_orders
    b.open_orders = lambda: oo() + [
        o.model_copy(update={"status": OrderStatus.SUBMITTED}) for o in b.orders_with_ref(REF)
        if o.status == OrderStatus.FILLED]  # listed working, with nothing left
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0, rows[:12]
    assert count(h, EXIT_SEEN_AFTER_ITS_END) == 1
    assert h.coord.intent(REF).state == IntentState.FILLED
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    h.coord.close()


def test_q5_the_cancel_bound_holds_when_the_process_dies_after_every_request(tmp_path):
    """Q5: the request row is journaled before the cancel goes out; the process dies right after
    every request (before its result). Each restart asks again only after a new run of lookups,
    and never more than RESEND_CANCEL_ATTEMPTS times in all: then held back for good."""
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)

    def arm():
        def dies(ref):
            raise SimulatedCrash("invented: the process dies as the cancel leaves")
        h.broker.cancel = dies
    arm()
    for _ in range(30):
        h.clock.advance(5)
        try:
            h.coord.recover()
        except SimulatedCrash:
            w.restart()
            arm()
    assert count(h, RESEND_CANCEL_REQUESTED) == RESEND_CANCEL_ATTEMPTS
    assert count(h, "RESEND_CANCEL_RESULT") == 0 and count(h, EXIT_NOT_RESENT) == 1
    assert placed(h) == 1 and count(h, "SUBMIT") == 1
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    marks_equal_journal(h)
    h.coord.close()


def test_q2_a_resend_cancelled_alone_is_no_evidence_for_its_hidden_original(legacy, tmp_path):
    """The residual broker: the hidden original part-fills 1 unreported and keeps working for the
    other 1; the resend works for 2 beside a broker that holds 1, so it is cancelled as surplus.
    That cancel confirms the end of ONE order of an exit sent twice: it is no evidence for the
    hidden original, so no stop is placed beside it (a stop for the 1 held, beside the live
    original's 1, could open the other side)."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(8):
        cycle(h)
        if decided(h):
            break
    assert count(h, "SUBMIT") == 2
    b = h.broker
    with b._tx() as c:  # the hidden original executes 1 of its 2, unreported
        b._settle(c)
        b._execute(c, int(w.original().broker_order_id), 1, Decimal("49.97"))
    for _ in range(3):  # the reconciliation window: 3 reads over 10 s (review round 2, B1)
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 1 and held(h) == 1
    ev = [e for e in h.coord.store.journal(REF) if e.event == "SURPLUS_EXIT_CANCELLED"]
    assert ev and ev[-1].detail["every_submission"] is False
    for _ in range(6):
        cycle(h)
        assert not [o for o in h.broker.open_orders() if o.order_type.value == "STP"]
        assert over(h) <= 0
    w.hidden.clear()
    w.fill(w.original().broker_order_id)
    cycle(h)
    assert held(h) == 0 and "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


@pytest.mark.parametrize("restart_each", [False, True])
def test_q8_an_exit_reported_while_its_cancel_is_pending_is_told_when_it_ends(tmp_path,
                                                                             restart_each):
    """The bot's cancel before a resend takes effect only later (PendingCancel meanwhile); the
    broker reports the original while it is still pending, so it is adopted WORKING; then the
    cancel takes effect. Rule R, decision 2: its end is the broker's own record, so the
    publisher's close is sent once more under the replacement ref and the idea is flat (before:
    EXIT_FOUND_BEFORE_RESEND, "not carried out: exit by hand"). Across a restart too."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)

    def slow():
        h.broker.pending_seconds = 30.0
    slow()
    for _ in range(8):
        cycle(h)
        if decided(h):
            break
    assert count(h, "RESEND_CANCEL_RESULT") == 1 and placed(h) == 1
    w.hidden.clear()
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.WORKING
    assert EXIT_FOUND_BEFORE_RESEND not in kinds(h)
    if restart_each:
        w.restart()
    # The original's cancel is due now; the broker cancels others at once again (with every
    # cancel 30 s pending, the replacement's own netting could not confirm the stop's cancel and
    # would refuse it: test_rule_r_replacement pins that case).
    h.broker.pending_seconds = 0.0
    for _ in range(8):
        quote_now(h)
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    assert count(h, EXIT_REPLACEMENT_RECORDED) == 1 and len(h.broker.orders_with_ref(RREF)) == 1
    assert placed(h) == 1 and held(h) == 0 and not kinds(h)
    assert count(h, EXIT_FOUND_BEFORE_RESEND) == 0
    h.coord.close()


def test_q8_no_found_before_resend_record_once_the_exit_was_sent_again(legacy, tmp_path):
    """The record says the exit is not sent again: it must not appear for an exit that WAS sent
    again after a not-found cancel, and then rejected by the broker. That rejection is the
    ordinary no-trace outcome: no stop beside it (concluded absent by lookups only)."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w, placed=False)
    h.broker.script_next_submit("REST")  # the resend rests (nothing was placed before it)
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert placed(h) == 1 and count(h, "NO_TRACE_AT_BROKER") == 1
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Rejected', reason='INVENTED_LILAC_REJECT' "
                  "WHERE order_ref=?", (REF,))
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.REJECTED
    assert EXIT_FOUND_BEFORE_RESEND not in [e.kind for e in h.coord.store.exceptions()]
    assert not [o for o in h.broker.open_orders() if o.order_type.value == "STP"]
    assert "UNPROTECTED_POSITION" in kinds(h)
    h.coord.close()


def test_q1_a_short_idea_the_cover_is_never_doubled_into_a_long(legacy, tmp_path):
    """The same rule on the buy side (the probes above are long ideas): a short idea's cover is
    placed, its acknowledgement lost, and the broker hides it AND answers its cancel not found
    (the residual broker), so the cover is sent again. The hidden original then fills
    unreported: the broker is flat while the resend works to buy 2 more. The bot cancels that
    resend from the positions it already reads (beyond what is held on its side), so the account
    never goes long."""
    from tradingbot.models import PositionSide
    h = Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)),
                risk_families=((SYMBOL, "STK", "1"),))
    w = World(h, residual=True)
    out = h.execute("p1", open_action(entry="49.98", stop="52.63", target="45.11",
                                      side=PositionSide.SHORT))
    assert out.filled_quantity == 2 and held(h) == -2
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open", side=PositionSide.SHORT))
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert count(h, "SUBMIT") == 2 and placed(h) == 2  # the residual: the resend is placed

    def buys_beyond_held() -> int:
        live = [o for o in h.broker.all_orders()
                if o.status.value in WORKING and o.side == OrderSide.BUY]
        return sum(o.remaining for o in live) - max(-held(h), 0)

    assert buys_beyond_held() == 2  # unseen by the bot while the original is hidden
    for _ in range(4):  # the bot sees one cover of 2 for a short of 2: nothing beyond what is held
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0 and placed(h) == 2
    w.fill(w.original().broker_order_id)  # the hidden original buys 2, unreported
    assert held(h) == 0
    for _ in range(3):  # the reconciliation window: 3 reads over 10 s (review round 2, B1)
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 1 and buys_beyond_held() <= 0 and held(h) == 0
    w.hidden.clear()
    for _ in range(3):
        cycle(h)
    assert held(h) == 0 and buys_beyond_held() <= 0 and "LEDGER_REVERSAL" not in kinds(h)
    assert h.coord.ledger()[0].quantity == 0
    h.coord.close()


# ------------------------------------------------------------------ conditions pinned by mutants


@pytest.mark.parametrize("restart_after", [False, True])
def test_q5_a_not_found_cancel_followed_by_unreadable_reads_sends_nothing(tmp_path, restart_after):
    """The cancel before a resend is answered not found, and then every read that would confirm
    the broker shows nothing fails. Nothing is sent in that cycle, the broker is marked
    unreadable (BROKER_STATE_UNKNOWN, restored by the next full sync). Rule R: neither is a later
    not-found answer with readable, empty reports any proof: it is never sent again (before: it
    was resent at the next attempt)."""
    h = harness(tmp_path)
    w = World(h)
    w.resend_rests = False
    opened(h)
    lost_ack_close(h, w, placed=False)
    real = h.broker.cancel
    armed = {"on": True}

    def cancel_then_unreadable(ref):
        if armed["on"]:
            armed["on"] = False
            h.broker.lookup_failures = h.coord.config.confirm_attempts
        return real(ref)
    h.broker.cancel = cancel_then_unreadable
    for _ in range(8):
        cycle(h)
        if count(h, "RESEND_CANCEL_RESULT"):
            break
    [res] = [e for e in h.coord.store.journal(REF) if e.event == "RESEND_CANCEL_RESULT"]
    assert res.detail["result"] == "UNCONFIRMED" and res.detail["answer"] == "not found"
    assert res.detail["read_error"] and count(h, "SUBMIT") == 1 and placed(h) == 0
    assert "BROKER_STATE_UNKNOWN" in [e.kind for e in h.coord.store.exceptions()]
    if restart_after:
        w.restart()
    for _ in range(8):
        cycle(h)
    assert count(h, "SUBMIT") == 1 and held(h) == 2  # never sent again under its ref
    results = [e.detail["result"] for e in h.coord.store.journal(REF)
               if e.event == "RESEND_CANCEL_RESULT"]
    assert results[0] == "UNCONFIRMED" and "NOT_FOUND" in results[1:]
    assert "BROKER_STATE_UNKNOWN" not in kinds(h) and UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    h.coord.close()


def test_q2_a_reduce_sent_twice_and_both_listed_is_cancelled_although_within_what_is_held(legacy, 
        tmp_path):
    """Two orders listed under one ref are surplus even when together they do not exceed the
    broker position: a REDUCE 1 of 2, hidden and resent (the residual broker); both are listed,
    and with the stop sized to the 1 left they would sell 3 of the 2 held."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert [o.remaining for o in h.broker.orders_with_ref(REF)] == [1, 1] and over(h) == 1
    w.hidden.clear()
    cycle(h)
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Cancelled", "Cancelled"]
    assert over(h) <= 0 and count(h, SURPLUS_EXIT_ORDER) == 1
    h.coord.close()


def test_q6_a_working_exit_beyond_a_lagging_position_read_is_not_a_surplus(tmp_path):
    """The beyond-what-is-held reason is only for an exit sent again after no-trace lookups. An
    ordinary resting close beside a position read that lags (shows 1 of the 2 held) is left
    working, exactly as before this change."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("REST")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    b = h.broker
    real = b.positions
    b.positions = lambda: [p.model_copy(update={"quantity": p.quantity - 1}) for p in real()]
    for _ in range(3):
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0 and count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    assert [o.status.value for o in b.orders_with_ref(REF)] == ["Submitted"]
    h.coord.close()


def test_q2_a_surplus_cancel_is_confirmed_only_by_the_completed_row(tmp_path):
    """The surplus order's cancel is accepted but not applied, and the broker stops listing the
    order without any completed row for it (it still works, unseen). Not listed is not ended:
    the cancel is not confirmed (SURPLUS_EXIT_CANCEL_UNCONFIRMED), no SURPLUS_EXIT_CANCELLED."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    w.hidden.add(REF)
    h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert held(h) == 0 and over(h) == 2
    real = h.broker.cancel

    def accepted_then_unlisted(ref):
        if ref == REF:
            w.hidden.add(REF)  # never applied, and no longer reported anywhere
            return None
        return real(ref)
    h.broker.cancel = accepted_then_unlisted
    w.hidden.clear()
    cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1
    assert count(h, "SURPLUS_EXIT_CANCELLED") == 0 and "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in kinds(h)
    assert over(h) == 2  # it still works at the broker: the record is true
    h.coord.close()


def test_q2_an_unconfirmed_surplus_cancel_resolves_on_the_brokers_own_record(legacy, tmp_path):
    """Not a revived exit (review S1's own resolution does not apply): the resend filled, the
    hidden original is listed working beside the flat idea and its cancel fails three times. When
    the operator cancels it by hand, the record resolves on the broker's evidence (the order
    unlisted and in the completed orders), journaled SURPLUS_EXIT_CANCELLED once."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    resend = next(o for o in h.broker.orders_with_ref(REF)
                  if o.broker_order_id != w.original().broker_order_id)
    w.fill(resend.broker_order_id)
    cycle(h)
    assert held(h) == 0 and h.coord.intent(REF).state == IntentState.FILLED
    w.cancel_mode = "fail"
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == SURPLUS_EXIT_CANCEL_ATTEMPTS
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in kinds(h) and over(h) == 2
    w.cancel_mode = None
    h.broker.cancel(REF)  # by hand at the broker
    cycle(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" not in kinds(h) and over(h) <= 0
    ev = [e for e in h.coord.store.journal(REF) if e.event == "SURPLUS_EXIT_CANCELLED"]
    assert len(ev) == 1 and ev[0].detail["evidence"].startswith("no longer listed")
    assert ev[0].detail["ended"] == {w.original().broker_order_id: "Cancelled"}  # review N5
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    marks_equal_journal(h)
    h.coord.close()


def test_q2_a_settled_exits_order_listed_beside_a_flat_idea_is_cancelled_too(tmp_path):
    """An exit held back and then settled CANCELLED by the operator (who cancelled it by hand). The
    broker shows its terminal row, so its end is proven (SETTLED_EXIT_END_PROVEN), the stop comes
    back and the publisher's next close flattens the idea. Then a contradictory broker lists the
    original working again: a second working exit beside a flat position like any other,
    cancelled and confirmed, told once; the settlement's contradiction is recorded as well.
    Round 3: before the proof the next close would be refused (the settled exit counts as
    working, review B2), so the idea reaches flat only this way."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    assert count(h, EXIT_NOT_RESENT) == 1
    w.cancel_mode = None
    h.broker.cancel(REF)  # by hand at the broker
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-sorrel-2", order_ref=REF, outcome="CANCELLED",
        confirmation=cat.settle_phrase(REF, "CANCELLED"),
        note="invented: cancelled by hand at the hawthorn desk", operator="inv-op-flax")
    assert res.status == "APPLIED", res.reasons
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert count(h, "SETTLED_EXIT_END_PROVEN") == 1
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.FILLED and held(h) == 0
    with h.broker._tx() as c:  # the broker lists the cancelled original working again
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    assert over(h) == 2
    cycle(h)
    assert over(h) <= 0 and held(h) == 0
    assert [o.status.value for o in h.broker.orders_with_ref(REF)] == ["Cancelled"]
    assert count(h, SURPLUS_EXIT_ORDER) == 1 and "SETTLED_INTENT_CONTRADICTED" in kinds(h)
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


# ------------------------------------------------------------------ round 2: the review and the owner


def _resend_resting(h: Harness, w: World) -> object:
    """A close that never reached the broker; after the not-found cancel it is sent again and the
    resend rests (a legitimate resend). Returns the resend's broker row."""
    opened(h)
    lost_ack_close(h, w, placed=False)
    h.broker.script_next_submit("REST")
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert placed(h) == 1 and held(h) == 2
    return h.broker.orders_with_ref(REF)[-1]


def test_b1_a_resend_filling_between_the_reads_works_on_and_completes_its_close(legacy, tmp_path):
    """Review round 2, B1 (and the owner's run a): the resend fills 1 of 2 while the positions
    are being read, so one read shows 1 held against 2 still listed. Before, that single read
    cancelled the legitimate resend: half closed, the other share left without a stop. Now no
    single read decides; the resend works on and completes the close: the idea ends flat."""
    h = harness(tmp_path)
    w = World(h)
    resend = _resend_resting(h, w)
    real = h.broker.positions
    armed = {"on": True}

    def positions():
        if armed["on"]:
            armed["on"] = False
            w.fill(resend.broker_order_id, 1)
        return real()
    h.broker.positions = positions
    for _ in range(4):
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0 and count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    assert [o.remaining for o in h.broker.orders_with_ref(REF)] == [1]
    w.fill(resend.broker_order_id)
    cycle(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert h.coord.intent(REF).state == IntentState.FILLED and not kinds(h)
    h.coord.close()


def test_b1_one_empty_position_read_cannot_cancel_the_resend(legacy, tmp_path):
    """Review round 2, B1 (the owner's run b): one positions read comes back empty (as after a
    reconnect). It cannot cancel the resend; the close completes and the idea ends flat."""
    h = harness(tmp_path)
    w = World(h)
    resend = _resend_resting(h, w)
    real = h.broker.positions
    armed = {"on": True}

    def positions():
        if armed["on"]:
            armed["on"] = False
            return []
        return real()
    h.broker.positions = positions
    for _ in range(4):
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0
    w.fill(resend.broker_order_id)
    cycle(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0 and not kinds(h)
    h.coord.close()


def test_n4_one_order_listed_twice_is_one_order(legacy, tmp_path):
    """Review round 2, N4: the broker lists the resend twice (one broker id). It is not "two orders
    under one ref", so the legitimate resend is not cancelled, and no stop is placed beside the
    original the residual broker still hides (before: cancelled, and a stop placed beside it)."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    b = h.broker
    oo = b.open_orders
    resend_id = b.orders_with_ref(REF)[-1].broker_order_id
    b.open_orders = lambda: oo() + [o for o in oo() if o.broker_order_id == resend_id]
    for _ in range(4):
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0
    assert not [o for o in oo() if o.order_type.value == "STP"]
    assert [o.status.value for o in b.orders_with_ref(REF)] == ["Submitted", "Submitted"]
    h.coord.close()


def test_s1_a_surplus_record_does_not_flap_and_blocks_new_exposure(tmp_path):
    """Review round 2, S1: the surplus order's cancel fails, then the broker lists and hides it in
    turn (no completed row). Its own record stays open while it is hidden (it may still work),
    is never raised twice, and blocks new exposure in the instrument. Before, review S1's rule
    resolved the shared EXIT_CANCEL_UNCONFIRMED whenever the order was not listed, and it was
    raised again at every listing."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, cancel_mode="fail")
    assert kinds(h).count("SURPLUS_EXIT_CANCEL_UNCONFIRMED") == 1
    raised = len([e for e in h.coord.store.exceptions()
                  if e.kind == "SURPLUS_EXIT_CANCEL_UNCONFIRMED"])
    for k in range(6):
        if k % 2 == 0:
            w.hidden.add(REF)
        else:
            w.hidden.clear()
        cycle(h)
        assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in kinds(h) and over(h) == 2
    assert len([e for e in h.coord.store.exceptions()
                if e.kind == "SURPLUS_EXIT_CANCEL_UNCONFIRMED"]) == raised == 1
    assert "EXIT_CANCEL_UNCONFIRMED" not in kinds(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in INSTRUMENT_BLOCKING_KINDS
    assert cat.action_for("SURPLUS_EXIT_CANCEL_UNCONFIRMED")[0] == cat.EVIDENCE
    w.cancel_mode = None
    h.broker.cancel(REF)  # by hand
    cycle(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" not in kinds(h) and over(h) <= 0
    h.coord.close()


def test_s2_an_exit_held_back_for_good_then_shown_and_hidden_again_is_not_silent(tmp_path):
    """Review round 2, S2 (and N1): held back for good after three unconfirmed cancels; the broker
    then lists the original (adopted, its record resolved) and hides it again. Before, nothing
    was open from then on (protection EXITING, nothing blocked) for up to 6 h. Now the record
    opens again at once with the cancel-bound text, once, and no row is added per sync."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    assert count(h, EXIT_NOT_RESENT) == 1
    w.hidden.clear()
    cycle(h)
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)  # adopted
    w.hidden.add(REF)
    cycle(h)
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert "it asks no more" in rec.detail and "asks again after" not in rec.detail
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    assert count(h, EXIT_NOT_RESENT) == 1
    h.coord.close()


def test_n1_the_bound_reached_by_crashes_says_it_is_not_asked_again(tmp_path):
    """Review round 2, N1: when the third request is followed by a crash every time, the record
    opened by the bound (not by an unconfirmed answer) carries the cancel-bound text."""
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)

    def arm():
        def dies(ref):
            raise SimulatedCrash("invented: the process dies as the cancel leaves")
        h.broker.cancel = dies
    arm()
    for _ in range(30):
        h.clock.advance(5)
        try:
            h.coord.recover()
        except SimulatedCrash:
            w.restart()
            arm()
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert "it asks no more" in rec.detail and "asks again after" not in rec.detail
    h.coord.close()


def test_n2_no_record_when_a_later_close_cancelled_the_adopted_original(tmp_path):
    """Review round 2, N2: the bot's cancel before a resend fails; the broker then lists the
    original, adopted working; a new publisher close cancels it in its own netting and is sent.
    The publisher's exit IS carried out (by the new close): EXIT_FOUND_BEFORE_RESEND must not
    say otherwise."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(8):
        cycle(h)
        if decided(h):
            break
    w.cancel_mode = None
    w.hidden.clear()
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.WORKING
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.FILLED and held(h) == 0
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    assert EXIT_FOUND_BEFORE_RESEND not in [e.kind for e in h.coord.store.exceptions()]
    h.coord.close()


def test_n3_a_crash_between_the_surplus_record_and_its_row_still_tells_once(tmp_path):
    """Review round 2, N3: the record is raised before its journal row; a crash between the two
    leaves the record open, and the row is journaled once at the next sighting."""
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = harness(tmp_path)
    w = World(h)
    real_log = h.coord.store.log

    def crash_at_the_row():
        def log(at, event, **kw):
            if event == SURPLUS_EXIT_ORDER:
                raise SimulatedCrash("invented: the process dies before the row")
            return real_log(at, event, **kw)
        h.coord.store.log = log
        w.cancel_mode = "fail"
    with contextlib.suppress(SimulatedCrash):
        _revived_then_flat(h, w, before_listing=crash_at_the_row)
    assert SURPLUS_EXIT_ORDER in kinds(h) and count(h, SURPLUS_EXIT_ORDER) == 0
    w.restart()
    w.cancel_mode = None
    cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 1
    assert len([e for e in h.coord.store.exceptions() if e.kind == SURPLUS_EXIT_ORDER]) == 1
    assert over(h) <= 0 and held(h) == 0
    h.coord.close()


# --- the owner's decision on review c20a

def test_c20a_a_close_beside_an_unconfirmed_cancel_is_refused_and_alerted_at_once(tmp_path):
    """The owner's decision on c20a: the revived close is hidden and the bot's cancel of it fails;
    the publisher's next close arrives. Before, it was sent and, with the hidden close alive, the
    account could reverse. Now the earlier exit's last known unfilled 2 counts as committed: the
    close is refused (nothing sent), and since no stop works for the 2 held,
    EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT opens at once, its text led by the held quantity, the
    unresolved order and the action; journaled once. Every later ordering ends flat, never short:
    here the hidden close fills unreported, then the broker reports it."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, unconfirmed=True)
    late = h.coord.intent(order_ref_for("c9", 1, "close9"))
    assert late.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in late.reasons)
    assert held(h) == 2 and over(h) <= 0
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    head = alert.detail[:300]
    assert head.startswith("2 of 2 ZZQ held by p1:open WITHOUT a working stop")
    assert REF in head and "Action: check that order at the broker now" in head
    assert h.events().count("EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT") == 1
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" in INSTRUMENT_BLOCKING_KINDS
    w.fill(w.original().broker_order_id)  # the hidden close was alive: it fills, unreported
    cycle(h)
    assert held(h) == 0
    w.hidden.clear()
    for _ in range(3):
        cycle(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0
    assert "LEDGER_REVERSAL" not in kinds(h)
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in kinds(h)  # flat
    h.coord.close()


def test_c20a_the_unconfirmed_close_listed_after_the_refusal_works_and_ends_flat(tmp_path):
    """c20a, another ordering: after the refusal the broker lists the hidden close working. It is
    the idea's live exit again (revived, counted as committed); it fills; the idea ends flat."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, unconfirmed=True)
    w.hidden.clear()
    cycle(h)
    assert held(h) == 2 and over(h) <= 0
    w.fill(w.original().broker_order_id)
    cycle(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0 and "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


def test_c20a_another_ideas_unconfirmed_exit_refuses_in_the_account_check(tmp_path):
    """Round 3, S-A (and R21): the contract-level account check. p1 and p2 each hold 2 in one
    contract; p2's REDUCE 1 has ended but its cancel is unconfirmed (that record open, so p2's
    stop covers only its other share), and an order that is not the bot's sells 1 more. p1's
    REDUCE 1 fits p1's own position, but at the broker p1's and p2's stops, the foreign order,
    p2's unconfirmed 1 and this 1 would sell 5 of 4: refused, and since p2's unconfirmed exit
    made the difference the code is UNCONFIRMED_EXIT_WOULD_OVERCOMMIT and the owner's alert
    follows. The netting had cut p1's stop to 1; the sync after the refusal sizes it back to 2,
    and the alert resolves there (round 3, S-C: no share uncovered, whatever the protection was
    before), so nothing stays open for p1."""
    from tradingbot.execution.broker import OrderIntent, OrderType
    h = harness(tmp_path)
    opened(h)
    assert h.execute("p2", open_action(entry="50.02", stop=STOP, target=TARGET)).filled_quantity == 2
    h.broker.script_next_submit("REJECT")
    p2_reduce = h.execute("c2", action("reduce2", Action.REDUCE, idea="p2:open", fraction="0.5"))
    h.coord.store.raise_exception(  # p2's reduce: ended, its cancel unconfirmed (invented)
        h.clock.now(), "EXIT_CANCEL_UNCONFIRMED", "invented: cancel not confirmed",
        idea_id="p2:open", order_ref=p2_reduce.order_ref)
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-thyme-1",
                                contract=h.broker.resolve(INSTRUMENT_ZZQ), side=OrderSide.SELL,
                                quantity=1, order_type=OrderType.LMT,
                                limit_price=Decimal("99.37")))
    cycle(h)
    assert sorted(stops_now(h)) == [1, 2]  # p2's stop sized beside its unconfirmed 1
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("reduce9", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    [alert] = [e for e in h.coord.store.exceptions()
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    assert alert.idea_id == "p1:open" and p2_reduce.order_ref in alert.detail[:300]
    assert alert.resolved_at is not None and sorted(stops_now(h)) == [1, 2]
    assert held(h) == 4
    cycle(h)
    assert sorted(stops_now(h)) == [1, 2] and "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in kinds(h)
    h.coord.close()


def test_c20a_a_partial_stop_alerts_only_the_shares_it_does_not_cover(tmp_path):
    """c20a with a stop covering part: a REDUCE 1 of 2 whose outcome is unknown (counted as
    committed, so the stop is sized to the other 1), in the state where its cancel is
    unconfirmed (that record open). The publisher's CLOSE 2 is refused, and the alert names the 1
    share without a working stop."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert [o.remaining for o in h.broker.open_orders() if o.order_type.value == "STP"] == [1]
    h.coord.store.raise_exception(  # the state an unconfirmed cancel leaves (invented here)
        h.clock.now(), "EXIT_CANCEL_UNCONFIRMED", "invented: cancel not confirmed",
        idea_id="p1:open", order_ref=REF)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED and held(h) == 2 and over(h) <= 0
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    assert alert.detail.startswith("1 of 2 ")
    assert f"{REF} (1 unfilled; its cancel is unconfirmed)" in alert.detail
    h.coord.close()


def test_c20a_an_exit_of_unknown_outcome_is_counted_once(tmp_path):
    """c20a with the account check: a REDUCE 1 of 2 of unknown outcome (counted as committed)
    whose cancel is also unconfirmed (that record open). A second REDUCE 1 fits exactly (1 + 1 =
    2 held): it is sent. Before round 2's fix the account check counted the first REDUCE twice
    (as of unknown outcome and as unconfirmed) and refused it (EXIT_WOULD_OVERCOMMIT:2+1>2)."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    h.coord.store.raise_exception(  # the state an unconfirmed cancel leaves (invented here)
        h.clock.now(), "EXIT_CANCEL_UNCONFIRMED", "invented: cancel not confirmed",
        idea_id="p1:open", order_ref=REF)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert out.state == IntentState.FILLED, out.reasons
    assert held(h) == 1 and over(h) <= 0
    h.coord.close()


# --- the owner's decision on the stop after a manual settlement

def _settled_with_hidden_close(h: Harness, w: World, outcome: str = "CANCELLED") -> None:
    """A lost-ack close placed and hidden; its cancel fails three times (held back for good); the
    operator cancels it by hand at the broker and settles it ``outcome``. The broker still hides
    the order's (now terminal) row."""
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    w.cancel_mode = None
    h.broker.cancel(REF)  # by hand: the original's row becomes terminal (Cancelled)
    h.broker.open_orders()
    res = settlement.settle_intent(
        h.coord, request_id=f"inv-rq-rowan-{outcome.lower()}", order_ref=REF, outcome=outcome,
        confirmation=cat.settle_phrase(REF, outcome),
        note="invented: cancelled by hand at the willow desk", operator="inv-op-birch")
    assert res.status == "APPLIED", res.reasons


def stops_now(h: Harness) -> list[int]:
    return [o.remaining for o in h.broker.open_orders() if o.order_type.value == "STP"]


def test_settled_a_settlement_alone_never_places_a_stop(tmp_path):
    """(a) missing: the broker shows no terminal record of the settled order (it hides it), so
    another client's order or a late fill cannot be ruled out: no stop; the record leaves
    protection to the operator and says so; no row per sync."""
    h = harness(tmp_path)
    w = World(h)
    _settled_with_hidden_close(h, w)
    for _ in range(6):
        cycle(h)
    assert not stops_now(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "left to you" in rec.detail and "cannot be ruled out" in rec.detail
    assert "A settlement alone never brings protection back" in rec.detail
    rows, recs = growth(h, 200)
    assert sum(rows) == 0 and sum(recs) == 0
    h.coord.close()


def test_settled_all_conditions_place_exactly_the_uncovered_quantity(tmp_path):
    """All present: the broker shows the settled order's terminal row, the position is confirmed
    over the reconciliation window, and every working order is accounted for: the stop comes back
    for the 2 held, and the withheld record resolves."""
    h = harness(tmp_path)
    w = World(h)
    _settled_with_hidden_close(h, w)
    cycle(h)
    assert not stops_now(h)
    w.hidden.clear()  # the broker now shows the cancelled row
    for _ in range(4):
        cycle(h)
    assert stops_now(h) == [2]
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
    h.coord.close()


def test_settled_one_odd_position_read_restarts_the_window(tmp_path):
    """(b), the window itself: in the sync where the terminal row shows, one positions read (the
    sync's own) comes back empty. It restarts the run of equal reads even though the next read
    agrees with the ledger: the stop comes back only once 2 has been read 3 times over 10 s
    again, two syncs later (a position that agrees but is not yet confirmed waits quietly)."""
    h = harness(tmp_path)
    w = World(h)
    _settled_with_hidden_close(h, w)
    cycle(h)
    real = h.broker.positions
    odd = {"on": True}

    def positions():
        if odd["on"]:
            odd["on"] = False
            return []
        return real()
    h.broker.positions = positions
    w.hidden.clear()
    cycle(h)  # the empty read, then 2: one read of 2
    assert not stops_now(h)
    cycle(h)  # 2 reads of 2 over 5 s: not yet
    assert not stops_now(h)
    cycle(h)  # 3 reads over 10 s
    assert stops_now(h) == [2] and "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
    h.coord.close()


def test_settled_a_manual_order_on_the_contract_is_accounted_for(tmp_path):
    """(c): an order that is not the bot's (a stop placed by hand for 1) works on the exit side
    of the contract. The bot cannot keep its own stop sized around it (its upkeep sizes to the
    ledger), so it places none: protection is left to the operator, and the record says so.
    Once that order is gone, the stop comes back for the 2 held."""
    from tradingbot.execution.broker import OrderIntent, OrderSide, OrderType
    h = harness(tmp_path)
    w = World(h)
    _settled_with_hidden_close(h, w)
    contract = h.broker.resolve(INSTRUMENT_ZZQ)
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-alder-1", contract=contract,
                                side=OrderSide.SELL, quantity=1, order_type=OrderType.STP,
                                stop_price=Decimal("46.93"), reduce_only=True))
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert stops_now(h) == [1]  # the manual one only
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "MANUAL-inv-alder-1" in rec.detail
    h.broker.cancel("MANUAL-inv-alder-1")
    for _ in range(4):
        cycle(h)
    assert stops_now(h) == [2] and "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
    h.coord.close()


def test_settled_an_unconfirmed_position_keeps_the_stop_away(tmp_path):
    """(b): the terminal row is shown, but the broker's position read differs from the ledger
    (it lags at 1): never confirmed, so no stop is placed, and the record says why at once
    (a position that agrees with the ledger but has not yet been read over the window waits
    quietly: that wait ends within settle_seconds)."""
    h = harness(tmp_path)
    w = World(h)
    _settled_with_hidden_close(h, w)
    real = h.broker.positions
    h.broker.positions = lambda: [p.model_copy(update={"quantity": 1}) for p in real()]
    w.hidden.clear()
    for _ in range(6):
        cycle(h)
    assert not stops_now(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "differs from the ledger" in rec.detail
    h.coord.close()


def test_settled_flat_places_nothing(tmp_path):
    """Flat: the operator settles the held-back close FILLED (it filled at the broker, hidden);
    the idea is flat and nothing is placed."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    w.cancel_mode = None
    w.fill(w.original().broker_order_id)
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-rowan-f", order_ref=REF, outcome="FILLED", quantity=2,
        avg_price="49.98", confirmation=cat.settle_phrase(REF, "FILLED", 2, "49.98"),
        note="invented: it filled, says the willow desk", operator="inv-op-birch")
    assert res.status == "APPLIED", res.reasons
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert held(h) == 0 and h.coord.ledger()[0].quantity == 0 and not stops_now(h)
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
    h.coord.close()


# --- review round 2: each piece of the reconciliation window and the conditions mutants found


def _excess_resend(h: Harness, w: World):
    """The owner's run (c): the residual broker lets the resend be placed beside the hidden
    original; the original then fills unreported. Returns the resend's broker row."""
    opened(h)
    lost_ack_close(h, w)
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert placed(h) == 2
    w.fill(w.original().broker_order_id)
    assert held(h) == 0 and over(h) == 2
    return h.broker.orders_with_ref(REF)[-1]


@pytest.mark.parametrize(("cadence", "at_sync"), [(10, 3), (2, 7), (5, 3), (3, 5), (1, 11)])
def test_b1_the_window_needs_both_the_read_count_and_the_span(legacy, tmp_path, cadence, at_sync):
    """B1's window is 3 reads (exit_no_trace_lookups) AND 10 s (settle_seconds), each counted read
    at least 5 s (settle_seconds / 2) after the previous counted one (round 3, N-a): at a 10 s
    cadence 2 reads already span 10 s but are too few (cancelled at the third sync); at 2 s the
    counted reads are those of syncs 1, 4 and 7 (12 s); at 3 s syncs 1, 3 and 5 (12 s); at 1 s
    syncs 1, 6 and 11 (10 s)."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    _excess_resend(h, w)
    for k in range(1, at_sync):
        cycle(h, cadence)
        assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0, k
    cycle(h, cadence)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1 and over(h) <= 0
    h.coord.close()


def test_b1_the_fresh_reread_must_show_the_same_position(legacy, tmp_path):
    """B1's last step: a lagging position read (0, while the ledger and the broker hold 2) is
    the same on every read of the window, but the fresh re-read made before any cancel shows 1:
    the reads disagree, so nothing is decided and the legitimate resend is never cancelled."""
    h = harness(tmp_path)
    w = World(h)
    _resend_resting(h, w)
    inside = {"on": False}
    real_check = h.coord._resend_beyond_held

    def check(*a, **k):
        inside["on"] = True
        try:
            return real_check(*a, **k)
        finally:
            inside["on"] = False
    h.coord._resend_beyond_held = check
    real = h.broker.positions

    def positions():
        rows = real()
        if inside["on"]:
            return [p.model_copy(update={"quantity": 1}) for p in rows]
        return [p for p in rows if p.contract.symbol != SYMBOL]  # reads 0 (lagging)
    h.broker.positions = positions
    for _ in range(6):
        cycle(h)
    assert count(h, SURPLUS_EXIT_ORDER) == 0 and count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    assert [o.remaining for o in h.broker.orders_with_ref(REF)] == [2]
    h.coord.close()


def test_s1_a_cancel_confirmed_later_resolves_the_record_in_that_sync(tmp_path):
    """S1: the surplus order's first cancel fails (its record opens); the next one, at the next
    listing, is confirmed: the record resolves in that same sync, on the confirmed cancel."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, cancel_mode="fail")
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in kinds(h)
    w.cancel_mode = None
    cycle(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" not in kinds(h) and over(h) <= 0
    [row] = [e for e in h.coord.store.journal(REF) if e.event == "SURPLUS_EXIT_CANCELLED"]
    assert row.detail["evidence"] == "cancel confirmed"
    h.coord.close()


def test_c20a_a_close_that_cancels_the_unconfirmed_exit_itself_goes_out(tmp_path):
    """c20a: after the refusal the broker lists the earlier close working, and its cancel works
    again. The publisher's next close cancels it in its own netting and confirms that cancel:
    that exit no longer counts, so the close is sent, fills, and the idea ends flat."""
    h = harness(tmp_path)
    w = World(h)
    _revived_then_flat(h, w, unconfirmed=True)
    w.cancel_mode = None
    w.hidden.clear()
    cycle(h)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c10", action("close10", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.FILLED, out.reasons
    assert held(h) == 0 and over(h) <= 0 and "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


def test_n2_the_executed_count_uses_the_broker_row_when_the_ledger_lags(tmp_path):
    """N2: the original part-filled 1 while hidden; the bot's cancel before a resend reaches and
    ends it; its row then shows Cancelled with 1 filled while that execution is still not
    reported. EXIT_FOUND_BEFORE_RESEND counts 1 executed (the broker row), not the ledger's 0."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)
    orig = w.original()
    w.fill(orig.broker_order_id, 1)
    ex = h.broker.executions
    h.broker.executions = lambda since=None: [f for f in ex(since)
                                              if f.broker_order_id != orig.broker_order_id]
    for _ in range(8):
        cycle(h)
        if EXIT_FOUND_BEFORE_RESEND in kinds(h):
            break
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == EXIT_FOUND_BEFORE_RESEND]
    assert "1 of 2 executed" in rec.detail
    h.coord.close()


def test_b1_a_short_ideas_cover_within_what_is_held_is_never_cancelled(legacy, tmp_path):
    """The buy side of the beyond-held rule: a short idea's resent cover (BUY 2) rests while an
    order that is not the bot's sells 1 more, so the broker is short 3 against the ledger's 2.
    The position differs from the ledger over the whole window, but the cover fits inside what
    is held on its side: it is never cancelled (the rule reads the short side as room)."""
    from tradingbot.execution.broker import OrderIntent, OrderType
    from tradingbot.models import PositionSide
    h = Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                            max_notional_usd=Decimal(1000)),
                risk_families=((SYMBOL, "STK", "1"),))
    World(h)
    h.execute("p1", open_action(entry="49.98", stop="52.63", target="45.11",
                                side=PositionSide.SHORT))
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open", side=PositionSide.SHORT))
    h.broker.script_next_submit("REST")
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert count(h, "SUBMIT") == 2 and held(h) == -2
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-sorrel-1",
                                contract=h.broker.resolve(INSTRUMENT_ZZQ), side=OrderSide.SELL,
                                quantity=1, order_type=OrderType.MKT))
    assert held(h) == -3
    for _ in range(5):
        cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    assert [(o.side, o.remaining) for o in h.broker.orders_with_ref(REF)] == [(OrderSide.BUY, 2)]
    h.coord.close()


# ------------------------------------------------------------------ round 3: the review's reply_2


def _settled_reduce(h: Harness, w: World) -> None:
    """Review R5's shape: long 2 with a stop for 2; a publisher REDUCE of 1 whose acknowledgement
    is lost, placed and hidden; its cancel before a resend fails 3 times (held back for good, the
    REDUCE still committed: the stop stays at 1); the operator settles it CANCELLED. The order
    in fact still works, hidden (what the owner says cannot be ruled out)."""
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    assert count(h, EXIT_NOT_RESENT) == 1 and stops_now(h) == [1]
    w.cancel_mode = None


def _settle(h: Harness, outcome: str = "CANCELLED", tag: str = "a") -> None:
    res = settlement.settle_intent(
        h.coord, request_id=f"inv-rq-larkspur-{tag}", order_ref=REF, outcome=outcome,
        confirmation=cat.settle_phrase(REF, outcome),
        note="invented: the juniper desk says it is gone", operator="inv-op-wren")
    assert res.status == "APPLIED", res.reasons


@pytest.mark.parametrize("variant", ["hidden", "listed", "lagging", "foreign", "all"])
def test_b2_a_settled_reduce_keeps_its_stop_until_the_broker_proves_its_end(tmp_path, variant):
    """Review round 3, B2 (run R5 and its variants). Before, the settlement alone made the next
    sync size the stop from 1 back up to 2 beside the REDUCE that still works; when it then filled
    and the price crossed the stop, the account went short 1. Now the settled REDUCE counts as
    working for its unfilled 1 until the broker's own records prove its end, so each missing
    piece of evidence keeps the stop at 1, with STOP_WITHHELD_AFTER_SETTLEMENT for the share it
    leaves to the operator: ``hidden`` (no terminal record), ``listed`` (the broker lists it
    working: the settlement is contradicted and it is the idea's working exit again),
    ``lagging`` (terminal record shown, but the position read differs from the ledger),
    ``foreign`` (an order that is not the bot's sells on the exit side). ``all``: the operator
    cancelled it by hand and the broker shows its terminal record, the position is confirmed:
    SETTLED_EXIT_END_PROVEN once, the stop is sized to exactly the 2 held, the record resolves."""
    from tradingbot.execution.broker import OrderIntent, OrderType
    h = harness(tmp_path)
    w = World(h)
    _settled_reduce(h, w)
    if variant in ("lagging", "foreign", "all"):
        h.broker.cancel(REF)  # by hand: its row is terminal now
    _settle(h)
    if variant != "hidden":
        w.hidden.clear()
    if variant == "lagging":
        real = h.broker.positions
        h.broker.positions = lambda: [p.model_copy(update={"quantity": 1}) for p in real()]
    if variant == "foreign":
        h.broker.submit(OrderIntent(order_ref="MANUAL-inv-sage-1",
                                    contract=h.broker.resolve(INSTRUMENT_ZZQ),
                                    side=OrderSide.SELL, quantity=1, order_type=OrderType.LMT,
                                    limit_price=Decimal("99.41")))
    for _ in range(4):
        cycle(h)
    if variant == "all":
        assert stops_now(h) == [2] and count(h, "SETTLED_EXIT_END_PROVEN") == 1
        assert "STOP_WITHHELD_AFTER_SETTLEMENT" not in kinds(h)
        h.coord.close()
        return
    # Never sized up beside it (with the lagging read the broker's 1, less the 1 that may still
    # work, leaves nothing to cover: N1's cap).
    assert stops_now(h) == ([] if variant == "lagging" else [1])
    assert count(h, "SETTLED_EXIT_END_PROVEN") == 0
    if variant == "listed":
        assert "SETTLED_INTENT_CONTRADICTED" in kinds(h)
    else:
        [rec] = [e for e in h.coord.store.exceptions(open_only=True)
                 if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
        # The settled order's own record (its count of shares without a stop is the alert's).
        assert rec.detail.startswith(f"{REF}, settled by you CANCELLED, may still sell 1 of "
                                     "the 2 ZZQ held by p1:open")
    if variant in ("hidden", "listed"):
        w.fill(w.original().broker_order_id)  # the REDUCE that still worked fills
        h.broker.set_quote(SYMBOL, "45.07", "45.11")  # the price falls through the stop
        for _ in range(3):
            cycle(h)
        assert held(h) == 0  # never short
    h.coord.close()


def test_b2_the_withheld_text_follows_the_missing_condition_without_a_row_per_sync(tmp_path):
    """Review round 3, N-e: the record says what is missing NOW. First no terminal record (the
    order hidden); then the terminal record shows but the position read differs: the text is
    rewritten once (one STOP_WITHHELD_REASON row), and further syncs add nothing."""
    h = harness(tmp_path)
    w = World(h)
    _settled_reduce(h, w)
    h.broker.cancel(REF)
    _settle(h)
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "terminal record of 0 of the 1" in rec.detail
    real = h.broker.positions
    h.broker.positions = lambda: [p.model_copy(update={"quantity": 1}) for p in real()]
    w.hidden.clear()
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == "STOP_WITHHELD_AFTER_SETTLEMENT"]
    assert "differs from the ledger" in rec.detail and count(h, "STOP_WITHHELD_REASON") == 1
    rows, recs = growth(h, 50)  # N1's one-off resize once the lower read is confirmed, then quiet
    assert sum(rows[5:]) == 0 and sum(recs) == 0 and count(h, "STOP_WITHHELD_REASON") == 1
    h.coord.close()


def _p1_unconfirmed_close(h: Harness, w: World) -> None:
    """Review R6's shape for p1 (c20b without the publisher's own close): its close is rejected,
    its stop placed again, the close then shown working (revived), hidden and listed as its old
    rejection; review S1's cancel of it fails, so EXIT_CANCEL_UNCONFIRMED is open; p1 has no
    stop."""
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    with h.broker._tx() as c:
        c.execute("UPDATE sim_orders SET status='Submitted', held=1 WHERE order_ref=?", (REF,))
    cycle(h)
    b = h.broker
    co = b.completed_orders
    w.hidden.add(REF)
    b.completed_orders = lambda since=None: co(since) + [
        o.model_copy(update={"status": OrderStatus.REJECTED}) for o in b.orders_with_ref(REF)
        if o.status.value in WORKING]
    w.cancel_mode = "fail"
    for _ in range(4):
        cycle(h)
    w.cancel_mode = None
    b.completed_orders = co
    assert "EXIT_CANCEL_UNCONFIRMED" in kinds(h)


@pytest.mark.parametrize("p2_stop", ["working", "cancelled"])
def test_s_a_two_ideas_the_beside_check_uses_this_ideas_own_position(tmp_path, p2_stop):
    """Review round 3, S-A (run R6): p2 holds 2 with its stop; p1 holds 2 beside its own close whose
    cancel is unconfirmed. The publisher's CLOSE of p1: p1's unconfirmed 2 and this 2 exceed p1's
    own 2. Before, the check compared with the contract's 4: with p2's stop working the account
    check refused it with no owner's alert; with p2's stop and target cancelled (no working
    exit-side order of p2) it was SENT, and with p1's hidden close alive the two sold p2's
    shares. Now it is refused in both variants, with the
    alert; when p1's hidden close then fills, p1 is flat and p2 still holds its 2."""
    h = harness(tmp_path)
    w = World(h)
    assert h.execute("p2", open_action(entry="50.02", stop=STOP, target=TARGET)).filled_quantity == 2
    _p1_unconfirmed_close(h, w)
    if p2_stop == "cancelled":  # no working exit-side order of p2 (stop and target)
        p2 = next(p for p in h.coord.ledger() if p.idea_id == "p2:open")
        h.broker.cancel(p2.stop_ref)
        h.broker.cancel(p2.target_ref)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" in kinds(h)
    w.hidden.clear()
    w.fill(w.original().broker_order_id)
    for _ in range(3):
        cycle(h)
    ledger = {p.idea_id: p.quantity for p in h.coord.ledger()}
    assert ledger == {"p1:open": 0, "p2:open": 2} and held(h) == 2
    assert "LEDGER_REVERSAL" not in kinds(h)
    h.coord.close()


def test_s_b_the_surplus_order_of_a_filled_exit_still_counts(legacy, tmp_path):
    """Review round 3, S-B (run R7): a REDUCE of 1 is placed and hidden, its cancel answered "not
    found" (the residual broker), and the resend fills: the REDUCE is FILLED and p1 holds 1. The
    original is then listed working with 1 left ("already filled"); its cancel fails, so
    SURPLUS_EXIT_CANCEL_UNCONFIRMED opens (remaining 1 journaled); the broker hides it again.
    Before, c20a counted it as 1 - 1 filled = 0: the publisher's CLOSE of the 1 was sent, and when
    the surplus REDUCE filled the account went short 1. Now it counts for the remaining 1: p1's
    stop is not sized beside it, the CLOSE is refused with the owner's alert, and the account
    never goes short."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    w.resend_rests = False
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    for _ in range(8):
        cycle(h)
        if count(h, "SUBMIT") == 2:
            break
    assert h.coord.intent(REF).state == IntentState.FILLED and held(h) == 1
    w.cancel_mode = "fail"
    w.hidden.clear()
    cycle(h)
    assert "SURPLUS_EXIT_CANCEL_UNCONFIRMED" in kinds(h)
    w.hidden.add(REF)
    w.cancel_mode = None  # the broker cancels other orders again (the hidden one is not listed)
    cycle(h)
    assert stops_now(h) == []  # the surplus 1 counts as working beside the 1 held
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT"]
    assert alert.detail.startswith("1 of 1 ") and "its surplus cancel is unconfirmed" in alert.detail
    w.fill(w.original().broker_order_id)  # the surplus REDUCE fills
    for _ in range(3):
        cycle(h)
    assert held(h) == 0 and over(h) <= 0
    h.coord.close()


def test_s_c_the_alert_resolves_once_a_stop_covers_every_share(tmp_path):
    """Review round 3, S-C (run R8): the partial-stop shape, then the earlier REDUCE ends (its
    record resolved, the order cancelled by hand and adopted). Protection read CONFIRMED before
    (stop 1 for the 1 not committed) and again after (stop sized to 2): before, the alert stayed
    open while a stop covered both shares; now it resolves."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    h.coord.store.raise_exception(
        h.clock.now(), "EXIT_CANCEL_UNCONFIRMED", "invented: cancel not confirmed",
        idea_id="p1:open", order_ref=REF)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED and stops_now(h) == [1]
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" in kinds(h)
    h.coord.store.resolve_exceptions(h.clock.now(), "EXIT_CANCEL_UNCONFIRMED",
                                     idea_id="p1:open", order_ref=REF)
    h.broker.cancel(REF)  # by hand
    w.hidden.clear()
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.CANCELLED and stops_now(h) == [2]
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in kinds(h)
    h.coord.close()


def test_b1_a_fill_right_after_the_order_reread_still_lets_the_cancel_go(legacy, tmp_path):
    """Review round 3, R06: the fresh re-read reads the positions, THEN the open orders. A fill of
    the excess resend landing right after the open-orders re-read cannot make the two reads
    disagree (both were taken before it): the cancel goes out in that sync and the rest of the
    resend is cancelled. Read in the other order, the fill would land between the two reads and
    the decision would wait for a new window, the rest still working beyond what is held."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    resend = _excess_resend(h, w)
    inside = {"on": False, "done": False}
    real_check, real_orders = h.coord._resend_beyond_held, h.broker.open_orders

    def check(*a, **k):
        inside["on"] = True
        try:
            return real_check(*a, **k)
        finally:
            inside["on"] = False

    def open_orders():
        rows = real_orders()
        if inside["on"] and not inside["done"]:
            inside["done"] = True
            w.fill(resend.broker_order_id, 1)
        return rows
    h.coord._resend_beyond_held = check
    h.broker.open_orders = open_orders
    for _ in range(3):
        cycle(h)
    assert inside["done"] and count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1
    assert [o.status.value for o in h.broker.orders_with_ref(REF)][-1] == "Cancelled"
    assert held(h) == -1  # the 1 that filled; the rest never did
    h.coord.close()


def test_n_a_several_reads_within_one_sync_count_once(legacy, tmp_path):
    """Review round 3, N-a (run R4): on a real clock every position read has its own time. Here
    the clock ticks 1 ms per call and every 10 s cycle reads twice (a recover and a sync right
    after it). A read counts only 5 s after the previous counted one, so the excess resend is
    cancelled at the third cycle (20 s), never at the second (which 4 reads spanning 10 s would
    have allowed before)."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    _excess_resend(h, w)

    def ticking():
        h.clock.advance(0.001)
        return h.clock.now()
    h.coord.clock = ticking

    def two_reads():
        cycle(h, 10)
        with contextlib.suppress(BrokerUnreadable):
            h.coord.sync()
    two_reads()
    two_reads()
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    two_reads()
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1
    h.coord.close()


@pytest.mark.parametrize("event", ["restart", "failed_read"])
def test_b1_a_restart_or_a_failed_read_restarts_the_window(legacy, tmp_path, event):
    """Review round 3, N-b (runs R2, R3): the window is in memory; a restart, or any failed broker
    read (which clears the position runs), starts it again. At a 5 s cadence the excess resend is
    then cancelled 10 s after the event (sync 5 instead of sync 3), its remainder working beyond
    what is held all the while."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    _excess_resend(h, w)
    cycle(h)
    cycle(h)
    if event == "restart":
        w.restart()
    else:
        h.broker.lookup_failures = 1
    cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0
    cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 0 and over(h) == 2
    cycle(h)
    if event == "failed_read":
        cycle(h)
    assert count(h, SURPLUS_EXIT_CANCEL_REQUESTED) == 1
    h.coord.close()


def test_n_c_a_later_reduce_does_not_silence_the_found_record(tmp_path):
    """Review round 3, N-c, under rule R: a REDUCE of 1 is placed and hidden; the bot's cancel
    before a resend takes effect 30 s later; the original is reported while still pending
    (adopted working); the publisher's next REDUCE of 1 is sent beside it (it does not cancel
    it); the original's cancel then takes effect and it ends unfilled. The publisher's later exit
    decides (decision 2: SUPERSEDED): no replacement, and the operator is told once
    (EXIT_REPLACEMENT_NOT_SENT, before: EXIT_FOUND_BEFORE_RESEND)."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    h.broker.pending_seconds = 30.0
    for _ in range(8):
        cycle(h)
        if decided(h):
            break
    w.hidden.clear()
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.WORKING
    h.broker.pending_seconds = 0.0
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    later = h.execute("c9", action("close9", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert later.state in (IntentState.FILLED, IntentState.WORKING)
    for _ in range(8):
        cycle(h)
        if h.coord.intent(REF).state == IntentState.CANCELLED:
            break
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    [row] = [e for e in h.coord.store.journal(REF) if e.event == EXIT_REPLACEMENT_NOT_SENT]
    assert row.detail["why"] == "SUPERSEDED" and count(h, EXIT_REPLACEMENT_RECORDED) == 0
    assert EXIT_REPLACEMENT_NOT_SENT in kinds(h)
    h.coord.close()


def test_n_g_a_crash_between_the_alert_and_the_refusal_loses_nothing(tmp_path):
    """Review round 3, N-g: the owner's alert is raised before the refusal is recorded. The process
    dies in between: the alert is open; after the restart the recorded close goes through the
    same checks, is refused, and the alert is not raised twice."""
    from tradingbot.execution.sim_broker import SimulatedCrash
    h = harness(tmp_path)
    w = World(h)
    _p1_unconfirmed_close(h, w)
    real = h.coord._exit_not_netted

    def dies(*a, **k):
        raise SimulatedCrash("invented: the process dies before the refusal")
    h.coord._exit_not_netted = dies
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    with contextlib.suppress(SimulatedCrash):
        h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" in kinds(h)
    assert real is not None
    w.restart()
    cycle(h)
    close9 = h.coord.intent(order_ref_for("c9", 1, "close9"))
    assert close9.state == IntentState.REFUSED and held(h) == 2
    assert h.events().count("EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT") == 1
    h.coord.close()


# --- round 3, the worker's own verification of the round-3 commit

PAPER = {**BOUNDED, "protective_tif": "DAY", "confirm_attempts": 10}


@pytest.mark.parametrize("config", [BOUNDED, PAPER], ids=["bounded", "paper"])
@pytest.mark.parametrize("outcome", ["CANCELLED", "NOT_AT_BROKER"])
def test_the_bounded_mode_keeps_mains_stop_after_a_settlement(tmp_path, config, outcome):
    """The settlement rule is the default mode's. In the bounded mode (the paper experiments) an
    exit settled NOT_AT_BROKER or CANCELLED gives its idea the stop back on the settlement, as on
    main: the first round-3 commit kept the settled ref out of the stop's way in every mode, so
    there the idea stayed without a stop (UNPROTECTED_POSITION) and the journal differed from
    main's. The idea holds a plain stop (no target: the bounded mode places only a plain stop
    again)."""
    h = harness(tmp_path, **config)
    w = World(h)
    out = h.execute("p1", open_action(entry="50.02", stop=STOP, target=None))
    assert out.filled_quantity == 2
    lost_ack_close(h, w, placed=outcome == "CANCELLED")
    if outcome == "CANCELLED":
        h.broker.cancel(REF)  # by hand at the broker
    w.hidden.clear()
    _settle(h, outcome, tag=f"b-{outcome.lower()}")
    for _ in range(3):
        cycle(h)
    assert stops_now(h) == [2] and count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
    assert "UNPROTECTED_POSITION" not in kinds(h)
    assert "STOP_WITHHELD_AFTER_SETTLEMENT" not in h.events()
    assert not h.coord._settled_open
    h.coord.close()


def test_s_b_a_settled_exit_later_filled_still_counts_its_unconfirmed_surplus_order(tmp_path):
    """S-B beside the settlement rule: a REDUCE of 1 is settled CANCELLED, then the broker shows it
    filled after all (the settlement contradicted: the intent is FILLED, p1 holds 1). A second
    order under its ref works with 1 left and its cancel is unconfirmed (invented: that record and
    its row are written here, as the S-C test does). The settlement no longer counts the exit,
    but the unconfirmed surplus cancel does: the bot's stop is not sized beside it and the
    publisher's CLOSE of the 1 is refused with the owner's alert. Before, the settled ref was
    skipped once its intent had filled, whatever record was open for it."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    cycle(h)
    _settle(h, tag="sb")
    w.fill(w.original().broker_order_id)
    w.hidden.clear()
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.FILLED and held(h) == 1
    now = h.clock.now()
    h.coord.store.log(now, "SURPLUS_EXIT_NOT_CANCELLED", order_ref=REF, idea_id="p1:open",
                      bound=SURPLUS_EXIT_CANCEL_ATTEMPTS, remaining=1,
                      broker_order_ids=["9917"])
    h.coord.store.raise_exception(now, "SURPLUS_EXIT_CANCEL_UNCONFIRMED",
                                  "invented: a second order under the ref, cancel unconfirmed",
                                  idea_id="p1:open", order_ref=REF)
    cycle(h)
    assert stops_now(h) == []  # the surplus 1 counts as working beside the 1 held
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" in kinds(h)
    h.coord.close()


def test_c20a_a_stop_the_broker_would_not_cut_still_covers_every_share_no_alert(tmp_path):
    """c20a's alert is for shares WITHOUT a working stop (round 2's test of this, replaced in round
    3: since round 3 the unconfirmed exit counts as committed, so the sync before the publisher's
    close cancels the stop beside it and the alert is due). Here the broker refuses every cancel
    and resize of that stop, so it still covers the 2 held when the publisher's close is refused
    beside the unconfirmed one: the refusal stands (EXIT_NOT_NETTED), and no alert claims shares
    without a stop."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("REJECT")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert stops_now(h) == [2]
    stop_ref = h.coord.ledger()[0].stop_ref
    cancel, modify = h.broker.cancel, h.broker.modify

    def cancel_(ref):
        if ref == stop_ref:
            raise BrokerError("invented: the hawthorn desk will not cancel that stop")
        return cancel(ref)

    def modify_(ref, **kw):
        if ref == stop_ref:
            raise BrokerError("invented: the hawthorn desk will not resize that stop")
        return modify(ref, **kw)
    h.broker.cancel, h.broker.modify = cancel_, modify_
    h.coord.store.raise_exception(  # the state review S1 leaves after an unconfirmed cancel
        h.clock.now(), "EXIT_CANCEL_UNCONFIRMED", "invented: cancel not confirmed",
        idea_id="p1:open", order_ref=REF)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED and held(h) == 2
    assert any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    assert stops_now(h) == [2]
    assert "EXIT_NOT_NETTED" in kinds(h) and "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in kinds(h)
    h.coord.close()


def test_s1_no_stop_is_placed_again_beside_the_exits_own_unconfirmed_surplus_cancel(tmp_path):
    """Review S1 (round 2) and R10: a CLOSE rests, its netting having cancelled the stop; a second
    order under its ref works with 2 left and its cancel is unconfirmed (invented: that record and
    its row are written here, as the S-C test does). The CLOSE's own order is then cancelled by
    hand, so the exit ends unfilled and would owe the idea its stop back. While its surplus
    order may still work, no stop is placed again, not even for the moment before the upkeep
    would size it down (the guard is the only one here: the exit's attempts were all
    acknowledged, so nothing marks them absent)."""
    h = harness(tmp_path)
    opened(h)
    h.broker.script_next_submit("REST")
    out = h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.WORKING and stops_now(h) == []
    now = h.clock.now()
    h.coord.store.log(now, "SURPLUS_EXIT_NOT_CANCELLED", order_ref=REF, idea_id="p1:open",
                      bound=SURPLUS_EXIT_CANCEL_ATTEMPTS, remaining=2, broker_order_ids=["9923"])
    h.coord.store.raise_exception(now, "SURPLUS_EXIT_CANCEL_UNCONFIRMED",
                                  "invented: a second order under the ref, cancel unconfirmed",
                                  idea_id="p1:open", order_ref=REF)
    h.broker.cancel(REF)  # by hand: the CLOSE's own order ends unfilled
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.CANCELLED
    assert count(h, "PROTECTIVE_STOP_REPLACE_SUBMIT") == 0 and stops_now(h) == []
    h.coord.close()


def test_n_e_a_skip_reason_is_journaled_once_whatever_its_numbers(tmp_path):
    """Review round 3, N-e: PROTECTIVE_STOP_NOT_REPLACED is journaled once per reason, whatever
    numbers its text carries. An order that is not the bot's sells 2 on the contract; the
    publisher's CLOSE is then refused by the account check after its netting cancelled the stop,
    so the stop is owed back, but nothing is left to cover ("nothing to cover: ... broker room 0
    ..."). That order then grows to 3 (broker room -1): the same reason with other numbers adds
    no row, also after a restart."""
    from tradingbot.execution.broker import OrderIntent, OrderType
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-sorrel-1",
                                contract=h.broker.resolve(INSTRUMENT_ZZQ), side=OrderSide.SELL,
                                quantity=2, order_type=OrderType.LMT,
                                limit_price=Decimal("99.53")))
    out = h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.REFUSED and "EXIT_STOP_CANCELLED" in h.events(REF)
    cycle(h)
    assert stops_now(h) == [] and count(h, "PROTECTIVE_STOP_NOT_REPLACED") == 1
    h.broker.modify("MANUAL-inv-sorrel-1", quantity=3)
    cycle(h)
    w.restart()
    for _ in range(3):
        cycle(h)
    reasons = [e.detail.get("reason") for e in h.coord.store.journal(REF)
               if e.event == "PROTECTIVE_STOP_NOT_REPLACED"]
    assert len(reasons) == 1 and reasons[0].startswith("nothing to cover:"), reasons
    h.coord.close()


def test_the_bounded_mode_refuses_a_second_exit_with_mains_code_and_no_c20a_alert(tmp_path):
    """c20a is the default mode's (R24). In the bounded mode a REDUCE of 1 rests past its validity
    and its expiry cancel fails, so its EXIT_CANCEL_UNCONFIRMED is open and it stays WORKING
    (counted as committed, as on main). The publisher's REDUCE of everything is refused as on
    main, EXIT_EXCEEDS_UNCOMMITTED_POSITION, with no UNCONFIRMED_EXIT_WOULD_OVERCOMMIT code and
    no EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT alert."""
    h = harness(tmp_path, **BOUNDED)
    w = World(h)
    opened(h)
    h.broker.script_next_submit("REST")
    first = h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    assert first.state == IntentState.WORKING
    w.cancel_mode = "fail"
    cycle(h, 11)
    assert "EXIT_CANCEL_UNCONFIRMED" in kinds(h)
    assert h.coord.intent(REF).state == IntentState.WORKING
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c9", action("close9", Action.REDUCE, idea="p1:open", fraction="1"))
    assert out.state == IntentState.REFUSED
    assert any(r.startswith("EXIT_EXCEEDS_UNCOMMITTED_POSITION") for r in out.reasons), out.reasons
    assert not any(r.startswith("UNCONFIRMED_EXIT_WOULD_OVERCOMMIT") for r in out.reasons)
    assert "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT" not in h.events()
    h.coord.close()
