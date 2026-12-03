"""paper-portfolio-1: the owner's close rule proven on the fake SDK session (DECIDED 89 and 91)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# Through the runtime's own assembly (tests/pf_harness.py; helpers in tests/test_pf_refused_close.py).
# Requires the real ibapi; no socket, invented data only.
#
# Every proof runs with the tests' timings (the deciding cycle pinned) and with the PRODUCT's timings
# (every order-session wait the product's own, the clock flowing through the close), and alone and
# with a SECOND IDEA held in the same contract, whose stop and target must not be touched or counted.
# The idea closed has a stop and a TARGET (the case the floor exists for) unless a test says otherwise.
#
# - the quote checked first: nothing cancelled (test_a_close_whose_quote_check_fails...);
# - a quote gone bad after the cancels, and a refused submission: reconciled first, then the STOP
#   back for exactly the remaining shares (the floor), confirmed from the broker's listing, the
#   target recorded as not replaced; the time without a stop measured;
# - a part-filled close: the remainder only protected; the rest filling later handled; no oversell;
# - an exit filling while its cancel is in flight: no sale for shares already sold; the sibling
#   secured; the ledger and the broker agree;
# - an ambiguous close: nothing sent and nothing restored until the broker's evidence resolves it,
#   then the right one of filled, working, dead; no trace: the halt and the alert;
# - a restart in the middle of each: the same decision after it, nothing sent twice.
#
# Measured times are written past pytest's capture ("PF2 MEASURED" lines).
from __future__ import annotations

import time

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from _ibkr_fake_tws_orders import core_ref
from test_pf_refused_close import (
    SECOND,
    TIMINGS,
    BadQuotes,
    LostAck,
    alerts,
    close_cycle,
    events,
    held,
    idea_of,
    measured,
    portfolio_run,
    protective,
    sells,
)

from tradingbot.runtime import portfolio as RP

TARGET_NOT_REPLACED = "PROTECTIVE_TARGET_NOT_REPLACED"


class Frames:
    """The order session's cancels and placements, with their monotonic moments."""

    def __init__(self, run) -> None:
        self.run, self.rows = run, []
        s = run.session
        cancel, place = s.cancel, s.place

        def c(order_id, *a, **k):
            self.rows.append(("cancel", order_id, time.monotonic()))
            return cancel(order_id, *a, **k)

        def p(specs, *a, **k):
            self.rows.append(("place", tuple((x.action, x.order_type, int(x.quantity))
                                             for x in specs), time.monotonic()))
            return place(specs, *a, **k)

        s.cancel, s.place = c, p

    def no_stop_seconds(self, stop_id: int) -> float | None:
        """From the stop's cancel to the next stop placed (or sale sent)."""
        t0 = next((t for k, w, t in self.rows if k == "cancel" and w == stop_id), None)
        later = [t for k, w, t in self.rows if k == "place" and t0 is not None and t > t0]
        return None if t0 is None or not later else later[0] - t0


def core_events(run, idea_ref: str) -> list[str]:
    """The execution core's journal, in order, for the idea whose entry is ``idea_ref``."""
    store = run.service.coordinator.store
    idea = next(p.idea_id for p in store.positions()
                if (p.stop_ref or "").startswith(f"{idea_ref}."))
    return [e.event for e in store.journal() if e.idea_id == idea]


def open_kinds(run) -> list[str]:
    return run.open_exceptions()


def the_stop(run, ref: str) -> tuple:
    (stop,) = [p for p in protective(run, ref) if p[0] == "STP"]
    return stop


def assert_floor(run, ref: str, remaining: int, other: str | None, other_before: list) -> None:
    """THE FLOOR, as the broker shows it: exactly one stop of the idea working, for exactly the
    remaining shares, at the idea's stop level; no target; the core confirms it from the listing;
    the target recorded as not replaced and alerted; nothing halted; the other idea untouched."""
    qty, protection = idea_of(run, ref)
    assert qty == remaining
    stop = the_stop(run, ref)
    assert stop[1] == remaining and stop[2] == 86.9, stop
    assert [p for p in protective(run, ref) if p[0] == "LMT"] == []
    assert protection == "CONFIRMED"
    assert TARGET_NOT_REPLACED in open_kinds(run) and "UNPROTECTED_POSITION" not in open_kinds(run)
    text = alerts(run)[RP.TARGET_ALERT]
    assert f"holds {remaining}; its stop " in text and f"for {remaining}" in text
    assert "not placed again" in text and "by hand in TWS" in text
    assert run.broker.exposure_halt is None
    assert protective(run, other) == other_before
    assert run.service.coordinator.reconcile(run.clock()).clean


# ================================================================== 1. the quote checked first
@pytest.mark.parametrize("timings", TIMINGS)
@SECOND
def test_a_close_whose_quote_check_fails_cancels_nothing(tmp_path, timings, second):
    """THE OWNER'S FIRST CASE: the close is decided on a fresh quote, then the core's own check of
    the close quote fails (stale with the product's timings, not live with the tests'), while the
    stop and the target still work. NOTHING IS CANCELLED: the fake broker's own record holds no
    cancel frame and no sale; the stop and the target are exactly as they were (and the other
    idea's); the refusal is journaled with its own code (EXIT_WITHOUT_QUOTE, not after a netting)
    and the operator is told (an EXIT_REFUSED alert); protection stays confirmed, nothing halts."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        before = {r: protective(run, r) for r in (ref, other) if r}
        assert len(before[ref]) == 2  # the stop and the target
        cancels, frames = run.tws.count("CANCEL_ORDER"), len(run.tws.placed())
        bad = BadQuotes(run, product=timings == "product")
        bad.after_first_read()
        d = close_cycle(run, timings)
        bad.off()
        run.cycles(2)
        assert (d["action"], d["status"]) == ("CLOSE", "REFUSED"), d
        assert "EXIT_WITHOUT_QUOTE" in d["reasons"] and "AFTER_NETTING" not in d["reasons"], d
        assert run.tws.count("CANCEL_ORDER") == cancels and len(run.tws.placed()) == frames
        assert {r: protective(run, r) for r in before} == before
        assert all(p == "CONFIRMED" for q, _, p in run.ideas().values() if q > 0)
        (exc,) = [e for e in run.service.coordinator.store.exceptions(open_only=True)
                  if e.kind == "EXIT_WITHOUT_QUOTE"]
        assert "the protective stop at the broker remains the protection" in exc.detail
        assert "EXIT_REFUSED" in [k for k, _, _ in run.notifier.sent]
        assert run.broker.exposure_halt is None and not events(run, RP.EXPOSURE_HALTED)


# ================================================================== 2. a failure after the cancels
@pytest.mark.parametrize("timings", TIMINGS)
@pytest.mark.parametrize("restart", [False, True], ids=["", "restart"])
@SECOND
def test_a_quote_gone_bad_after_the_cancels_gives_the_stop_back(tmp_path, timings, restart,
                                                                 second, capsys):
    """The close's first read is good, the target and then the stop are cancelled (each after its
    dry check), and from the stop's cancel on the quote is unusable: the re-price finds nothing for
    its three seconds and the close is not sent (EXIT_WITHOUT_QUOTE, AFTER_NETTING). The core then
    RECONCILES (the sync that applies every fill) and only then places the STOP again for the
    idea's remaining shares, confirmed from the broker's listing; the target is recorded as not
    replaced and alerted. The time without a stop is measured. A restart after it: nothing is
    placed again."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        stop_id = the_stop(run, ref)[3]
        other_before = protective(run, other)
        frames = Frames(run)
        bad = BadQuotes(run, product=timings == "product")
        cancel = run.session.cancel

        def then_bad(order_id, *a, **k):
            if order_id == stop_id:
                bad.on = True  # from the stop's cancel on (its dry check passed before it)
            return cancel(order_id, *a, **k)

        run.session.cancel = then_bad
        d = close_cycle(run, timings)
        bad.off()
        run.session.cancel = cancel
        run.cycles(2)
        assert d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert d["reasons"][-3:-1] == ["EXIT_WITHOUT_QUOTE", "AFTER_NETTING"], d
        assert sells(run) == []  # never sent
        journal = core_events(run, ref)
        # reconciled first: the sync after the refusal, then the stop placed again
        assert journal.index("EXIT_WITHOUT_QUOTE") < journal.index("PROTECTIVE_STOP_REPLACE_SUBMIT")
        assert journal.count("PROTECTIVE_STOP_REPLACE_SUBMIT") == 1
        assert_floor(run, ref, qty, other, other_before)
        gap = frames.no_stop_seconds(stop_id)
        measured(capsys, f"stale after the cancels ({timings}, second idea {second}): no stop at "
                 f"the broker for {gap * 1000:.0f} ms (the stop's cancel to the stop placed again)")
        if restart:
            n = len(run.tws.placed())
            run.restart()
            run.cycles(3)
            assert len(run.tws.placed()) == n  # nothing placed twice
            assert_floor(run, ref, qty, other, other_before)


@pytest.mark.parametrize(("timings", "bad"), [("tests", "not live"), ("product", "not live"),
                                              ("product", "stale")])
@SECOND
def test_a_quote_gone_bad_between_the_two_cancels(tmp_path, timings, bad, second, capsys):
    """The quote goes bad AFTER the target's cancel and BEFORE the stop's. What the product does
    depends on how it is bad, because the stop's own dry check before its cancel
    (``IbkrPaperBroker.cancel`` -> ``_dry_check_exit`` -> ``exit_limit``) asks whether the exit
    could be PRICED and would pass the guard, not how old the quote is:

    * NOT LIVE (delayed data): the exit cannot be priced, the dry check refuses, the STOP IS KEPT.
      The close is refused (PROTECTIVE_CANCEL_UNCONFIRMED). Nothing is placed: never a second stop
      beside one still working, never the target alone beside the stop (outside one group the two
      could sell more than is held). The missing target is alerted, nothing halts.
    * LIVE BUT STALE (each side older than the policy's limit; only with the product's eight-second
      stream window): the dry check prices it and passes, so the STOP IS CANCELLED too; the
      re-price after the netting then refuses the stale quote (AFTER_NETTING) and THE FLOOR gives
      the stop back for every share. The time without a stop is measured. The owner's first point
      (the check while the stop and the target work) was made and passed before the target's
      cancel; this is his second point, a failure after the cancels."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        stop = the_stop(run, ref)
        target_id = next(p for p in protective(run, ref) if p[0] == "LMT")[3]
        other_before = protective(run, other)
        frames_before = len(run.tws.placed())
        frames = Frames(run)
        quotes = BadQuotes(run, product=bad == "stale")
        cancel = run.session.cancel

        def then_bad(order_id, *a, **k):
            if order_id == target_id:
                quotes.on = True  # from the target's cancel on
            return cancel(order_id, *a, **k)

        run.session.cancel = then_bad
        d = close_cycle(run, timings)
        quotes.off()
        run.session.cancel = cancel
        run.cycles(2)
        assert d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert sells(run) == []
        if bad == "not live":
            assert any(r.startswith("PROTECTIVE_CANCEL_UNCONFIRMED") for r in d["reasons"]), d
            assert len(run.tws.placed()) == frames_before  # nothing placed at all
            assert protective(run, ref) == [stop]  # the same stop, for every share
            assert idea_of(run, ref) == (qty, "CONFIRMED")
            text = alerts(run)[RP.TARGET_ALERT]
            assert f"holds {qty}; its stop " in text and "its target at 92.00 is not working" in text
            assert run.broker.exposure_halt is None
            assert protective(run, other) == other_before
        else:
            assert d["reasons"][-3:-1] == ["EXIT_WITHOUT_QUOTE", "AFTER_NETTING"], d
            assert [w for k, w, _ in frames.rows if k == "cancel"] == [target_id, stop[3]]
            assert_floor(run, ref, qty, other, other_before)
            gap = frames.no_stop_seconds(stop[3])
            measured(capsys, f"stale between the two cancels ({timings}, second idea {second}): "
                     f"the stop's dry check passed, the stop was cancelled; no stop at the broker "
                     f"for {gap * 1000:.0f} ms (its cancel to the stop placed again)")


@pytest.mark.parametrize("timings", TIMINGS)
@SECOND
def test_a_refused_submission_after_the_cancels_gives_the_stop_back(tmp_path, timings, second):
    """The close's netting cancels the target and the stop, then the order session refuses the
    closing sale before its frame (an invented refusal: nothing sent): the stop is placed again for
    every share held, confirmed from the listing; the target recorded as not replaced."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        check = run.session.pre_send_check

        def refuse_the_sale(p, kind):
            if p.action == "SELL" and p.order_type == "LMT" and not p.parent_id:
                return "INVENTED_REFUSAL: the sale is refused before its frame"
            return check(p, kind)

        run.session.pre_send_check = refuse_the_sale
        d = close_cycle(run, timings)
        run.session.pre_send_check = check
        run.cycles(2)
        assert d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert sells(run) == []
        assert_floor(run, ref, qty, other, other_before)
        # the publisher's idea is closed in the interpreter's book: nothing acts on it again
        stop = the_stop(run, ref)
        for text in (H.RAISE_B, H.CLOSE, "Raising our $TLT target to 93.00."):
            n = len(run.service.store.signal_actions())
            run.post(text)
            run.cycles(2)
            rows = run.service.store.signal_actions()[n:]
            assert rows and all(a["status"] == "HOLD" and "NO_OPEN_IDEA_IN_CONTEXT" in a["reasons"]
                                for a in rows), rows
        assert the_stop(run, ref) == stop and sells(run) == []
        assert "the bot does not act on it again" in alerts(run)[RP.TARGET_ALERT]


class RejectedSale:
    """The next closing sale reaches the fake broker and is REJECTED there (its error and a
    Cancelled status come back): a definite failure after the cancels."""

    def __init__(self, run) -> None:
        self.order_id = None
        place = run.tws.on["PLACE_ORDER"]

        def handler(s, conn, req):
            o = req.order
            if self.order_id is None and o.action == "SELL" and o.orderType == "LMT" \
                    and not o.parentId and req.orderId not in s.orders:
                self.order_id = req.orderId
                s.reject_refs[core_ref(o.orderRef)] = (201, "Order rejected - reason: invented")
            return place(s, conn, req)

        run.tws.on["PLACE_ORDER"] = handler


@pytest.mark.parametrize("timings", TIMINGS)
@SECOND
def test_a_sale_rejected_by_the_broker_after_the_cancels_gives_the_stop_back(tmp_path, timings,
                                                                             second):
    """A FAILED submission: the closing sale is sent and the broker REJECTS it. The rejection is
    resolved from the broker's own answer first; then the stop is placed again for every share
    held, confirmed from the listing; the target recorded as not replaced; one sale, never a
    second."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        sale = RejectedSale(run)
        d = close_cycle(run, timings)
        run.cycles(2)
        assert sale.order_id is not None and run.tws.orders[sale.order_id].rejected
        assert d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert len(sells(run)) == 1
        assert_floor(run, ref, qty, other, other_before)


# ================================================================== 3. a part-filled close
class RestingSale:
    """The next closing sale rests at the fake broker (no fill when sent); the test fills it."""

    def __init__(self, run) -> None:
        self.order_id = None
        place = run.tws.on["PLACE_ORDER"]

        def handler(s, conn, req):
            o = req.order
            if self.order_id is None and o.action == "SELL" and o.orderType == "LMT" \
                    and not o.parentId and req.orderId not in s.orders:
                self.order_id = req.orderId
                autofill, s.autofill = s.autofill, False
                try:
                    return place(s, conn, req)
                finally:
                    s.autofill = autofill
            return place(s, conn, req)

        run.tws.on["PLACE_ORDER"] = handler


class LateReport:
    """A fill the broker shows at once in the order's status and the position, whose EXECUTION
    REPORT arrives only on ``release()``: the core's ledger lags the broker meanwhile."""

    def __init__(self, run) -> None:
        self.run, self.frames, self.execs = run, [], []

    def fill(self, order_id: int, qty: int, price: float) -> None:
        tws = self.run.tws
        n, push = len(tws.execs), tws.push
        tws.push = self.frames.append  # every frame of the fill held back ...
        try:
            tws.fill(order_id, qty, price)
        finally:
            tws.push = push
        self.execs += tws.execs[n:]
        del tws.execs[n:]  # ... and the execution itself
        tws.push(tws._status(tws.orders[order_id]))  # only the order's status: filled in part

    def release(self) -> None:
        tws = self.run.tws
        tws.execs += self.execs
        for raw in self.frames:
            tws.push(raw)
        self.frames, self.execs = [], []


@pytest.mark.parametrize("timings", TIMINGS)
@pytest.mark.parametrize("rest", ["cancelled", "filled", "cancelled-restart",
                                  "cancelled-report-late"])
@SECOND
def test_a_part_filled_close_protects_the_remainder_only(tmp_path, timings, rest, second):
    """THE OWNER'S SECOND CASE: the closing sale fills in part. While the rest works (an exit in
    flight, listed) nothing is placed beside it. Then either the rest is cancelled at the exit's
    ten-second life (the stop placed again for EXACTLY the unfilled remainder, never more, the
    target recorded as not replaced), or the rest fills (the idea flat, nothing placed). Never more
    sold than held. With a restart while the rest works: the same. RECONCILED FIRST: when the
    part fill's execution report is late (the broker's order status and position show it, the
    ledger does not yet), nothing is placed until the report arrives and the ledger has applied it
    (EXIT_FILLS_NOT_APPLIED meanwhile, and new exposure halted); then the stop for the remainder."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        other_qty = idea_of(run, other)[0] if other else 0
        sale = RestingSale(run)
        close_cycle(run, timings)
        assert sale.order_id is not None and len(sells(run)) == 1
        part = qty // 2
        late = LateReport(run)
        if rest == "cancelled-report-late":
            late.fill(sale.order_id, part, run.tws.bid)
            run.cycles(3)  # past the sale's ten-second life: cancelled; the report still late
            assert run.tws.orders[sale.order_id].status == "Cancelled"
            assert [p for p in protective(run, ref) if p[0] == "STP"] == []  # nothing yet
            assert "EXIT_FILLS_NOT_APPLIED" in open_kinds(run)
            assert run.broker.exposure_halt and "missing its stop" in run.broker.exposure_halt
            late.release()
            run.cycles(2)
            journal = core_events(run, ref)
            assert journal.index("EXIT_FILLS_NOT_APPLIED") < journal.index("FILL", journal.index(
                "EXIT_FILLS_NOT_APPLIED")) < journal.index("PROTECTIVE_STOP_REPLACE_SUBMIT")
            assert_floor(run, ref, qty - part, other, other_before)
            assert len(sells(run)) == 1
            assert run.broker_position() == qty - part + other_qty
            return
        run.tws.fill(sale.order_id, part, run.tws.bid)
        run.cycle()
        assert idea_of(run, ref)[0] == qty - part
        assert [p for p in protective(run, ref) if p[0] == "STP"] == []  # nothing beside it
        if rest == "cancelled-restart":
            run.restart()
        if rest == "filled":
            run.tws.fill(sale.order_id, qty - part, run.tws.bid)
            run.cycles(3)
            assert idea_of(run, ref)[0] == 0 and protective(run, ref) == []
            assert TARGET_NOT_REPLACED not in open_kinds(run)
        else:
            run.cycles(3)  # past the sale's ten-second life: cancelled, confirmed, the stop again
            assert run.tws.orders[sale.order_id].status == "Cancelled"
            assert_floor(run, ref, qty - part, other, other_before)
        assert len(sells(run)) == 1  # one sale, never a second
        assert run.broker_position() == idea_of(run, ref)[0] + other_qty  # never oversold
        assert protective(run, other) == other_before


@pytest.mark.parametrize("timings", TIMINGS)
def test_a_close_whose_cancel_is_unconfirmed_halts_until_the_broker_confirms_it(tmp_path, timings):
    """THE CLOSE'S OUTCOME UNCERTAIN (DECIDED 91: "halt new exposure while the stop or close
    outcome is uncertain"): the closing sale fills in part, and at its ten-second life its cancel
    is NOT confirmed (the broker does not answer the cancel: the rest may still sell). The core
    opens EXIT_CANCEL_UNCONFIRMED and places nothing beside it; NEW EXPOSURE IS HALTED although the
    rest is still listed working. Once the broker cancels the rest and the cancel is confirmed, the
    floor gives the stop back for the remainder and the halt lifts by itself."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second=True)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        sale = RestingSale(run)
        close_cycle(run, timings)
        part = qty // 2
        run.tws.fill(sale.order_id, part, run.tws.bid)
        run.cycle()
        cancel, ignored = run.tws.on["CANCEL_ORDER"], []

        def unanswered(s, conn, req):
            if req.orderId == sale.order_id:
                ignored.append(req.orderId)  # the broker does not act on it, nor answer
                return None
            return cancel(s, conn, req)

        run.tws.on["CANCEL_ORDER"] = unanswered
        run.cycles(3)  # past the sale's life: its cancel asked, never confirmed
        assert ignored and run.tws.orders[sale.order_id].working
        assert "EXIT_CANCEL_UNCONFIRMED" in open_kinds(run)
        assert [p for p in protective(run, ref) if p[0] == "STP"] == []  # nothing beside it
        assert run.broker.exposure_halt and "EXIT_CANCEL_UNCONFIRMED" in run.broker.exposure_halt
        run.tws.on["CANCEL_ORDER"] = cancel  # the broker answers the next cancel
        run.cycles(3)
        assert run.tws.orders[sale.order_id].status == "Cancelled"
        assert "EXIT_CANCEL_UNCONFIRMED" not in open_kinds(run)
        assert_floor(run, ref, qty - part, other, other_before)
        assert events(run, RP.EXPOSURE_LIFTED)
        assert len(sells(run)) == 1


# ================================================================== 4. a fill during a cancel
@pytest.mark.parametrize("timings", TIMINGS)
@pytest.mark.parametrize("which", ["target", "stop", "stop-restart"])
@SECOND
def test_an_exit_that_fills_while_its_cancel_is_in_flight(tmp_path, timings, which, second):
    """THE OWNER'S THIRD CASE: the close's netting cancels the target, then the stop; one of them
    FILLS at the broker just before its cancel arrives (the cancel is then refused: not
    cancellable). The closing sale is NOT sent for shares already sold; the sibling exit is secured
    (cancelled, confirmed); the idea is flat; the ledger and the broker agree. With a restart after
    it: the same, nothing sent."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        other_qty = idea_of(run, other)[0] if other else 0
        victim = next(p for p in protective(run, ref)
                      if p[0] == ("LMT" if which == "target" else "STP"))
        assert victim[1] == qty  # the exit that fills sells every share the idea holds
        cancel, fired = run.tws.on["CANCEL_ORDER"], []

        def fills_first(s, conn, req):
            if req.orderId == victim[3] and not fired:
                fired.append(req.orderId)
                s.fill(victim[3], victim[1], victim[2])  # it fills, then the cancel arrives
            return cancel(s, conn, req)

        run.tws.on["CANCEL_ORDER"] = fills_first
        d = close_cycle(run, timings)
        run.cycles(2)
        if which == "stop-restart":
            run.restart()
            run.cycles(2)
        assert fired and d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert sells(run) == []  # no sale for shares already sold
        assert idea_of(run, ref)[0] == 0 and protective(run, ref) == []  # flat; sibling secured
        assert run.broker_position() == other_qty
        assert sum(q for q, _, _ in run.ideas().values()) == run.broker_position()
        assert protective(run, other) == other_before
        assert run.service.coordinator.reconcile(run.clock()).clean
        assert run.broker.halted() is None and run.broker.exposure_halt is None


# ================================================================== 5. an ambiguous submission
@pytest.mark.parametrize("timings", TIMINGS)
@pytest.mark.parametrize("fate", ["filled", "working", "dead", "no trace", "working-restart",
                                  "no trace-restart"])
def test_an_ambiguous_close_is_resolved_before_any_other_sale(tmp_path, timings, fate):
    """THE OWNER'S POINT 3, the close of an idea with a target while another idea is held: the
    closing sale's acknowledgement is lost. What resolves it: the core looks it up at once and then
    every cycle in the broker's open orders, executions and completed orders, by the order's
    reference; an exit of unknown outcome is never resent, and no stop is placed beside it. Then
    the right one of: FILLED (flat, nothing more sent); WORKING (adopted as an exit in flight,
    nothing beside it; at its ten-second life it is cancelled, confirmed, and the floor gives the
    stop back); DEAD (the completed orders show it rejected: resolved first, then the floor gives
    the stop back); NO TRACE (it stays unknown, EXIT_OUTCOME_UNKNOWN open for the operator, nothing
    placed beside it, and NEW EXPOSURE IS HALTED with its alert while no stop of the idea is
    confirmed). With a restart while it works or while it is unknown: the same, nothing sent twice."""
    with portfolio_run(tmp_path, timings) as run:
        ref, other = held(run, "target", second=True)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        base = fate.replace("-restart", "")
        lost = LostAck(run, base)
        d = close_cycle(run, timings)
        assert lost.order_id is not None and d["action"] == "CLOSE", d
        assert len(sells(run)) == 1  # the one ambiguous sale
        stops_now = [p for p in protective(run, ref) if p[0] == "STP"]
        if base == "dead":  # resolved first (the broker's completed orders), then the stop
            journal = core_events(run, ref)
            assert journal.index("ADOPTED_FROM_BROKER") < journal.index(
                "PROTECTIVE_STOP_REPLACE_SUBMIT")
        else:
            assert stops_now == []  # nothing restored while it may still sell
        if base == "no trace":
            assert run.broker.exposure_halt and "missing its stop" in run.broker.exposure_halt
        if fate.endswith("-restart"):
            run.restart()
        if base == "filled":
            run.tws.fill(lost.order_id, run.tws.orders[lost.order_id].order.totalQuantity,
                         run.tws.bid)
        run.cycles(4)
        assert len(sells(run)) == 1  # never a second sale
        assert protective(run, other) == other_before  # the other idea untouched
        if base == "filled":
            assert idea_of(run, ref)[0] == 0 and protective(run, ref) == []
        elif base == "no trace":
            assert idea_of(run, ref)[0] == qty and protective(run, ref) == []
            assert "EXIT_OUTCOME_UNKNOWN" in open_kinds(run)
            assert run.broker.exposure_halt and "missing its stop" in run.broker.exposure_halt
            assert f"holds {qty}: missing its stop" in alerts(run)[RP.EXPOSURE_ALERT]
        else:
            assert_floor(run, ref, qty, other, other_before)


# ================================================================== 6. a sale by hand, and the count
def test_a_sale_by_hand_after_a_refused_close_is_never_counted_and_the_count_says_why(tmp_path):
    """The runbook's answer to a refused close: the owner sells by hand in TWS (here: he cancels
    the bot's stop that the floor gave back, then sells every share with an order of TWS itself).
    Nothing in paper mode settles the ledger after that, so the ledger still holds the idea while
    the broker holds nothing: the reconciliation disagrees, the halt of new exposure holds (the
    ledger's idea has no stop), and THE COUNT never counts that idea as a completed round trip nor
    shows it as simply open: it says the ledger holds it and the broker does not, also after a
    restart (``scripts/paper_portfolio_count.py`` prints it)."""
    from _ibkr_fake_tws_orders import FakeOrder
    from ibapi.protobuf.Order_pb2 import Order as OrderProto

    from tradingbot.runtime.portfolio import count_round_trips, render_count

    with portfolio_run(tmp_path, "tests") as run:
        ref, _ = held(run, "target", False)
        check = run.session.pre_send_check
        run.session.pre_send_check = lambda p, kind: (
            "INVENTED_REFUSAL" if p.action == "SELL" and p.order_type == "LMT" and not p.parent_id
            else check(p, kind))
        close_cycle(run, "tests")
        run.session.pre_send_check = check
        run.cycles(2)
        qty = idea_of(run, ref)[0]
        stop = the_stop(run, ref)
        tws = run.tws
        tws._set(tws.orders[stop[3]], "Cancelled")  # the owner cancels the bot's stop in TWS ...
        tws.push(tws._status(tws.orders[stop[3]]))
        oid = max(tws.orders) + 1000  # ... and sells every share with an order of TWS itself
        tws.orders[oid] = FakeOrder(
            order_id=oid, client_id=0, perm_id=next(tws._perm),
            contract=tws.orders[stop[3]].contract,
            order=OrderProto(action="SELL", totalQuantity=str(qty), orderType="LMT",
                             lmtPrice=tws.bid, tif="DAY"),
            transmit_present=True, held=False, status="Submitted")
        tws.fill(oid, qty, tws.bid)
        run.cycles(3)
        for restarted in (False, True):
            if restarted:
                run.restart()
                run.cycles(3)
            assert run.broker_position() == 0 and idea_of(run, ref)[0] == qty
            assert not run.service.coordinator.reconcile(run.clock()).clean
            assert run.broker.exposure_halt and "missing its stop" in run.broker.exposure_halt
            report = count_round_trips(run.root / "state")
            assert report["completed"] == 0 and report["disagreeing"] == 1
            (row,) = report["ideas"]
            assert row["disagrees"] and not row["completed"]
            text = render_count(report)
            assert "NOT COUNTED: 1 idea(s) the ledger still holds while the broker does not" in text
            assert "held by the ledger, not by the broker: not counted" in text
            assert "; open;" not in text
