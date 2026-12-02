"""THE PRODUCT'S TIMINGS, THE CLOCK UNPINNED (correction round 3: the review of e797369, "before any
session" items 1 and 3 and its section 7; the owner's decision of 2 December 2026, DECIDED 82).
Offline, on the FAKE SDK session (``tests/r2p_harness.py``); requires the real ``ibapi``. No
socket, no private file, invented data only.

The functional tests pin the clock through a deciding cycle (``PaperRun``), which removes load
flakiness and also hides any check that measures wall time inside that cycle: with the session's
production stream timings every publisher close was refused (``EXIT_WITHOUT_QUOTE``,
``BROKER_QUOTE_STALE``), because every read of a decision was stamped no later than the
decision's reference time while the core judges an exit's quote against the clock after its
read. THE CLOSE FIX (``runtime.service._PaperCoordinator``,
``IndexExitPaperBroker.refreshed_reference_time``): for an action that is not an opening, the
reference time is refreshed after the gateway's decision, immediately before the core executes
it, and at every read of that execution. Here every order-session timing is the product's own
(``PaperRun(product_timings=True)``: each quote read waits its one-second settle, the index read
its two-second window, every acknowledgement, cancel and request wait its own) and the clock
flows (``pin_decisions=False``). The fake index prints every second in the background, as the
real index does (the review's section 4).

Each test asserts the OUTCOME and writes what real time left to the output (``R2P5 MEASURED``
lines: the opening's send slack, the close's quote ages against the policy's limit), in
milliseconds.

WHAT LOAD EACH TOLERATES (real time decides, against the product's own limits, never widened):

* an opening: its transmitting frame must leave before its send deadline. On this machine it
  leaves about 0.9 s before; a stall longer than that between the decision's last observation
  and the last frame refuses the opening before anything transmits (the product is right). An
  attempt refused that way, or one that leaves with less than ``ROOM`` to spare, is repeated in a
  fresh run, up to ``ATTEMPTS``, but only when the machine measurably stalled (the decision took
  longer than the product's own waits by more than ``STALL``); otherwise the test fails. When
  every attempt was so refused, the test is marked xfail with the measurements (never weakened).
* a stop change: nothing in it measures wall time but the session's request timeouts (ten
  seconds per read); it tolerates stalls of several seconds.
* a publisher close: each exit read is judged at its own duration plus its sides' ages at
  observation (about 2.1 s here, the fake's prices dating from the read's start) against the
  policy's limit (5 s in these tests): it tolerates a stall of about 1.5 s inside one read, and
  the re-price after the cancels reads again for up to three seconds. A close refused before
  anything was cancelled, on a read the machine stalled, is written again (a new line), up to
  ``ATTEMPTS``; then xfail as above.
"""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws import IN, frame
from _ibkr_fake_tws_spx import SPX_CON_ID, SPY_CON_ID, ticker
from ibapi.protobuf.MarketDataType_pb2 import MarketDataType
from ibapi.protobuf.TickPrice_pb2 import TickPrice
from r2p_harness import (
    CLOSE_TEXT,
    ENTRY_TEXT,
    POLICY,
    PRODUCT_TIMINGS,
    STOP_MOVE_TEXT,
    PaperRun,
)
from test_r2p_end_to_end import assert_flat_and_reconciled, plan_value

from tradingbot.ibkr_orders import runtime_binding as RB
from tradingbot.models import Action

ATTEMPTS = 3
ROOM = 0.25  # s: an opening's transmitting frame must leave at least this long before its deadline
STALL = 0.5  # s beyond the product's own waits: evidence that the machine, not the product, was slow
SETTLE = PRODUCT_TIMINGS["stream_settle_seconds"]  # each execution-quote read's settle (1 s)
LIMIT = float(POLICY["max_quote_age_seconds"])  # the policy's quote-age limit in these tests


def measured(capsys, text: str) -> None:
    """A measurement written to the run's own output, past pytest's capture."""
    with capsys.disabled():
        print(f"\nR2P5 MEASURED {text}")


class Recorder:
    """What real time did in a run: every quote read of the binding (its span, the binding's
    reference time while it ran, its stamp, its age against the clock after it, the adapter's
    evidence), every quote read of the order session itself (the binding's and the guard's: their
    spans and the product's own wait in each), every frame (its monotonic moment and the opening's
    send deadline in flight), every action the core executed and every entry of the close fix."""

    def __init__(self, run: PaperRun) -> None:
        self.run, b, s = run, run.broker, run.session
        self.reads: list[dict] = []
        self.session_reads: list[tuple[float, float, float]] = []
        self.frames: list[dict] = []
        self.executed: list[dict] = []
        self.refreshed: list = []
        self.decided: list[float] = []
        quote, index, check, session_quote = (b.quote, b.reference_quote, s.pre_send_check,
                                              s.quote)
        execute, refreshed, decision = (run.service.coordinator.execute,
                                        b.refreshed_reference_time, b.set_decision)

        def read(kind, fn, contract):
            reference, start = b._reference, time.monotonic()
            out = fn(contract)
            self.reads.append({"kind": kind, "start": start, "end": time.monotonic(),
                               "reference": reference, "received_at": out.received_at,
                               "age": (run.clock() - out.received_at).total_seconds(),
                               "report": dict(b.last_quote_report or {}) if kind == "SPY" else
                               dict(b.reference_reports[-1]), "action": self.executing()})
            return out

        def read_at_session(contract, *args, **kw):
            start = time.monotonic()
            try:
                return session_quote(contract, *args, **kw)
            finally:
                wait = kw.get("stream_seconds") or SETTLE  # the index's window, else the settle
                self.session_reads.append((start, time.monotonic(), wait))

        def pre_send(p, kind):
            self.frames.append({"mono": time.monotonic(), "wall": run.clock(),
                                "sending": b._sending, "action": p.action, "kind": kind})
            return check(p, kind)

        def executing_action(source, action, gate, *, now=None):
            rec = {"action": action.action, "reference": b._reference, "start": time.monotonic()}
            self.executed.append(rec)
            try:
                return execute(source, action, gate, now=now)
            finally:
                rec["end"] = time.monotonic()
                rec["reference_after"] = b._reference

        def refreshing():
            self.refreshed.append(self.executing())
            return refreshed()

        def deciding(published_at):
            self.decided.append(time.monotonic())
            return decision(published_at)

        b.quote = lambda c: read("SPY", quote, c)
        b.reference_quote = lambda c: read("INDEX", index, c)
        s.quote = read_at_session
        s.pre_send_check = pre_send
        run.service.coordinator.execute = executing_action
        b.refreshed_reference_time = refreshing
        b.set_decision = deciding

    def executing(self):
        open_ = [e for e in self.executed if "end" not in e]
        return open_[-1]["action"] if open_ else None

    def stall(self, since: float, until: float) -> float:
        """How much longer than the product's own waits (each quote read's settle, each index
        read's window, the order session's own reads included) the stretch ``since``..``until``
        took, in seconds."""
        waits = sum(w for start, end, w in self.session_reads if since <= start and end <= until)
        return (until - since) - waits


def product_run(root, **kw) -> PaperRun:
    run = PaperRun(root, pin_decisions=False, product_timings=True, **kw)
    assert RB.INDEX_STREAM_SECONDS == 2.0 and run.session._stream_settle_seconds == SETTLE == 1.0
    run.tws.index_ticker = ticker(run.tws, every=1.0, step=0.0, seconds=600.0)
    return run


def stop_ticking(run: PaperRun) -> None:
    run.tws.ticking = False
    run.tws.index_ticker.join(timeout=5)


def opened_pinned(run: PaperRun) -> list[dict]:
    """The opening with its deciding cycle pinned (the functional tests' way; the opening's own
    unpinned proof is ``test_an_opening_with_the_products_timings_unpinned``), so that the tests
    of the actions after it do not depend on the opening's race."""
    run.cycle()
    run.advance(1)
    run.post(ENTRY_TEXT)
    run.pin_decisions = True
    try:
        run.cycle()
    finally:
        run.pin_decisions = False
    run.cycles(2)
    (d,) = run.decisions()
    assert d["status"] == "EXECUTED", run.explain()
    return run.frames()


# ================================================================== 1. an opening


def test_an_opening_with_the_products_timings_unpinned(tmp_path, capsys):
    """The opening, untouched by the close fix: decided and sent with the product's timings and
    the clock flowing; its frames exactly as in the functional tests; every read of its decision
    stamped no later than the decision's reference time (the clamp kept, the close fix never
    entered); every frame before its send deadline, the transmitting one's slack measured on
    monotonic time and at least ``ROOM``."""
    refused = []
    for attempt in range(1, ATTEMPTS + 1):
        with product_run(tmp_path / f"attempt-{attempt}") as run:
            try:
                rec = Recorder(run)
                run.cycle()
                run.advance(1)
                run.post(ENTRY_TEXT)
                run.cycle()
                cycle_end = time.monotonic()
                run.cycles(2)
            finally:
                stop_ticking(run)
            (d,) = run.decisions()
            last = rec.frames[-1] if rec.frames else None
            if d["status"] != "EXECUTED" or len(rec.frames) != 3:
                # refused: safely (nothing transmitted or executed, nothing working) and only on
                # a machine that measurably stalled, or the test fails
                assert not run.tws.execs and run.broker_position() == 0, run.explain()
                assert not [o for o in run.tws.orders.values() if o.working], run.explain()
                stall = rec.stall(rec.decided[0], last["mono"] if last else cycle_end)
                refused.append((attempt, d["status"], d["reasons"][-3:], round(stall, 3)))
                assert stall > STALL, ("refused without a stall", refused, run.explain())
                continue
            slack = [(f["sending"][0] - f["wall"]).total_seconds() for f in rec.frames]
            mono_deadline = rec.frames[0]["mono"] + slack[0]  # the deadline, on the monotonic clock
            sent = mono_deadline - last["mono"]
            stall = rec.stall(rec.decided[0], last["mono"])
            if sent < ROOM:
                refused.append((attempt, "EXECUTED with less than ROOM", round(sent, 3),
                                round(stall, 3)))
                assert stall > STALL, ("too little slack without a stall", refused, run.explain())
                continue
            # the frames as the functional tests have them
            plan = next(i for i in run.service.coordinator.store.intents() if i.plan)
            entry, stop, target = run.frames()
            assert (entry["action"], entry["quantity"], entry["type"], entry["contract"]) == (
                "BUY", "1", "LMT", f"SPY STK conId {SPY_CON_ID}")
            assert Decimal(str(entry["limit"])) == Decimal(plan_value(plan, "entry_limit"))
            for f, is_more, level in ((stop, False, 6650.0), (target, True, 6950.0)):
                assert f["conditions"] == [{"type": 1, "index_con_id": SPX_CON_ID,
                                            "exchange": "CBOE", "is_more": is_more,
                                            "level": level, "trigger_method": 2}]
            assert run.protection() == ["CONFIRMED"] and run.ledger() == [1]
            # the clamp kept: the close fix never entered; every execution-quote read of the
            # decision stamped no later than its reference time
            (opening,) = rec.executed
            assert opening["action"] == Action.OPEN and rec.refreshed == []
            assert opening["reference"] is not None
            decision = [r for r in rec.reads if r["kind"] == "SPY"
                        and rec.decided[0] <= r["start"] and r["end"] <= last["mono"]]
            assert len(decision) == 2  # the gateway's and the core's
            assert all(r["reference"] == opening["reference"]
                       and r["received_at"] <= opening["reference"] for r in decision)
            assert all(s > 0 for s in slack) and sent >= ROOM
            measured(capsys, f"opening (attempt {attempt}): the transmitting frame left "
                     f"{sent * 1000:.0f} ms before its send deadline ({last['sending'][1]}); "
                     f"the three frames {', '.join(f'{s * 1000:.0f}' for s in slack)} ms before "
                     f"it; the decision took {stall * 1000:.0f} ms beyond the product's own waits; "
                     f"earlier attempts: {refused or 'none'}")
            return
    pytest.xfail(f"every attempt was refused safely on a machine that stalled: {refused}")


# ================================================================== 2. a stop change


def test_a_stop_change_with_the_products_timings_unpinned(tmp_path, capsys):
    """The publisher moves the stop: the close fix refreshes the reference time for it (a MODIFY
    is not an opening) and sets it back; the condition's level is amended at the broker and
    confirmed by its echo, the decision EXECUTED, with the product's timings and the clock
    flowing."""
    with product_run(tmp_path) as run:
        try:
            _, stop, _ = opened_pinned(run)
            rec = Recorder(run)
            run.post(STOP_MOVE_TEXT)
            run.cycle()
            run.cycles(2)
        finally:
            stop_ticking(run)
        d = run.decisions()[-1]
        assert (d["action"], d["status"]) == ("MODIFY", "EXECUTED"), run.explain()
        assert "PROTECTION_CONFIRMED" in d["reasons"]
        amended = run.frames()[-1]
        assert len(run.frames()) == 4 and amended["order_id"] == stop["order_id"]
        assert amended["conditions"][0]["level"] == 6700.0
        assert run.working()[0][1:] == ("PreSubmitted", "BELOW 6700")
        assert run.protection() == ["CONFIRMED"]
        (modify,) = rec.executed
        assert modify["action"] == Action.MODIFY and rec.refreshed == [Action.MODIFY]
        assert modify["reference_after"] == modify["reference"] is not None  # set back
        measured(capsys, f"stop change: executed in {(modify['end'] - modify['start']) * 1000:.0f}"
                 " ms")


# ================================================================== 3. a publisher close


class StaleQuotes:
    """While ``on``, the fake's SPY stream delivers the bid and ask but never a last: the adapter's
    stream cannot end early and waits its whole window (the product's eight seconds), so each side
    is that old at its own observation: GENUINELY stale. ``off()`` restores the usual stream."""

    def __init__(self, run: PaperRun) -> None:
        self.run, self.on = run, False
        self.normal = normal = run.tws.on["REQ_MKT_DATA"]

        def handler(s, conn, req):
            if not (self.on and req.contract.symbol == "SPY"):
                return normal(s, conn, req)
            rid = req.reqId
            conn.push(frame(IN.MARKET_DATA_TYPE, MarketDataType(reqId=rid, marketDataType=1)))
            for tick, price in ((1, s.bid), (2, s.ask)):
                conn.push(frame(IN.TICK_PRICE, TickPrice(reqId=rid, tickType=tick, price=price,
                                                         size="100", attrMask=0)))
            return None

        run.tws.on["REQ_MKT_DATA"] = handler

    def off(self) -> None:
        self.on = False
        self.run.tws.on["REQ_MKT_DATA"] = self.normal


def test_a_publisher_close_with_the_products_timings_unpinned(tmp_path, capsys):
    """THE CLOSE FIX, end to end: with the product's timings and the clock flowing, a publisher
    close is EXECUTED: the target's cancel, its confirming read, then the stop's cancel, then the
    closing SELL limit at the bid; filled; flat and reconciled. Every exit read is stamped at its
    own read (no reference time while the close ran) and aged by its own duration and its sides'
    ages at observation, under the policy's limit; the decision's reference time set back after."""
    with product_run(tmp_path) as run:
        try:
            _, stop, target = opened_pinned(run)
            rec = Recorder(run)
            requests_before = len(run.tws.requests)
            refused = []
            for attempt in range(1, ATTEMPTS + 1):
                rec.reads.clear()
                run.post(CLOSE_TEXT)
                run.cycle()
                close = run.decisions()[-1]
                if close["status"] == "EXECUTED" or run.tws.count("CANCEL_ORDER"):
                    break
                # refused before anything was cancelled: only on a read the machine stalled
                assert "BROKER_QUOTE_STALE" in close["reasons"], run.explain()
                slowest = max(r["end"] - r["start"] for r in rec.reads if r["kind"] == "SPY")
                refused.append((attempt, close["reasons"][-2:], round(slowest, 3)))
                assert slowest > SETTLE + STALL, (refused, run.explain())
                assert [w[1:] for w in run.working()] == [("PreSubmitted", "BELOW 6650"),
                                                          ("PreSubmitted", "ABOVE 6950")]
                run.cycles(1)
            else:
                pytest.xfail(f"every close was refused on a read the machine stalled: {refused}")
            run.cycles(2)
        finally:
            stop_ticking(run)
        assert (close["action"], close["status"]) == ("CLOSE", "EXECUTED"), run.explain()
        # THE ORDER at the broker: the target's cancel, its confirming read, the stop's cancel,
        # then the closing order
        after = run.tws.requests[requests_before:]
        names = [n for n, _ in after]
        cancels = [(i, r.orderId) for i, (n, r) in enumerate(after) if n == "CANCEL_ORDER"]
        assert [oid for _, oid in cancels] == [target["order_id"], stop["order_id"]]
        (place,) = [(i, r) for i, (n, r) in enumerate(after) if n == "PLACE_ORDER"]
        assert cancels[0][0] < names.index("REQ_COMPLETED_ORDERS", cancels[0][0]) < cancels[1][0]
        assert cancels[1][0] < place[0]
        sell = place[1].order
        assert (sell.action, sell.orderType, sell.totalQuantity, sell.lmtPrice) == (
            "SELL", "LMT", "1", 680.1)
        for oid in (stop["order_id"], target["order_id"]):
            assert run.tws.orders[oid].status == "Cancelled"
        assert_flat_and_reconciled(run)
        assert run.submissions() == 4
        # every exit read stamped at its own read, judged with room; the reference set back
        executed = [e for e in rec.executed if e["action"] == Action.CLOSE][-1]
        assert rec.refreshed[-1] == Action.CLOSE
        exits = [r for r in rec.reads if r["kind"] == "SPY" and r["action"] == Action.CLOSE]
        assert len(exits) >= 2 and all(r["reference"] is None for r in exits)
        assert all(r["received_at"] > executed["reference"] for r in exits)
        assert all(r["age"] < LIMIT for r in exits)
        assert executed["reference_after"] == executed["reference"] is not None
        ages = [round(r["age"] * 1000) for r in exits]
        measured(capsys, f"close: {len(exits)} exit reads (the core's and the dry checks'), aged "
                 f"{ages} ms against the policy's {LIMIT * 1000:.0f} ms (room at the oldest "
                 f"{LIMIT * 1000 - max(ages):.0f} ms); executed in "
                 f"{(executed['end'] - executed['start']) * 1000:.0f} ms; refused before: "
                 f"{refused or 'none'}")


def test_a_genuinely_stale_quote_still_leaves_both_exits_working(tmp_path, capsys):
    """The close fix does not turn a stale quote into a fresh one. The gateway decides the close
    on a fresh read; then the execution quote is GENUINELY stale: each side older than the
    policy's limit at its own observation (the stream's whole eight-second window). The core's
    exit read, stamped at its own time, refuses the close (EXIT_WITHOUT_QUOTE, BROKER_QUOTE_STALE)
    before anything is cancelled: both exits stay working at the broker, echoed, protection
    CONFIRMED; nothing sent; the share held."""
    with product_run(tmp_path) as run:
        try:
            opened_pinned(run)
            rec = Recorder(run)
            stale, index = StaleQuotes(run), run.broker.reference_quote

            def then_stale(contract):  # the decision's index read follows the gateway's quote
                try:
                    return index(contract)
                finally:
                    stale.on = True

            run.broker.reference_quote = then_stale
            run.post(CLOSE_TEXT)
            run.cycle()
            stale.off()
            run.broker.reference_quote = index
            run.cycles(2)
        finally:
            stop_ticking(run)
        close = run.decisions()[-1]
        assert (close["action"], close["status"]) == ("CLOSE", "REFUSED"), run.explain()
        assert close["reasons"][-2:] == ["EXIT_WITHOUT_QUOTE", "BROKER_QUOTE_STALE"]
        (read,) = [r for r in rec.reads if r["kind"] == "SPY" and r["action"] == Action.CLOSE]
        gateway = [r for r in rec.reads if r["kind"] == "SPY" and r["end"] <= read["start"]][-1]
        assert gateway["report"]["bid_age_seconds"] < 2 * SETTLE  # the gateway's read: fresh
        assert read["reference"] is None  # stamped at its own read: still too old
        sides = (read["report"]["bid_age_seconds"], read["report"]["ask_age_seconds"])
        assert min(sides) > LIMIT and read["age"] > LIMIT
        assert run.tws.count("CANCEL_ORDER") == 0 and len(run.frames()) == 3
        assert [w[1:] for w in run.working()] == [("PreSubmitted", "BELOW 6650"),
                                                  ("PreSubmitted", "ABOVE 6950")]
        assert run.protection() == ["CONFIRMED"]
        assert run.ledger() == [1] and run.broker_position() == 1
        measured(capsys, f"stale close: the core's read aged {read['age'] * 1000:.0f} ms (its "
                 f"sides {min(sides) * 1000:.0f} ms old at observation) against "
                 f"{LIMIT * 1000:.0f} ms: refused, nothing cancelled, both exits working")


def test_a_quote_gone_stale_after_the_cancels_leaves_the_share_to_the_owner_as_today(tmp_path):
    """What the close fix does NOT change (the bounded exit mode, decision 7's unfilled close): the
    close's first read is fresh, the cancels go out (the target's, then the stop's), and the quote
    is GENUINELY stale from then on, so the re-price after the cancels finds no usable quote for
    its whole three seconds: the close is not sent (EXIT_WITHOUT_QUOTE, AFTER_NETTING), and the
    share is left without either exit, reported and alerted UNPROTECTED_POSITION, for the owner to
    close by hand (the runbook). The same happens when the machine stalls inside each of those
    reads."""
    with product_run(tmp_path) as run:
        try:
            _, stop, target = opened_pinned(run)
            stale, cancel = StaleQuotes(run), run.session.cancel

            def then_stale(order_id, *args, **kw):
                stale.on = True  # from the first cancel on
                return cancel(order_id, *args, **kw)

            run.session.cancel = then_stale
            run.post(CLOSE_TEXT)
            run.cycle()
            stale.off()
            run.session.cancel = cancel
            run.cycles(2)
        finally:
            stop_ticking(run)
        close = run.decisions()[-1]
        assert close["action"] == "CLOSE" and close["status"] != "EXECUTED", run.explain()
        assert close["reasons"][-3:] == ["EXIT_WITHOUT_QUOTE", "AFTER_NETTING",
                                         "BROKER_QUOTE_STALE"]
        assert [r.orderId for n, r in run.tws.requests if n == "CANCEL_ORDER"] == [
            target["order_id"], stop["order_id"]]
        assert len(run.frames()) == 3 and run.working() == [] and run.broker_position() == 1
        assert run.protection() == ["UNPROTECTED"]
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        assert "UNPROTECTED_POSITION" in [k for k, _, _ in run.notifier.sent]


def test_a_close_that_really_is_late_is_still_blocked_by_todays_rule(tmp_path):
    """A close written live 120 s before it is read: blocked by the gateway's signal-age rule
    (SOURCE_STALE_OR_FUTURE), as today; it never reaches the core, so the close fix never runs
    for it. Both exits stay working."""
    with product_run(tmp_path) as run:
        try:
            opened_pinned(run)
            rec = Recorder(run)
            run.advance(125)  # past the service's first start, so the age rule is what decides
            run.post(CLOSE_TEXT, age=120)
            run.cycle()
            run.cycles(1)
        finally:
            stop_ticking(run)
        late = run.decisions()[-1]
        assert (late["action"], late["status"], late["reasons"]) == (
            "CLOSE", "BLOCK", ["SOURCE_STALE_OR_FUTURE"]), run.explain()
        assert rec.executed == [] and rec.refreshed == []
        assert run.tws.count("CANCEL_ORDER") == 0 and len(run.frames()) == 3
        assert run.protection() == ["CONFIRMED"] and run.ledger() == [1]


def test_a_reduction_of_the_one_share_is_held_by_the_gateway(tmp_path):
    """WHAT A REDUCTION IS HERE: the experiment holds one share, and a publisher's reduction is a
    fraction strictly between none and all (a half, a quarter, 25%): a fraction of one share is
    never a whole share, so the gateway holds it (NON_INTEGER_REDUCTION) and it never reaches the
    core. Only a close sends an exit on this path. Both exits stay working."""
    with product_run(tmp_path) as run:
        try:
            opened_pinned(run)
            rec = Recorder(run)
            for text in ("Selling half of our $SPX long.",
                         "Taking profits on 25% of our $SPX long."):
                run.post(text)
                run.cycle()
                reduce = run.decisions()[-1]
                assert (reduce["action"], reduce["status"], reduce["reasons"]) == (
                    "REDUCE", "HOLD", ["NON_INTEGER_REDUCTION"]), run.explain()
        finally:
            stop_ticking(run)
        assert rec.executed == [] and run.tws.count("CANCEL_ORDER") == 0
        assert len(run.frames()) == 3 and run.protection() == ["CONFIRMED"]

