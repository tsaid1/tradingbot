"""paper-portfolio-1: THE POSITION PROTECTED THROUGH A REFUSED CLOSE (DECIDED 89; brief PF2), on the FAKE
SDK session through the runtime's own assembly (``tests/pf_harness.py``). Requires the real
``ibapi``; no socket, no private file, invented data only.

This file holds the owner's POINT 4 (protection that cannot be confirmed: NEW EXPOSURE IS HALTED, no
opening and no addition in any idea, and the operator is alerted with what is held and what is
missing; exits and protective orders still pass; it lifts when the broker's listing confirms) and
the helpers the other proofs share (``tests/test_pf_close_proofs.py``: the quote checked first, the
restoration after the cancels, the ambiguous submission). The protection that must be there is the
STOP: a target that is not working is alerted on its own and never holds the halt.

Several ideas may share the contract: the proofs hold a second idea whose stop and target must not be
touched or counted. Measured times are written past pytest's capture (``PF2 MEASURED`` lines)."""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

from decimal import Decimal

import pf_harness as H
from _ibkr_fake_tws import IN, frame
from _ibkr_fake_tws_orders import core_ref
from ibapi.protobuf.MarketDataType_pb2 import MarketDataType
from ibapi.protobuf.OpenOrdersEnd_pb2 import OpenOrdersEnd
from ibapi.protobuf.TickPrice_pb2 import TickPrice

from tradingbot.runtime import portfolio as RP

ADD_B = "Adding to our $TLT long here at 88.12."
# Every proof runs with the tests' timings (the order session's short reads, the deciding cycle
# pinned) and with the PRODUCT's timings, the clock unpinned for the close (F2 appeared only there)
TIMINGS = ["tests", "product"]
SECOND = pytest.mark.parametrize("second", [False, True], ids=["alone", "second-idea-held"])


def measured(capsys, text: str) -> None:
    with capsys.disabled():
        print(f"\nPF2 MEASURED {text}")


class Listing:
    """The fake broker's open-orders answer, with the orders in ``omitted`` left out (the broker
    does not list them: a lagging or partial view). ``clear()`` lists everything again."""

    def __init__(self, run) -> None:
        self.run, self.omitted = run, set()

        def handler(s, conn, req):
            for fo in s.orders.values():
                if fo.working and fo.order_id not in self.omitted:
                    conn.push(s._open(fo))
                    conn.push(s._status(fo))
            conn.push(frame(IN.OPEN_ORDER_END, OpenOrdersEnd()))

        run.tws.on["REQ_ALL_OPEN_ORDERS"] = handler

    def clear(self) -> None:
        self.omitted.clear()


def events(run, name: str) -> list[dict]:
    return [e["detail"] for e in run.service.store.events() if e["event"] == name]


def alerts(run) -> dict[str, str]:
    return {a["key"]: a["detail"] for a in run.service.store.alerts(open_only=True)}


def step(run, text: str, *, age: float = 0.0, cycles: int = 2) -> dict:
    run.post(text, age=age)
    run.cycles(cycles)
    return run.last_decision()


def portfolio_run(tmp_path, timings: str) -> H.PortfolioRun:
    return H.PortfolioRun(tmp_path / "run", product_timings=timings == "product")


def held(run, kind: str, second: bool) -> tuple[str, str | None]:
    """The idea the publisher will close (``kind``: "stop", a stop only; "target", a stop and a
    target), opened with its deciding cycle pinned; with ``second``, another idea of the other kind
    is held first in the same contract (its publisher close arrived late: blocked, so it stays
    held and protected). Returns the two ideas' entry references."""
    texts = {"stop": H.OPEN_A, "target": H.OPEN_B}
    other = None
    if second:
        o = step(run, texts["target" if kind == "stop" else "stop"])
        assert o["status"] == "EXECUTED", o
        run.cycles(20)
        late = step(run, H.CLOSE, age=100)
        assert late["status"] == "BLOCK" and "SOURCE_STALE_OR_FUTURE" in late["reasons"], late
        other = o["order_ref"]
    d = step(run, texts[kind])
    assert d["status"] == "EXECUTED" and "PROTECTION_CONFIRMED" in d["reasons"], d
    return d["order_ref"], other


def protective(run, ref: str | None) -> list[tuple]:
    """The idea's orders WORKING at the fake broker: (type, quantity, price, order id)."""
    return sorted((fo.order.orderType, int(Decimal(fo.order.totalQuantity)),
                   fo.order.auxPrice if fo.order.orderType == "STP" else fo.order.lmtPrice,
                   fo.order_id) for fo in run.tws.orders.values()
                  if ref and fo.working and f"{ref}." in fo.order.orderRef)


def idea_of(run, ref: str) -> tuple[int, str | None]:
    """(quantity, protection) of the idea whose entry is ``ref``, from the execution core's ledger."""
    for p in run.service.coordinator.store.positions():
        if (p.stop_ref or "").startswith(f"{ref}.") or (p.target_ref or "").startswith(f"{ref}."):
            return int(p.quantity), p.protection
    raise AssertionError(f"no idea with the entry {ref}")


def sells(run) -> list:
    """Every closing SALE the fake broker received (a SELL limit with no parent; a stop placed
    again is not one)."""
    return [f for f in run.tws.placed() if f.order.action == "SELL" and not f.order.parentId
            and f.order.orderType == "LMT"]


class BadQuotes:
    """While ``on``, the fake's quote is unusable for the close. With the PRODUCT's timings the
    stream delivers the bid and the ask but never a last: it waits its whole eight-second window,
    so each side is that old at its own observation (GENUINELY stale against the policy's five
    seconds). With the tests' one-second window, the quote is delayed data (outside the policy:
    not live). ``off()`` restores the stream."""

    def __init__(self, run, product: bool) -> None:
        self.run, self.on = run, False
        self.normal = normal = run.tws.on["REQ_MKT_DATA"]

        def handler(s, conn, req):
            if not self.on:
                return normal(s, conn, req)
            if not product:
                s.market_data_type = 3
                try:
                    return normal(s, conn, req)
                finally:
                    s.market_data_type = 1
            rid = req.reqId
            conn.push(frame(IN.MARKET_DATA_TYPE, MarketDataType(reqId=rid, marketDataType=1)))
            for tick, price in ((1, s.bid), (2, s.ask)):
                conn.push(frame(IN.TICK_PRICE, TickPrice(reqId=rid, tickType=tick, price=price,
                                                         size="100", attrMask=0)))
            return None

        run.tws.on["REQ_MKT_DATA"] = handler

    def after_first_read(self) -> None:
        """From the end of the next read of the execution quote on (the gateway's: the close is
        decided on a fresh quote; every read after it, the core's, is unusable)."""
        b = self.run.broker
        read = b.quote

        def then_bad(contract):
            try:
                return read(contract)
            finally:
                self.on = True
                b.quote = read

        b.quote = then_bad

    def off(self) -> None:
        self.on = False
        self.run.tws.on["REQ_MKT_DATA"] = self.normal


def close_cycle(run, timings: str) -> dict:
    """The publisher's close, decided in one cycle (pinned with the tests' timings; the clock
    flowing with the product's), then two cycles."""
    run.pin_decisions = timings == "tests"
    run.post(H.CLOSE)
    run.cycle()
    return run.last_decision()


def two_ideas(run) -> tuple[str, str]:
    """Idea A (a stop) held, the publisher's close of it arriving late (blocked: A stays held and
    protected at the broker), then idea B (a stop and a target) opened in the same contract."""
    a = step(run, H.OPEN_A)
    assert a["status"] == "EXECUTED", a
    run.cycles(20)
    late = step(run, H.CLOSE, age=100)
    assert late["status"] == "BLOCK" and "SOURCE_STALE_OR_FUTURE" in late["reasons"], late
    b = step(run, H.OPEN_B)
    assert b["status"] == "EXECUTED", b
    assert sorted(p for _, _, p in run.ideas().values()) == ["CONFIRMED", "CONFIRMED"]
    return a["order_ref"], b["order_ref"]


class LostAck:
    """The next closing SALE (a SELL with no parent) reaches the fake broker but no callback comes
    back: the order session's acknowledgement wait ends with the outcome unknown. Its fate at the
    broker: "working" (listed, unfilled), "filled" (listed, filled later by the test), "dead"
    (rejected at the broker: completed, never working), "no trace" (it never reached the broker)."""

    def __init__(self, run, fate: str) -> None:
        self.run, self.fate, self.order_id = run, fate, None
        place = run.tws.on["PLACE_ORDER"]

        def handler(s, conn, req):
            o = req.order
            if self.order_id is not None or o.action != "SELL" or o.parentId or \
                    req.orderId in s.orders:
                return place(s, conn, req)
            self.order_id = req.orderId
            if fate == "no trace":
                return None
            s.ack_lost, autofill = True, s.autofill
            s.autofill = False
            if fate == "dead":
                s.reject_refs[core_ref(o.orderRef)] = (201, "Order rejected - reason: invented")
            try:
                return place(s, conn, req)
            finally:
                s.ack_lost, s.autofill = False, autofill

        run.tws.on["PLACE_ORDER"] = handler


# ================================================================== point 4: the halt of new exposure
def test_new_exposure_halts_while_a_stop_is_not_listed_and_lifts_when_it_is(tmp_path):
    """Idea A's stop works at the broker, but the broker stops LISTING it: the core reports it
    unprotected and the session halts new exposure (journaled, alerted with what is held and what is
    missing). An addition is held with its own code, nothing sent; across a restart the same. Once
    the broker lists the stop again, the halt lifts by itself and the same addition is sent."""
    with H.PortfolioRun(tmp_path / "run") as run:
        a = step(run, H.OPEN_A)
        assert a["status"] == "EXECUTED", a
        held = run.broker_position()
        listing = Listing(run)
        listing.omitted.add(run.stop_order(a["order_ref"]).order_id)
        run.cycles(2)
        (halted,) = events(run, RP.EXPOSURE_HALTED)
        assert halted["detail"].startswith(RP.EXPOSURE_HALT)
        assert f"holds {held}: missing its stop" in halted["detail"]
        text = alerts(run)[RP.EXPOSURE_ALERT]
        assert f"holds {held}: missing its stop" in text and "No opening and no addition" in text
        frames = len(run.tws.placed())
        d = step(run, H.RAISE_A)  # the stop's amendment is a protective action: not halted
        assert d["action"] == "MODIFY" and RP.EXPOSURE_HALT not in d["reasons"], d
        add = step(run, H.ADD_A)
        assert add["status"] == "HOLD" and RP.EXPOSURE_HALT in add["reasons"], add
        run.restart()  # the halt is the core's state and the broker's listing: the same again
        run.cycles(1)
        add = step(run, H.ADD_A)
        assert add["status"] == "HOLD" and RP.EXPOSURE_HALT in add["reasons"], add
        assert len([f for f in run.tws.placed() if f.order.action == "BUY"]) == 1
        assert run.broker_position() == held
        listing.clear()  # the broker lists the stop again
        run.cycles(2)
        assert events(run, RP.EXPOSURE_LIFTED) and RP.EXPOSURE_ALERT not in alerts(run)
        assert run.broker.exposure_halt is None
        add = step(run, H.ADD_A)
        assert add["status"] == "EXECUTED", add
        assert run.broker_position() > held and len(run.tws.placed()) > frames


def test_the_halt_covers_every_idea_and_lets_exits_pass(tmp_path):
    """Two ideas in the contract. Idea A's stop is no longer listed: an addition to idea B, whose
    stop and target are both listed, is held all the same (no opening and no addition in ANY idea).
    The publisher's close of B, an exit, still passes and is sent. The halt stays while A's stop is
    not listed and lifts once it is."""
    with H.PortfolioRun(tmp_path / "run") as run:
        ref_a, _ = two_ideas(run)
        listing = Listing(run)
        listing.omitted.add(run.stop_order(ref_a).order_id)
        run.cycles(2)
        assert run.broker.exposure_halt and "missing its stop" in run.broker.exposure_halt
        add = step(run, ADD_B)
        assert add["status"] == "HOLD" and RP.EXPOSURE_HALT in add["reasons"], add
        close = step(run, H.CLOSE, cycles=3)  # the publisher closes B: an exit, not halted
        assert close["status"] == "EXECUTED", close
        ideas = run.ideas()
        assert sorted(q for q, _, _ in ideas.values()) == [0, run.broker_position()]
        assert run.broker.exposure_halt is not None  # A's stop still not listed
        listing.clear()
        run.cycles(2)
        assert run.broker.exposure_halt is None and events(run, RP.EXPOSURE_LIFTED)


def test_a_target_not_working_is_alerted_and_never_halts(tmp_path):
    """The protection that must be there is the stop. Idea B's TARGET is no longer listed by the
    broker (its stop is): nothing halts, an addition would not be held for it, and the operator is
    told what is held, the stop that works and that the target is not working, and why. Listed
    again, the alert clears."""
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        held_b = idea_of(run, ref_b)[0]
        target = next(p for p in protective(run, ref_b) if p[0] == "LMT")
        listing = Listing(run)
        listing.omitted.add(target[3])
        run.cycles(2)
        assert run.broker.exposure_halt is None and not events(run, RP.EXPOSURE_HALTED)
        text = alerts(run)[RP.TARGET_ALERT]
        assert f"holds {held_b}; its stop " in text and f"working at the broker for {held_b}" in text
        assert "is not working: the broker does not list it working" in text
        assert " at 92.00 " in text
        assert RP.EXPOSURE_ALERT not in alerts(run)
        listing.clear()
        run.cycles(2)
        assert RP.TARGET_ALERT not in alerts(run)
