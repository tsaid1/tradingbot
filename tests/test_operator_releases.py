"""The two operator releases of the default exit mode (release_exit_absent, attribute_executions)."""

# (Kept as comments: every string literal of a test module is read as an invented post by the
# interpreter corpus of tests/_decision_corpus.py, and this prose is not one.)
#
# The owner's decision 61, point 3, with the clarifications of decision 62:
#
# * RELEASE <ref> ABSENT_AT_BROKER_ALL_CLIENTS (settlement.release_exit_absent): the owner attests
#   that an exit of unknown outcome held back, or one settled NOT_AT_BROKER / CANCELLED and not
#   proven ended, is absent at the broker for every client. It stands in for the terminal records
#   only: the broker must still confirm the position over the window and show every working
#   exit-side order to be the bot's, and nothing under the ref may show since. Then
#   ATTESTED_EXIT_RELEASED once and only the bot's own protective stop follows. Never a replacement,
#   never another order. Anything under the ref seen later voids the attestation for good.
# * ATTRIBUTE <idea> <exec>=<qty>,... (settlement.attribute_executions): after a manual exit the
#   owner allocates the broker's own executions to one idea. An allocation (execution, idea) exists
#   once; the sum over ideas never exceeds the fill; an idea never gets more than it holds; the
#   ledger never moves further from (or past) the broker's position. One transaction under the
#   store's write lock.
# * Both are refused in the bounded mode (RELEASE_NOT_APPLICABLE), journal their fixed event name
#   with status APPLIED or REFUSED, and send, amend and cancel nothing.
#
# World: the FIRST order placed under the close's ref is left out of open orders, executions and
# completed orders while ``hidden`` holds the ref; positions are never hidden. ``cancel_mode``
# "fail" makes every cancel fail. Every submission the broker receives is recorded in ``sent``.
# SimBroker (strict), the invented ticker ZZQ, invented levels and wording only.

from __future__ import annotations

import contextlib
import threading
from decimal import Decimal

import pytest
from execution_harness import INSTRUMENT, SYMBOL, Harness, action, open_action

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
from tradingbot.execution.coordinator import BrokerUnreadable, order_ref_for
from tradingbot.execution.sim_broker import SimulatedCrash
from tradingbot.execution.store import ExecutionStore, IntentState
from tradingbot.models import Action, MockPolicy

STOP, TARGET = "47.29", "55.73"
FALLEN = ("46.71", "46.75")  # through the stop
REF = order_ref_for("c1", 1, "close1")
WORKING = {s.value for s in WORKING_STATUSES}
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}
NOTE = "invented: the heron desk checked every client"
OP = "inv-op-wren"


class World:
    def __init__(self, h: Harness):
        self.h = h
        self.hidden: set[str] = set()
        self.cancel_mode: str | None = None
        self.sent: list[tuple[str, str, str, int]] = []
        self.unreported: set[str] = set()  # refs whose executions the broker does not report
        self.install()

    def original(self):
        rows = self.h.broker.orders_with_ref(REF)
        return rows[0] if rows else None

    def hidden_ids(self) -> set[str]:
        o = self.original()
        return {o.broker_order_id} if REF in self.hidden and o is not None else set()

    def install(self) -> None:
        b = self.h.broker
        oo, ex, co, cancel, submit = (b.open_orders, b.executions, b.completed_orders, b.cancel,
                                      b.submit)

        def open_orders():
            ids = self.hidden_ids()
            return [o for o in oo() if o.broker_order_id not in ids]

        def executions(since=None):
            ids = self.hidden_ids()
            return [f for f in ex(since) if f.broker_order_id not in ids
                    and f.order_ref not in self.unreported]

        def completed_orders(since=None):
            ids = self.hidden_ids()
            return [o for o in co(since) if o.broker_order_id not in ids]

        def cancel_(ref):
            if self.cancel_mode == "fail":
                raise BrokerError("invented: the cancel request of the kestrel desk failed")
            return cancel(ref)

        def submit_(order, children=()):
            for o in (order, *children):
                self.sent.append((o.order_ref, o.order_type.value, o.side.value, o.quantity))
            return submit(order, children)

        b.open_orders, b.executions, b.completed_orders = open_orders, executions, completed_orders
        b.cancel, b.submit = cancel_, submit_

    def fill_original(self, qty=None) -> None:
        b = self.h.broker
        o = self.original()
        with b._tx() as c:
            b._settle(c)
            row = c.execute("SELECT * FROM sim_orders WHERE broker_order_id=?",
                            (int(o.broker_order_id),)).fetchone()
            q = b._quote_for(c, b._contract(row))
            b._execute(c, int(o.broker_order_id), qty or row["quantity"] - row["filled_quantity"],
                       Decimal(q["bid"]))
            b._match(c)

    def restart(self) -> None:
        self.h.restart()
        self.install()


def harness(tmp, **config) -> Harness:
    return Harness(tmp, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                          max_notional_usd=Decimal(1000)), **config)


def opened(h, idea="p1", qty=None) -> str:
    if qty is not None:
        h.coord.policy = h.coord.policy.model_copy(update={"quantity": qty})
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute(idea, open_action(entry="50.02", stop=STOP, target=TARGET))
    assert out.state == IntentState.FILLED
    return f"{idea}:open"


def cycle(h, seconds=5) -> list[int]:
    # One runtime cycle: the clock moves on, recover(), then the verification pass.
    h.clock.advance(seconds)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    with contextlib.suppress(BrokerUnreadable):
        h.coord.recover()
    return S.lift_verified_blocks(h.coord)


def held_back(h, w, *, placed=False, kind=Action.CLOSE, fraction=None) -> None:
    # The publisher's exit of p1 loses its acknowledgement (never reached the broker, or placed
    # and hidden); every cancel fails, so it is held back for good.
    if placed:
        w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING" if placed else "LOST_ACK_NOT_PLACED")
    kw = {} if fraction is None else {"fraction": fraction}
    h.execute("c1", action("close1", kind, idea="p1:open", **kw))
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    w.cancel_mode = None
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    assert C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)


def settle(h, rid="s1", ref=REF):
    return S.settle_intent(h.coord, request_id=rid, order_ref=ref, outcome="NOT_AT_BROKER",
                           confirmation=cat.settle_phrase(ref, "NOT_AT_BROKER"), note=NOTE,
                           operator=OP)


def release(h, rid="r1", ref=REF, *, confirm=None, note=NOTE):
    return S.release_exit_absent(
        h.coord, request_id=rid, order_ref=ref, note=note, operator=OP,
        confirmation=cat.release_phrase(ref) if confirm is None else confirm)


def attribute(h, execs, idea="p1:open", rid="a1", *, confirm=None, note=NOTE):
    return S.attribute_executions(
        h.coord, request_id=rid, idea_id=idea, executions=execs, note=note, operator=OP,
        confirmation=cat.attribute_phrase(idea, execs) if confirm is None else confirm)


def hand_sale(h, qty, ref="MANUAL-inv-1", *, parts=None, side=OrderSide.SELL,
              symbol=SYMBOL) -> list[str]:
    # The operator's own order at the broker (not under the bot's prefix), filled in ``parts``.
    contract = h.broker.resolve(INSTRUMENT) if symbol == SYMBOL else h.broker.resolve(
        INSTRUMENT.model_copy(update={"symbol": symbol}))
    h.broker.script_next_submit("REST")
    h.broker.submit(OrderIntent(order_ref=ref, contract=contract, side=side, quantity=qty,
                                order_type=OrderType.LMT,
                                limit_price=Decimal("49.98" if side == OrderSide.SELL
                                                    else "50.02")))
    for q in parts or [qty]:
        h.broker.fill(ref, q)
    return [f.exec_id for f in h.broker.executions() if f.order_ref == ref]


def kinds(h) -> list[str]:
    return sorted(e.kind for e in h.coord.store.exceptions(open_only=True))


def record(h, kind):
    return next(e for e in h.coord.store.exceptions(open_only=True) if e.kind == kind)


def events(h, event) -> list:
    return [e for e in h.coord.store.journal() if e.event == event]


def held(h) -> int:
    from tradingbot.execution.sim_broker import SimBroker
    return sum(p.quantity for p in SimBroker.positions(h.broker) if p.contract.symbol == SYMBOL)


def ledger(h, idea="p1:open") -> int:
    return h.coord.store.position(idea).quantity


def bot_stops(h) -> dict[str, int]:
    out: dict[str, int] = {}
    rows = {r.order_ref: r.idea_id for r in h.coord.store.orders()}
    for o in h.broker.all_orders():
        if o.status.value in WORKING and o.order_type.value == "STP" and o.order_ref in rows:
            out[rows[o.order_ref]] = out.get(rows[o.order_ref], 0) + o.remaining
    return out


def counting(h) -> list[str]:
    # Every order-path call the broker receives from here on (submit, modify, cancel).
    calls: list[str] = []
    for name in ("submit", "modify", "cancel"):
        real = getattr(h.broker, name)

        def wrapped(*a, _real=real, _name=name, **k):
            calls.append(_name)
            return _real(*a, **k)

        setattr(h.broker, name, wrapped)
    return calls


@pytest.fixture
def hw(tmp_path):
    h = harness(tmp_path)
    w = World(h)
    yield h, w
    h.coord.close()


# =================================================================================== B1: release


@pytest.mark.parametrize("settled_first", [False, True])
def test_b1_release_restores_only_the_bots_own_stop_and_sends_nothing_else(hw, settled_first):
    # Position intact: held 2, the CLOSE never reached the broker and is held back (or settled).
    h, w = hw
    opened(h)
    held_back(h, w)
    if settled_first:
        assert settle(h).status == "APPLIED"
        cycle(h)
        assert C.STOP_WITHHELD_AFTER_SETTLEMENT in kinds(h)
    calls = counting(h)
    before = len(w.sent)
    out = release(h)
    assert out.status == "APPLIED" and calls == []  # the call itself sends nothing
    intent = h.coord.intent(REF)
    # One state afterwards: the release settled an unsettled exit NOT_AT_BROKER in the same act.
    assert intent.state == IntentState.CANCELLED
    assert intent.reasons == ["OPERATOR_SETTLED_NOT_AT_BROKER"]
    [att] = events(h, C.OPERATOR_RELEASE_ATTESTED)
    assert att.order_ref == REF and att.detail["status"] == "APPLIED"
    assert att.detail["settled_now"] is (not settled_first)
    assert C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    assert bot_stops(h) == {"p1:open": 2}
    for _ in range(6):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1  # once
    # Every submission the broker received since the attestation: the bot's own stop, once.
    new = w.sent[before:]
    assert [(t, s, q) for _, t, s, q in new] == [("STP", "SELL", 2)]
    assert new[0][0].startswith(order_ref_for("p1", 1, "open") + ".STP")
    assert not [r for r, *_ in new if r == REF or "close" in r]
    assert C.STOP_WITHHELD_AFTER_SETTLEMENT not in kinds(h)
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED not in kinds(h)  # verified and lifted
    assert held(h) == 2 and ledger(h) == 2


def test_b1_release_never_takes_effect_while_the_position_differs_or_a_foreign_order_works(hw):
    h, w = hw
    opened(h)
    held_back(h, w)
    assert release(h).status == "APPLIED"
    # A foreign order works on the exit side of the contract: protection stays with the operator.
    h.broker.script_next_submit("REST")
    h.broker.submit(OrderIntent(order_ref="MANUAL-inv-stop", contract=h.broker.resolve(INSTRUMENT),
                                side=OrderSide.SELL, quantity=1, order_type=OrderType.STP,
                                stop_price=Decimal("40.11")))
    for _ in range(6):
        cycle(h)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == []
    rec = record(h, C.STOP_WITHHELD_AFTER_SETTLEMENT)
    assert "not the bot's" in rec.detail and "You attested" in rec.detail
    assert bot_stops(h) == {}
    h.broker.cancel("MANUAL-inv-stop")
    # The broker holds less than the ledger (a hand sale not attributed): still no release.
    hand_sale(h, 1)
    for _ in range(6):
        cycle(h)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == []
    assert "differs from the ledger" in record(h, C.STOP_WITHHELD_AFTER_SETTLEMENT).detail


def test_b1_the_window_starts_at_the_attestation_and_restarts_quietly_after_a_restart(hw):
    h, w = hw
    opened(h)
    held_back(h, w)
    for _ in range(4):
        cycle(h)  # the position has agreed for a long time already
    assert release(h).status == "APPLIED"
    cycle(h)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == []  # the window counts from the attestation
    rows = len(h.coord.store.journal())
    w.restart()
    cycle(h)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == []  # the window restarted (in memory)
    new = [e.event for e in h.coord.store.journal()[rows:]]
    assert C.OPERATOR_RELEASE_ATTESTED not in new and C.STOP_WITHHELD_AFTER_SETTLEMENT not in new
    assert h.coord.release_attestation(REF) is not None  # durable
    for _ in range(3):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1 and bot_stops(h) == {"p1:open": 2}


def test_b1_a_later_publisher_exit_is_processed_normally_once_the_release_took_effect(hw):
    h, w = hw
    opened(h)
    held_back(h, w)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    refused = h.execute("c2", action("close2", Action.CLOSE, idea="p1:open"))
    assert refused.state == IntentState.REFUSED  # beside the unresolved exit
    assert release(h).status == "APPLIED"
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    out = h.execute("c3", action("close3", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.FILLED and ledger(h) == 0 and held(h) == 0
    cycle(h)
    assert bot_stops(h) == {} and held(h) == 0


def test_b1_an_order_shown_after_the_attestation_voids_it_and_counts_again(hw):
    # The owner was wrong: the original is live, only hidden. The attestation is applied (nothing
    # shows), then the broker lists the order: the contradiction machinery tells the operator,
    # the attestation is void for good and no stop is placed beside the working exit.
    h, w = hw
    opened(h)
    held_back(h, w, placed=True)
    assert release(h).status == "APPLIED"
    w.hidden.clear()
    for _ in range(6):
        cycle(h)
    assert len(events(h, C.ATTESTATION_VOID)) == 1 and h.coord.release_void(REF)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == []
    assert C.SETTLED_INTENT_CONTRADICTED in kinds(h)
    assert "void" in record(h, C.SETTLED_INTENT_CONTRADICTED).detail
    assert h.coord.intent(REF).state == IntentState.WORKING  # it counts again
    assert bot_stops(h) == {}
    w.hidden.add(REF)  # hidden again: the attestation never comes back
    for _ in range(6):
        cycle(h)
    assert events(h, C.ATTESTED_EXIT_RELEASED) == [] and bot_stops(h) == {}
    again = release(h, rid="r2")
    assert again.status == "REFUSED" and again.reasons[0].startswith("ALREADY_RELEASED")


@pytest.mark.parametrize("falls_first", [False, True])
def test_b1_the_attested_order_fills_after_the_stop_is_back(hw, falls_first):
    # The release's stated risk: the owner attested an order absent that was live and hidden.
    # After the stop is back the hidden order fills (2 sold), unreported at first.
    h, w = hw
    opened(h)
    held_back(h, w, placed=True)
    assert release(h).status == "APPLIED"
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1 and bot_stops(h) == {"p1:open": 2}
    w.fill_original()
    assert held(h) == 0 and ledger(h) == 2  # the bot cannot see it yet; its stop sells 2 more
    if falls_first:
        h.broker.set_quote(SYMBOL, *FALLEN)  # the price falls through the bot's stop
        h.clock.advance(1)
        h.broker.positions()
        assert held(h) == -2  # short 2: the bot's own stop sold beside the hidden fill
    w.hidden.clear()  # the broker reports everything
    for _ in range(3):
        cycle(h)
    assert C.SETTLED_INTENT_CONTRADICTED in kinds(h) and h.coord.release_void(REF)
    if falls_first:
        # The account went through flat: short 2, the ledger REVERSED, LEDGER_REVERSAL open.
        assert held(h) == -2 and C.LEDGER_REVERSAL in kinds(h)
        assert h.coord.store.position("p1:open").status == "REVERSED"
    else:
        # The fill is applied, the idea is flat and the stop is cancelled before it fires.
        assert held(h) == 0 and ledger(h) == 0 and bot_stops(h) == {}
    assert h.execute("p9", open_action(entry="50.02", stop=STOP)).state == IntentState.REFUSED


def test_b1_every_refusal_code_and_a_refusal_attests_nothing(tmp_path):
    h = harness(tmp_path / "a")
    w = World(h)
    entry_ref = order_ref_for("p1", 1, "open")
    opened(h)
    r = release(h, rid="x0", ref="TB-nothing")
    assert r.status == "REFUSED" and r.reasons == ["RELEASE_NOT_APPLICABLE:INTENT_UNKNOWN"]
    r = release(h, rid="x1", ref=entry_ref)
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:NOT_AN_EXIT"]
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    r = release(h, rid="x2")
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:NOT_HELD_BACK"]  # not held back yet
    w.cancel_mode = "fail"
    for _ in range(14):
        cycle(h)
    w.cancel_mode = None
    r = release(h, rid="x3", confirm="RELEASE it")
    assert r.reasons == ["CONFIRMATION_MISMATCH"]
    r = release(h, rid="x4", note="ok")
    assert r.reasons == ["OPERATOR_NOTE_REQUIRED"]
    h.broker.lookup_failures = 1
    r = release(h, rid="x5")
    assert r.reasons == ["BROKER_UNREADABLE"]
    attested = [e for e in events(h, C.OPERATOR_RELEASE_ATTESTED)]
    assert attested and all(e.detail["status"] == "REFUSED" and e.order_ref for e in attested)
    assert h.coord.release_attestation(REF) is None  # a refusal attests nothing
    assert release(h, rid="ok1").status == "APPLIED"
    again = release(h, rid="ok1")  # the same request replayed: its recorded result
    assert again.status == "APPLIED" and len([e for e in events(h, C.OPERATOR_RELEASE_ATTESTED)
                                              if e.detail["status"] == "APPLIED"]) == 1
    r = release(h, rid="ok2")
    assert r.reasons == ["ALREADY_RELEASED"]
    r = S.settle_intent(h.coord, request_id="ok1", order_ref=REF, outcome="CANCELLED",
                        confirmation=cat.settle_phrase(REF, "CANCELLED"), note=NOTE, operator=OP)
    assert r.reasons == ["REQUEST_ID_CONFLICT"]
    h.coord.close()

    # The broker shows the order: adopted from broker evidence, nothing to attest.
    h = harness(tmp_path / "b")
    w = World(h)
    opened(h)
    held_back(h, w, placed=True)
    w.hidden.clear()
    r = release(h, rid="y1")
    assert r.status == "REFUSED" and r.reasons[0].startswith("BROKER_SHOWS_ORDER:")
    h.coord.close()

    # The bounded mode (the paper experiments): refused, nothing changes.
    h = harness(tmp_path / "c", **BOUNDED)
    World(h)
    opened(h)
    r = release(h, rid="z1", ref=entry_ref)
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:BOUNDED_MODE"]
    h.coord.close()


def test_b1_release_across_a_restart_at_every_point(tmp_path, monkeypatch):
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w)

    # (1) A crash inside the release's transaction: nothing of it is recorded; the same request
    # then applies once.
    real = S._state_c

    def crash(*a, **k):
        raise SimulatedCrash("invented: died inside the release")

    monkeypatch.setattr(S, "_state_c", crash)
    with pytest.raises(SimulatedCrash):
        release(h, rid="R1")
    monkeypatch.setattr(S, "_state_c", real)
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED
    assert events(h, C.OPERATOR_RELEASE_ATTESTED) == [] and events(h, "OPERATOR_SETTLEMENT") == []
    w.restart()
    assert release(h, rid="R1").status == "APPLIED"
    # (2) Applied, then a restart before the result reached the queue: the same request answers
    # with the recorded result and applies nothing again.
    w.restart()
    assert release(h, rid="R1").status == "APPLIED"
    assert len(events(h, C.OPERATOR_RELEASE_ATTESTED)) == 1
    assert len(events(h, "OPERATOR_SETTLEMENT")) == 1
    # (3) A restart inside the window: quiet; the release then takes effect once.
    cycle(h)
    w.restart()
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    # (4) A restart after the release took effect: the stop is not placed twice, the exit does
    # not count again.
    w.restart()
    for _ in range(3):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    assert len(events(h, "PROTECTIVE_STOP_REPLACE_SUBMIT")) == 1 and bot_stops(h) == {"p1:open": 2}
    assert REF not in h.coord._settled_open
    assert h.coord._maybe_live_exits(idea_id="p1:open") == {}
    h.coord.close()


def test_b1_a_restart_between_the_released_row_and_the_stop_places_it_once(tmp_path, monkeypatch):
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w)
    assert release(h).status == "APPLIED"
    real = C.ExecutionCoordinator._restore_stop
    calls = []

    def die(self, intent):
        calls.append(intent.order_ref)
        raise SimulatedCrash("invented: died after the released row")

    monkeypatch.setattr(C.ExecutionCoordinator, "_restore_stop", die)
    with contextlib.suppress(SimulatedCrash):
        for _ in range(4):
            cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1 and calls
    monkeypatch.setattr(C.ExecutionCoordinator, "_restore_stop", real)
    w.restart()
    for _ in range(3):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    assert len(events(h, "PROTECTIVE_STOP_REPLACE_SUBMIT")) == 1 and bot_stops(h) == {"p1:open": 2}
    h.coord.close()


def test_b1_the_withheld_record_names_three_quantities_and_the_release(hw):
    h, w = hw
    opened(h)
    held_back(h, w, kind=Action.REDUCE, fraction="0.5")
    assert settle(h).status == "APPLIED"
    cycle(h)
    text = record(h, C.STOP_WITHHELD_AFTER_SETTLEMENT).detail
    # The settled order's own record: what it may still sell, of what is held. The count of
    # shares WITHOUT a working stop is the idea's one alert's (one live number, never two).
    assert text.startswith(f"{REF}, settled by you NOT_AT_BROKER, may still sell 1 of the 2 ZZQ "
                           "held by p1:open")
    assert "without a working stop:" not in text
    alert = record(h, C.HELD_WITHOUT_WORKING_STOP).detail
    assert alert.startswith("1 of 2 ZZQ held by p1:open WITHOUT a working stop")
    assert f"1 may still be sold by: {REF}" in alert
    for needle in ("Held: 2;", C.HELD_WITHOUT_WORKING_STOP,
                   (f"may still be sold by the unresolved order {REF}: 1"),
                   "NOT safe to sell by hand", "short by up to 1",
                   cat.release_phrase(REF), "ATTRIBUTE p1:open"):
        assert needle in text, needle
    assert "safe to sell" not in text.replace("NOT safe to sell", "")
    assert cat.release_phrase(REF) in record(h, C.OPERATOR_SETTLEMENT_UNVERIFIED).detail
    for kind in ("STOP_WITHHELD_AFTER_SETTLEMENT", "UNKNOWN_OUTCOME_EXIT_NOT_RESENT",
                 "EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT", "OPERATOR_SETTLEMENT_UNVERIFIED"):
        assert "ABSENT_AT_BROKER_ALL_CLIENTS" in cat.action_for(kind)[1], kind
    assert cat.release_phrase("TB-x") == "RELEASE TB-x ABSENT_AT_BROKER_ALL_CLIENTS"


# =============================================================================== B2: attribution


@pytest.mark.parametrize("settled_first", [True, False])
def test_b2_run6_broker_flat_ledger_two_then_the_release_until_nothing_is_open(hw, settled_first):
    # Run 6's freeze: the close never reached the broker, is held back (and settled); the
    # operator sells 2 by hand; the broker is flat and the ledger still shows 2.
    h, w = hw
    opened(h)
    held_back(h, w)
    if settled_first:
        assert settle(h).status == "APPLIED"
    for _ in range(3):
        cycle(h)
    [ex] = hand_sale(h, 2)
    for _ in range(3):
        cycle(h)
    assert held(h) == 0 and ledger(h) == 2
    out = attribute(h, {ex: 2})
    assert out.status == "APPLIED" and ledger(h) == 0
    [fill] = [f for f in h.coord.store.fills() if f["exec_id"].startswith("ATTRIBUTED:")]
    broker_fill = next(f for f in h.broker.executions() if f.exec_id == ex)
    assert Decimal(fill["price"]) == broker_fill.price  # the broker's own price and time
    assert fill["executed_at"] == broker_fill.executed_at.isoformat()
    [row] = events(h, C.OPERATOR_EXECUTION_ATTRIBUTED)
    assert row.idea_id == "p1:open" and row.detail["status"] == "APPLIED"
    assert row.detail["exec_id"] == ex and row.detail["quantity"] == 2
    cycle(h)
    rep = h.coord.reconcile()
    key = h.broker.resolve(INSTRUMENT).contract_key
    left = [(d.kind.value, d.order_ref) for d in rep.blocking
            if d.contract_key == key or d.idea_id == "p1:open"]
    # What was blocked only by the ledger's disagreement is gone; an exit still of unknown
    # outcome stays a (stuck) discrepancy until the release or the broker resolves it.
    assert left == ([] if settled_first else [("INTENT_STUCK_UNRESOLVED", REF)])
    # Flat, but the exit may still execute: its own record stays open, blocking, and says so.
    kind = C.OPERATOR_SETTLEMENT_UNVERIFIED if settled_first else C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT
    assert kind in kinds(h) and record(h, kind).order_ref == REF
    if settled_first:
        text = record(h, kind).detail
        assert text.startswith(f"The idea p1:open is flat; the order {REF} for 2 may still "
                               "execute; if it does the account is short by up to 2")
        assert cat.release_phrase(REF) in text
    assert C.STOP_WITHHELD_AFTER_SETTLEMENT not in kinds(h)
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    assert h.execute("p3", open_action(entry="50.02", stop=STOP)).state == IntentState.REFUSED
    for _ in range(5):
        cycle(h)
    assert kind in kinds(h)  # never lifted while the exit may still execute
    assert release(h).status == "APPLIED"
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    for e in h.coord.store.exceptions(open_only=True):  # the refused close's record
        if cat.action_for(e.kind)[0] == cat.ACKNOWLEDGE:
            assert S.acknowledge_exception(h.coord, request_id=f"k{e.id}", exc_id=e.id,
                                           kind=e.kind, note=NOTE, operator=OP,
                                           confirmation=cat.acknowledge_phrase(e.id, e.kind)
                                           ).status == "APPLIED"
    assert kinds(h) == []
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    assert h.execute("p4", open_action(entry="50.02", stop=STOP)).state == IntentState.FILLED


def test_b2_a_partial_manual_exit_shows_what_is_held_and_resizes_the_stop(hw):
    h, _w = hw
    opened(h)
    assert bot_stops(h) == {"p1:open": 2}
    [ex] = hand_sale(h, 1)
    out = attribute(h, {ex: 1})
    assert out.status == "APPLIED" and ledger(h) == 1
    cycle(h)
    assert bot_stops(h) == {"p1:open": 1}  # sized to what is held
    assert h.coord.reconcile().clean
    h.broker.set_quote(SYMBOL, "49.98", "50.02")
    assert h.execute("p5", open_action(entry="50.02", stop=STOP)).state == IntentState.FILLED


def test_b2_a_partial_manual_exit_beside_a_settled_reduce(hw):
    # Held 2; a REDUCE of 1 never reached the broker, settled; the operator sells 1 by hand.
    h, w = hw
    opened(h)
    held_back(h, w, kind=Action.REDUCE, fraction="0.5")
    assert settle(h).status == "APPLIED"
    for _ in range(2):
        cycle(h)
    assert bot_stops(h) == {"p1:open": 1}
    [ex] = hand_sale(h, 1)
    assert attribute(h, {ex: 1}).status == "APPLIED"
    cycle(h)
    # Held 1; the settled REDUCE may still sell 1: the bot's stop covers nothing beside it.
    text = record(h, C.STOP_WITHHELD_AFTER_SETTLEMENT).detail
    assert text.startswith(f"{REF}, settled by you NOT_AT_BROKER, may still sell 1 of the 1 ZZQ "
                           "held by p1:open")
    assert "Held: 1;" in text
    assert record(h, C.HELD_WITHOUT_WORKING_STOP).detail.startswith(
        "1 of 1 ZZQ held by p1:open WITHOUT a working stop")
    assert bot_stops(h) == {}


def test_b2_every_exactly_once_case(tmp_path, monkeypatch):
    h = harness(tmp_path)
    w = World(h)
    opened(h, qty=4)
    exs = hand_sale(h, 3, parts=[1, 2])  # one hand order filled in two executions
    e1, e2 = exs
    # The same id twice in one request cannot be typed (the phrase and the queue refuse it).
    with pytest.raises(ValueError, match="named twice"):
        cat.parse_executions(f"{e1}=1,{e1}=1")
    # A crash between the journal row and the ledger: one transaction, nothing applied.
    real = h.coord.store.record_attribution

    def crash(*a, **k):
        raise SimulatedCrash("invented: died between the fill and its rows")

    monkeypatch.setattr(h.coord.store, "record_attribution", crash)
    with pytest.raises(SimulatedCrash):
        attribute(h, {e1: 1, e2: 2}, rid="q1")
    monkeypatch.setattr(h.coord.store, "record_attribution", real)
    assert ledger(h) == 4 and events(h, C.OPERATOR_EXECUTION_ATTRIBUTED) == []
    assert not [f for f in h.coord.store.fills() if f["exec_id"].startswith("ATTRIBUTED:")]
    w.restart()
    assert attribute(h, {e1: 1, e2: 2}, rid="q1").status == "APPLIED"
    assert ledger(h) == 1
    # The same request replayed (and after a restart): its recorded result, nothing again.
    assert attribute(h, {e1: 1, e2: 2}, rid="q1").status == "APPLIED"
    w.restart()
    assert attribute(h, {e1: 1, e2: 2}, rid="q1").status == "APPLIED"
    assert ledger(h) == 1 and len(events(h, C.OPERATOR_EXECUTION_ATTRIBUTED)) == 2
    # A second request naming a pair again, any quantity: refused, nothing changes.
    for rid, execs in (("q2", {e1: 1}), ("q3", {e2: 1})):
        r = attribute(h, execs, rid=rid)
        assert r.status == "REFUSED" and r.reasons[0].startswith("EXECUTION_ALREADY_APPLIED:")
    # A request for another idea naming a fully allocated execution: refused.
    opened(h, idea="p2", qty=2)
    r = attribute(h, {e2: 1}, idea="p2:open", rid="q4")
    assert r.status == "REFUSED" and r.reasons[0].startswith("EXECUTION_ALREADY_APPLIED:")
    assert ledger(h) == 1 and ledger(h, "p2:open") == 2
    refused = [e for e in events(h, C.OPERATOR_EXECUTION_ATTRIBUTED)
               if e.detail["status"] == "REFUSED"]
    assert len(refused) == 3 and all(e.idea_id for e in refused)
    assert h.coord.store.attributed_quantity(e1) == 1 and h.coord.store.attributed_quantity(e2) == 2
    h.coord.close()


@pytest.mark.parametrize("a_holds", [2, 4])
def test_b2_the_owners_allocation_test(tmp_path, a_holds):
    # A manual fill of 5. Allocate 2 to idea A. Repeat that allocation under a fresh request id
    # while 3 are still available. Restart. Allocate 3 to idea B. Final: A 2 and B 3.
    h = harness(tmp_path)
    w = World(h)
    opened(h, idea="pa", qty=a_holds)
    opened(h, idea="pb", qty=3)
    [ex] = hand_sale(h, 5)
    assert attribute(h, {ex: 2}, idea="pa:open", rid="o1").status == "APPLIED"
    again = attribute(h, {ex: 2}, idea="pa:open", rid="o2")
    assert again.status == "REFUSED" and again.reasons[0].startswith("EXECUTION_ALREADY_APPLIED:")
    w.restart()
    assert attribute(h, {ex: 3}, idea="pb:open", rid="o3").status == "APPLIED"
    alloc = {(a["broker_exec_id"], a["idea_id"]): a["quantity"]
             for a in h.coord.store.attributions()}
    assert alloc == {(ex, "pa:open"): 2, (ex, "pb:open"): 3}
    assert ledger(h, "pa:open") == a_holds - 2 and ledger(h, "pb:open") == 0
    assert held(h) == a_holds - 2
    h.coord.close()


def test_b2_two_concurrent_requests_for_the_last_three_one_applies(tmp_path):
    # Two connections on one store file race for the last 3 of a fill of 5 (each passed the
    # checks made before the transaction). BEGIN IMMEDIATE takes the store's write lock before
    # the caps are read, so the second waits for the first to commit and then reads its rows.
    h = harness(tmp_path)
    World(h)
    opened(h, idea="pa", qty=2)
    opened(h, idea="pb", qty=3)
    opened(h, idea="pc", qty=3)
    [ex] = hand_sale(h, 5)
    assert attribute(h, {ex: 2}, idea="pa:open", rid="c0").status == "APPLIED"
    fill = next(f for f in h.broker.executions() if f.exec_id == ex)
    pos_b = h.coord.store.position("pb:open")
    pos_c = h.coord.store.position("pc:open")
    gate = threading.Barrier(2)
    results: dict[str, str] = {}
    slow = ExecutionStore.attributed_quantity

    def slowed(self, exec_id, c=None):
        out = slow(self, exec_id, c)
        if c is not None:
            threading.Event().wait(0.2)  # widen the window while holding the write lock
        return out

    def run(name, idea, pos):
        coord = h.coord
        try:
            gate.wait()
            S._apply_attribution(coord, f"t-{name}", idea, {ex: 3}, {ex: fill}, pos,
                                 pos.contract_key, OrderSide.SELL, f"{ex}=3", 3, 0, 0, 0, {},
                                 OP, NOTE, h.clock.now())
            results[name] = "APPLIED"
        except S._AttributionConflict as exc:
            results[name] = str(exc)

    ExecutionStore.attributed_quantity = slowed
    try:
        threads = [threading.Thread(target=run, args=("b", "pb:open", pos_b)),
                   threading.Thread(target=run, args=("c", "pc:open", pos_c))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        ExecutionStore.attributed_quantity = slow
    outcomes = sorted(results.values())
    assert outcomes[0] == "APPLIED" and outcomes[1].startswith("EXECUTION_ALREADY_APPLIED:")
    assert h.coord.store.attributed_quantity(ex) == 5
    assert ledger(h, "pb:open") + ledger(h, "pc:open") == 3  # the ledger moved once
    h.coord.close()


def test_b2_two_queued_requests_for_the_last_three_one_applies(tmp_path):
    from tradingbot.runtime import operator_actions as Q
    from tradingbot.runtime.operator_apply import apply_pending
    from tradingbot.runtime.store import RuntimeStore

    h = harness(tmp_path)
    World(h)
    opened(h, idea="pa", qty=2)
    opened(h, idea="pb", qty=3)
    opened(h, idea="pc", qty=3)
    [ex] = hand_sale(h, 5)
    queue = Q.OperatorQueue.initialise(tmp_path / "operator.sqlite3")
    for idea, n in (("pa:open", 2), ("pb:open", 3), ("pc:open", 3)):
        text = f"{ex}={n}"
        queue.enqueue(at=h.clock.now(), operator=OP, origin="test", action=Q.ATTRIBUTE,
                      target=idea, outcome=text, note=NOTE,
                      confirmation=cat.attribute_phrase(idea, {ex: n}))
    out = apply_pending(coordinator=h.coord, runtime_store=RuntimeStore(tmp_path / "rt.sqlite3"),
                        queue=queue, expected_account=h.broker.account_id(), clock=h.clock.now)
    assert [r["status"] for r in out] == ["APPLIED", "APPLIED", "REFUSED"]
    assert out[2]["reasons"][0].startswith("EXECUTION_ALREADY_APPLIED:")
    assert h.coord.store.attributed_quantity(ex) == 5
    assert (ledger(h, "pa:open"), ledger(h, "pb:open"), ledger(h, "pc:open")) == (0, 0, 3)
    h.coord.close()


def test_b2_one_execution_split_between_two_ideas_sharing_a_contract(hw):
    # Two ideas in ZZQ, 2 each. The operator sells 3 by hand in one execution: 2 for p1, 1 for p2.
    h, _w = hw
    opened(h)
    opened(h, idea="p2")
    stops_before = bot_stops(h)
    assert stops_before == {"p1:open": 2, "p2:open": 2}
    [ex] = hand_sale(h, 3)
    assert attribute(h, {ex: 2}, rid="s1").status == "APPLIED"
    assert ledger(h) == 0 and ledger(h, "p2:open") == 2  # the other idea never moves
    assert attribute(h, {ex: 1}, idea="p2:open", rid="s2").status == "APPLIED"
    r = attribute(h, {ex: 1}, idea="p2:open", rid="s3")
    assert r.status == "REFUSED"  # the pair exists (and the fill of 3 is fully allocated)
    cycle(h)
    assert ledger(h, "p2:open") == 1 and held(h) == 1
    assert bot_stops(h) == {"p2:open": 1}
    assert h.coord.reconcile().clean


def test_b2_attribution_to_one_idea_never_moves_the_other_and_its_stop(hw):
    h, _w = hw
    opened(h)
    opened(h, idea="p2")
    [ex] = hand_sale(h, 2)
    stops_before = bot_stops(h)
    p2_before = h.coord.store.position("p2:open")
    assert attribute(h, {ex: 2}).status == "APPLIED"
    assert h.coord.store.position("p2:open").quantity == p2_before.quantity == 2
    assert bot_stops(h) == stops_before  # the call itself changes no order
    cycle(h)
    assert bot_stops(h) == {"p2:open": 2} and ledger(h) == 0 and held(h) == 2
    assert h.coord.reconcile().clean


def test_b2_the_bots_own_reduction_explanation_and_the_operator_agree(hw):
    # _broker_cover first uses the hand execution to explain the lower position (it resizes the
    # stop, moves no ledger: EXECUTION_ATTRIBUTED); the operator then attributes the same id.
    h, _w = hw
    opened(h)
    h.clock.advance(1)  # the hand sale comes after the idea's last fill
    [ex] = hand_sale(h, 1)
    cycle(h)
    [auto] = events(h, "EXECUTION_ATTRIBUTED")
    assert auto.detail["exec_ids"] == [ex] and bot_stops(h) == {"p1:open": 1}
    assert ledger(h) == 2
    assert attribute(h, {ex: 1}).status == "APPLIED"
    cycle(h)
    assert ledger(h) == 1 and held(h) == 1 and bot_stops(h) == {"p1:open": 1}
    assert h.coord.reconcile().clean
    # And the other way round: an execution the operator attributed explains nothing again.
    assert ex in h.coord._attributed_executions()


@pytest.mark.parametrize("case", [
    "not_at_broker", "bots_own", "wrong_contract", "wrong_side", "exceeds_idea",
    "not_supported", "idea_unknown", "confirmation", "note", "unreadable", "conflict"])
def test_b2_every_refusal_code(hw, case):
    h, _w = hw
    opened(h)
    [ex] = hand_sale(h, 1)
    execs, idea, kw = {ex: 1}, "p1:open", {}
    expect = None
    if case == "not_at_broker":
        execs, expect = {"SIM-99999-01": 1}, "EXECUTION_NOT_AT_BROKER:"
    elif case == "bots_own":
        own = next(f for f in h.broker.executions() if f.order_ref.startswith("TB-"))
        execs, expect = {own.exec_id: 1}, "EXECUTION_IS_THE_BOTS_OWN:"
    elif case == "wrong_contract":
        h.broker.set_quote("ZZR", "19.98", "20.02")
        [other] = hand_sale(h, 1, ref="MANUAL-inv-zzr", symbol="ZZR")  # a sell, the exit side
        execs, expect = {other: 1}, "EXECUTION_WRONG_CONTRACT_OR_SIDE:"
    elif case == "wrong_side":
        [buy] = hand_sale(h, 1, ref="MANUAL-inv-buy", side=OrderSide.BUY)
        execs, expect = {buy: 1}, "EXECUTION_WRONG_CONTRACT_OR_SIDE:"
    elif case == "exceeds_idea":
        [big] = hand_sale(h, 2, ref="MANUAL-inv-2")  # 3 sold by hand in all: the broker -1
        execs, expect = {big: 2, ex: 1}, "ATTRIBUTION_EXCEEDS_IDEA_POSITION:3>2"
    elif case == "not_supported":
        [buy] = hand_sale(h, 1, ref="MANUAL-inv-buy", side=OrderSide.BUY)  # broker back to 2
        expect = "ATTRIBUTION_NOT_SUPPORTED_BY_POSITION:"
    elif case == "idea_unknown":
        idea, expect = "nobody:open", "IDEA_UNKNOWN"
    elif case == "confirmation":
        kw, expect = {"confirm": "ATTRIBUTE yes"}, "CONFIRMATION_MISMATCH"
    elif case == "note":
        kw, expect = {"note": "ok"}, "OPERATOR_NOTE_REQUIRED"
    elif case == "unreadable":
        h.broker.lookup_failures = 1
        expect = "BROKER_UNREADABLE"
    elif case == "conflict":
        assert attribute(h, execs, rid="same").status == "APPLIED"
        execs, expect = {ex: 1, "SIM-99999-03": 1}, "REQUEST_ID_CONFLICT"
        kw = {"rid": "same"}
    before = ledger(h)
    r = attribute(h, execs, idea=idea, **{"rid": f"x-{case}", **kw})
    assert r.status == "REFUSED" and any(x.startswith(expect) for x in r.reasons), r.reasons
    assert ledger(h) == before
    if case not in ("conflict",):
        row = [e for e in events(h, C.OPERATOR_EXECUTION_ATTRIBUTED)
               if e.detail.get("request_id") == f"x-{case}"]
        assert row and row[-1].detail["status"] == "REFUSED"


def test_b2_bounded_mode_refuses_the_attribution(tmp_path):
    h = harness(tmp_path, **BOUNDED)
    World(h)
    opened(h)
    [ex] = hand_sale(h, 1)
    r = attribute(h, {ex: 1})
    assert r.status == "REFUSED" and r.reasons == ["RELEASE_NOT_APPLICABLE:BOUNDED_MODE"]
    assert ledger(h) == 2
    h.coord.close()


def test_b2_attribution_across_a_restart_before_the_next_cycle(tmp_path):
    # Applied, then a restart before any cycle: the next cycle still reconciles protection (the
    # flat idea's stop and target cancelled).
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    [ex] = hand_sale(h, 2)
    assert attribute(h, {ex: 2}).status == "APPLIED"
    assert bot_stops(h) == {"p1:open": 2}  # nothing sent, amended or cancelled by the call
    w.restart()
    cycle(h)
    assert bot_stops(h) == {} and ledger(h) == 0 and held(h) == 0
    assert not [o for o in h.broker.open_orders() if o.order_ref.startswith("TB-")]
    assert h.coord.reconcile().clean
    h.coord.close()


# ===================================================================== B3: the operator's path


def test_b3_the_queue_offers_both_actions_with_the_exact_words(tmp_path):
    from tradingbot.runtime import operator_actions as Q

    queue = Q.OperatorQueue.initialise(tmp_path / "operator.sqlite3")
    common = {"at": h_start(), "operator": OP, "origin": "test", "note": NOTE}
    with pytest.raises(Q.OperatorInputError, match="type exactly"):
        queue.enqueue(**common, action=Q.RELEASE, target="TB-x", outcome=cat.RELEASE_OUTCOME,
                      confirmation="RELEASE TB-x")
    assert queue.enqueue(**common, action=Q.RELEASE, target="TB-x", outcome=cat.RELEASE_OUTCOME,
                         confirmation=cat.release_phrase("TB-x")) == 1
    with pytest.raises(Q.OperatorInputError, match="named twice"):
        queue.enqueue(**common, action=Q.ATTRIBUTE, target="p1:open", outcome="E1=1,E1=1",
                      confirmation="ATTRIBUTE p1:open E1=1,E1=1")
    # The phrase sorts the ids; the request is stored in that canonical order.
    rid = queue.enqueue(**common, action=Q.ATTRIBUTE, target="p1:open", outcome="E2=1,E1=2",
                        confirmation="ATTRIBUTE p1:open E1=2,E2=1")
    assert [r["outcome"] for r in queue.requests() if r["id"] == rid] == ["E1=2,E2=1"]


def h_start():
    from execution_harness import START

    return START


def test_b3_the_register_names_the_release_on_the_exit_records(tmp_path):
    from types import SimpleNamespace

    from tradingbot.runtime.register import load_register

    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w)
    config = SimpleNamespace(
        execution_db=tmp_path / "exec.sqlite3", runtime_db=tmp_path / "absent-rt.sqlite3",
        operator_db=tmp_path / "absent-op.sqlite3", alerts_file=tmp_path / "alerts.jsonl",
        paths=SimpleNamespace(halt_file=tmp_path / "HALT"),
        execution=SimpleNamespace(expected_account="SIM"))
    reg = load_register(config, now=h.clock.now())
    [item] = [i for i in reg["open"] if i["kind"] == C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert item["release_confirmation"] == cat.release_phrase(REF)
    assert item["attribute_confirmation"].startswith("ATTRIBUTE p1:open ")
    [unresolved] = reg["unresolved_intents"]
    assert unresolved["release_confirmation"] == cat.release_phrase(REF)
    h.coord.close()


@pytest.mark.parametrize("which", ["release", "attribute"])
def test_b3_queued_requests_apply_once_across_a_crash_before_the_queue_result(tmp_path, which):
    # Applied in the execution journal, then the process dies before the queue records the
    # result: the next apply answers with the recorded result and applies nothing again.
    from tradingbot.runtime import operator_actions as Q
    from tradingbot.runtime.operator_apply import apply_pending
    from tradingbot.runtime.store import RuntimeStore

    h = harness(tmp_path)
    w = World(h)
    opened(h)
    queue = Q.OperatorQueue.initialise(tmp_path / "operator.sqlite3")
    if which == "release":
        held_back(h, w)
        queue.enqueue(at=h.clock.now(), operator=OP, origin="test", action=Q.RELEASE, target=REF,
                      outcome=cat.RELEASE_OUTCOME, note=NOTE,
                      confirmation=cat.release_phrase(REF))
    else:
        [ex] = hand_sale(h, 2)
        queue.enqueue(at=h.clock.now(), operator=OP, origin="test", action=Q.ATTRIBUTE,
                      target="p1:open", outcome=f"{ex}=2", note=NOTE,
                      confirmation=cat.attribute_phrase("p1:open", {ex: 2}))
    w.restart()  # queued, not applied yet: a restart loses nothing
    real = queue.record_result

    def die(*a, **k):
        raise SimulatedCrash("invented: died before the queue result")

    queue.record_result = die
    rt = RuntimeStore(tmp_path / "rt.sqlite3")
    kw = {"runtime_store": rt, "queue": queue, "expected_account": h.broker.account_id(),
          "clock": h.clock.now}
    with pytest.raises(SimulatedCrash):
        apply_pending(coordinator=h.coord, **kw)
    queue.record_result = real
    w.restart()
    [out] = apply_pending(coordinator=h.coord, **kw)
    assert out["status"] == "APPLIED"
    event = C.OPERATOR_RELEASE_ATTESTED if which == "release" else C.OPERATOR_EXECUTION_ATTRIBUTED
    assert len(events(h, event)) == 1
    assert queue.pending() == [] and [r["status"] for r in queue.requests()] == ["APPLIED"]
    if which == "attribute":
        assert ledger(h) == 0
    h.coord.close()


def test_b3_the_command_line_queues_both_actions(tmp_path):
    import json

    from test_operator_cli import run, unresolved

    rt, cfg, entry_ref = unresolved(tmp_path)
    rt.service.close()
    bad = run("scripts/tb_operator.py", "--config", str(cfg), "attribute", "p1:open",
              "E1=1,E1=1", "--note", NOTE, "--confirm", "ATTRIBUTE p1:open E1=1,E1=1")
    assert bad.returncode == 2 and "named twice" in bad.stderr
    out = run("scripts/tb_operator.py", "--config", str(cfg), "--operator", OP, "release",
              entry_ref, "--note", NOTE, "--confirm", cat.release_phrase(entry_ref))
    assert out.returncode == 3, out.stdout + out.stderr  # queued, applied, refused: an entry
    [result] = json.loads(out.stdout.split("\n", 1)[1])
    assert result["action"] == "RELEASE"
    assert result["reasons"] == ["RELEASE_NOT_APPLICABLE:NOT_AN_EXIT"]


def test_b2_a_shared_contract_after_the_window_the_other_ideas_cut_stop_returns(hw):
    # The gap this file once pinned (worker B's gap 14), closed by rule R's return of a cut stop:
    # a hand sale in a contract two ideas share; the window passes before the attribution; the
    # bot's cover rule has cut the later idea's stop (it shares the broker's position out in idea
    # order). Attributed to p1: p1 is flat and its stop cancelled; the broker and the ledger agree
    # again over the window, nothing unresolved may sell those shares, so p2's stop is placed
    # again for exactly the 2 it holds; only the note that its target, cut with it, is not
    # placed again stays open (to acknowledge; it blocks nothing).
    h, _w = hw
    opened(h)
    opened(h, idea="p2")
    h.clock.advance(1)
    [ex] = hand_sale(h, 2)
    for _ in range(5):
        cycle(h)
    assert bot_stops(h) == {"p1:open": 2}
    assert attribute(h, {ex: 2}).status == "APPLIED"
    for _ in range(3):
        cycle(h)
    assert bot_stops(h) == {"p2:open": 2} and ledger(h, "p2:open") == 2 and held(h) == 2
    assert ledger(h) == 0
    assert [(e.kind, e.idea_id) for e in h.coord.store.exceptions(open_only=True)] == [
        (C.PROTECTIVE_TARGET_NOT_REPLACED, "p2:open")]


# ============================================================ conditions the sequences above miss


def test_b1_refused_for_a_never_submitted_a_contradicted_and_a_proven_exit(tmp_path):
    # Never submitted (recorded, the process died before the request).
    h = harness(tmp_path / "a")
    World(h)
    opened(h)
    ref = h.record_never_sent("c1", action("close1", Action.CLOSE, idea="p1:open"))
    World(h)
    r = release(h, rid="n1", ref=ref)
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:NEVER_SUBMITTED"]
    h.coord.close()
    # Settled NOT_AT_BROKER, then the broker shows the order ended (a completed row): for a
    # NOT_AT_BROKER settlement any row contradicts it.
    h = harness(tmp_path / "b")
    w = World(h)
    opened(h)
    held_back(h, w, placed=True)
    assert settle(h).status == "APPLIED"
    w.cancel_mode = None
    h.broker.cancel(REF)
    w.hidden.clear()
    for _ in range(2):
        cycle(h)
    assert C.SETTLED_INTENT_CONTRADICTED in h.coord.intent(REF).reasons
    r = release(h, rid="n2")
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:CONTRADICTED_BY_THE_BROKER"]
    h.coord.close()


def test_b1_a_cancelled_row_after_the_attestation_voids_it_and_the_broker_proves_the_end(tmp_path):
    # Settled CANCELLED (a cancelled, unfilled row confirms such a settlement: no contradiction),
    # attested absent; then the order's cancelled row appears. The attestation is void (something
    # showed under the ref) and the broker's own proof ends the exit instead.
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w, placed=True)
    r = S.settle_intent(h.coord, request_id="sc", order_ref=REF, outcome="CANCELLED",
                        confirmation=cat.settle_phrase(REF, "CANCELLED"), note=NOTE, operator=OP)
    assert r.status == "APPLIED"
    assert release(h).status == "APPLIED"
    h.broker.cancel(REF)
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert h.coord.release_void(REF) and events(h, C.ATTESTED_EXIT_RELEASED) == []
    assert C.SETTLED_INTENT_CONTRADICTED not in kinds(h)
    assert len(events(h, "SETTLED_EXIT_END_PROVEN")) == 1 and bot_stops(h) == {"p1:open": 2}
    r = release(h, rid="r9")
    assert r.reasons == ["ALREADY_RELEASED:VOID"]
    h.coord.close()


def test_b1_refused_once_the_broker_proved_the_end(tmp_path):
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w, placed=True)
    assert S.settle_intent(h.coord, request_id="sc", order_ref=REF, outcome="CANCELLED",
                           confirmation=cat.settle_phrase(REF, "CANCELLED"), note=NOTE,
                           operator=OP).status == "APPLIED"
    h.broker.cancel(REF)
    w.hidden.clear()
    for _ in range(4):
        cycle(h)
    assert len(events(h, "SETTLED_EXIT_END_PROVEN")) == 1
    w.hidden.add(REF)  # whatever the broker shows now
    r = release(h, rid="p1")
    assert r.reasons == ["RELEASE_NOT_APPLICABLE:END_PROVEN_BY_THE_BROKER"]
    h.coord.close()


def test_b1_an_unsettled_release_is_refused_while_a_hand_sale_is_not_attributed(hw):
    h, _w = hw
    opened(h)
    held_back(h, _w)
    hand_sale(h, 2)
    r = release(h)
    assert r.status == "REFUSED"
    assert r.reasons == ["BROKER_POSITION_CONTRADICTS_NOT_AT_BROKER:follower_after=2,broker=0"]
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED


def test_b1_the_lock_reads_the_attestation_and_the_state_again(hw):
    # Two releases (or a release and a settlement) passing their checks before either commits:
    # the second is refused under the write lock.
    h, w = hw
    opened(h)
    held_back(h, w)
    stale = h.coord.intent(REF)
    assert release(h).status == "APPLIED"
    with pytest.raises(S._ReleaseConflict, match="ALREADY_RELEASED"):
        S._apply_release(h.coord, stale, True, "late", OP, NOTE, {}, 2, 0, h.clock.now())
    h2 = harness(h.config.halt_file.parent / "two")
    w2 = World(h2)
    opened(h2)
    held_back(h2, w2)
    stale = h2.coord.intent(REF)
    assert settle(h2).status == "APPLIED"
    with pytest.raises(S._ReleaseConflict, match="STATE_CANCELLED"):
        S._apply_release(h2.coord, stale, True, "late", OP, NOTE, {}, 2, 0, h2.clock.now())
    assert len(events(h2, "OPERATOR_SETTLEMENT")) == 1
    h2.coord.close()


def test_b1_a_released_exit_never_counts_after_a_restart_even_before_a_sync(hw):
    h, w = hw
    opened(h)
    held_back(h, w)
    assert release(h).status == "APPLIED"
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    w.restart()
    h.coord._refresh_exit_marks()  # the set is rebuilt from the journal: the ref is in it again
    assert REF in h.coord._settled_open
    assert h.coord._maybe_live_exits(idea_id="p1:open") == {}


def test_b2_an_unknown_ref_under_the_bots_prefix_is_never_attributed(hw):
    h, _w = hw
    opened(h)
    [ex] = hand_sale(h, 1, ref="TB-not-this-store")
    r = attribute(h, {ex: 1})
    assert r.reasons == [f"EXECUTION_IS_THE_BOTS_OWN:{ex}:TB-not-this-store"]


def test_b2_the_lock_reads_the_holding_again(hw):
    # An attribution whose checks passed before another reduced the idea: refused under the lock.
    h, _w = hw
    opened(h)
    a, b = hand_sale(h, 1, ref="MANUAL-inv-a")[0], hand_sale(h, 1, ref="MANUAL-inv-b")[0]
    pos = h.coord.store.position("p1:open")
    fills = {f.exec_id: f for f in h.broker.executions()}
    h.coord.store.ensure_attributions()
    assert attribute(h, {a: 1}, rid="first").status == "APPLIED"
    stale = pos.model_copy(update={"quantity": 2})
    with pytest.raises(S._AttributionConflict, match="ATTRIBUTION_EXCEEDS_IDEA_POSITION:2>1"):
        S._apply_attribution(h.coord, "second", "p1:open", {b: 1, "MANUAL-x": 1},
                             {b: fills[b], "MANUAL-x": fills[b]}, stale, stale.contract_key,
                             OrderSide.SELL, "x", 2, 2, 0, 0, {}, OP, NOTE, h.clock.now())
    assert ledger(h) == 1


def test_b3_the_queue_refuses_a_release_that_declares_anything_else(tmp_path):
    from tradingbot.runtime import operator_actions as Q

    queue = Q.OperatorQueue.initialise(tmp_path / "operator.sqlite3")
    with pytest.raises(Q.OperatorInputError, match="a release declares"):
        queue.enqueue(at=h_start(), operator=OP, origin="test", note=NOTE, action=Q.RELEASE,
                      target="TB-x", outcome="NOT_AT_BROKER",
                      confirmation=cat.release_phrase("TB-x"))


def test_b1_the_stop_comes_back_in_the_same_sync_as_the_release(hw):
    h, w = hw
    opened(h)
    held_back(h, w)
    assert release(h).status == "APPLIED"
    for _ in range(4):  # one sync per step (the runtime's cycle syncs twice at one time)
        h.clock.advance(5)
        h.coord.recover()
    [released] = events(h, C.ATTESTED_EXIT_RELEASED)
    [placed] = events(h, "PROTECTIVE_STOP_REPLACE_SUBMIT")
    assert placed.at == released.at and placed.seq > released.seq


def test_b2_flat_after_a_restart_the_release_still_gets_its_window(tmp_path):
    # Flat in the ledger, then a restart: no stop upkeep reads the contract's position for a flat
    # idea, so the release's own check must feed its window, or it never takes effect.
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    held_back(h, w)
    assert settle(h).status == "APPLIED"
    [ex] = hand_sale(h, 2)
    assert attribute(h, {ex: 2}).status == "APPLIED"
    w.restart()
    assert release(h).status == "APPLIED"
    for _ in range(4):
        cycle(h)
    assert len(events(h, C.ATTESTED_EXIT_RELEASED)) == 1
    assert C.OPERATOR_SETTLEMENT_UNVERIFIED not in kinds(h)
    h.coord.close()


def test_b2_an_attributed_execution_never_explains_another_ideas_lower_position(hw):
    # Shared contract, p1 and p2 hold 2 each. A hand sale of 1 (E1) is attributed to p1 at once.
    # Then the broker holds 1 less again, with no execution it reports. E1 is in the ledger
    # already: it must not explain p2's lower cover (p2's stop stays until the window confirms).
    h, w = hw
    opened(h)
    opened(h, idea="p2")
    h.clock.advance(1)
    [e1] = hand_sale(h, 1, ref="MANUAL-inv-e1")
    assert attribute(h, {e1: 1}).status == "APPLIED"
    cycle(h)
    assert bot_stops(h) == {"p1:open": 1, "p2:open": 2} and held(h) == 3
    w.unreported.add("MANUAL-inv-e2")
    hand_sale(h, 1, ref="MANUAL-inv-e2")
    cycle(h)
    assert held(h) == 2 and bot_stops(h)["p2:open"] == 2
    assert events(h, "EXECUTION_ATTRIBUTED") == []
