"""THE END-TO-END TEST of the runtime-to-paper connection (DECIDED 71 / 72; the brief's completion
criterion), offline, on a FAKE SDK session (``tests/r2p_harness.py``): from invented instructions at
the replay source, through the runtime's own assembly in mode "paper", to the paper binding and the
fake broker, and back. Requires the real ``ibapi``. No socket, no private file, invented data only.

1. the entry the gateway approved arrives exactly as approved (one share of SPY, a limit);
2. protection is confirmed from the broker's own echo; without it the position is unprotected;
3. a publisher stop change (a second post) amends the condition's level at the broker, by echo;
4. a restart while the exits work loses nothing and sends nothing twice;
5. the exit both ways (a publisher close; the index-fired stop released at the broker): the sibling
   exit is gone before the run ends and nothing sells beyond the share;
6. the ledger and the broker reconciled flat; the submission journal within its cap;
and the late cases: an instruction older than 90 s is retained and not acted on; an explicit entry
price is held.
"""
from __future__ import annotations

import json
import os
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws_spx import SPX_CON_ID, SPY_CON_ID
from r2p_harness import (
    CLOSE_TEXT,
    ENTRY_TEXT,
    EXPERIMENT,
    EXPLICIT_TEXT,
    STOP_MOVE_TEXT,
    PaperRun,
)

from tradingbot.ibkr_orders import caps as C
from tradingbot.runtime import paper as P

CAP = C.PAPER_RUNTIME_1.max_submissions


def opened(run: PaperRun) -> str:
    """The first cycle, the entry post, the cycle that decides it, two more cycles."""
    run.cycle()
    run.advance(1)
    run.post(ENTRY_TEXT)
    run.cycle()
    run.cycles(2)
    (d,) = run.decisions()
    assert d["status"] == "EXECUTED", run.explain()  # the whole decision, never cut
    return d["order_ref"]


def sold(run: PaperRun) -> Decimal:
    return sum((Decimal(ex.shares) for _, ex in run.tws.execs if ex.side == "SLD"), Decimal(0))


def working_at_the_fake(run: PaperRun) -> list[int]:
    return sorted(o for o, fo in run.tws.orders.items() if fo.working)


def assert_flat_and_reconciled(run: PaperRun) -> None:
    assert run.ledger() == [0] and run.broker_position() == 0
    assert working_at_the_fake(run) == [] and run.working() == []
    rec = run.service.last_reconciliation
    assert rec is not None and rec.clean and not rec.discrepancies, rec
    assert sold(run) == 1  # nothing sold beyond the one share
    assert run.submissions() <= CAP


# ================================================================== the lifecycle, a publisher close


def test_entry_stop_change_restart_and_publisher_close(tmp_path):
    with PaperRun(tmp_path) as run:
        ref = opened(run)
        # 1. the entry as approved: ONE share of SPY, a limit at the plan's entry limit
        plan = next(i for i in run.service.coordinator.store.intents() if i.plan)
        entry, stop, target = run.frames()
        assert (entry["action"], entry["quantity"], entry["type"], entry["contract"]) == (
            "BUY", "1", "LMT", f"SPY STK conId {SPY_CON_ID}")
        assert Decimal(str(entry["limit"])) == Decimal(plan_value(plan, "entry_limit"))
        for frame, is_more, level in ((stop, False, 6650.0), (target, True, 6950.0)):
            assert frame["conditions"] == [{"type": 1, "index_con_id": SPX_CON_ID,
                                            "exchange": "CBOE", "is_more": is_more,
                                            "level": level, "trigger_method": 2}]
            assert frame["oca_group"] == f"{EXPERIMENT}:{ref}.OCA" and frame["oca_type"] == 1
        # 2. protection confirmed from the broker's echo; the position equals the fills
        assert run.protection() == ["CONFIRMED"]
        assert run.working() == [(f"{ref}.STP", "PreSubmitted", "BELOW 6650"),
                                 (f"{ref}.TGT", "PreSubmitted", "ABOVE 6950")]
        assert run.ledger() == [1] and run.broker_position() == 1
        assert run.broker.echo_problems(stop["order_id"]) == ()
        assert run.broker.echo_problems(target["order_id"]) == ()

        # 3. the publisher moves the stop: the condition's level is amended, confirmed by echo
        run.post(STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.decisions()[-1]["status"] == "EXECUTED"
        assert "PROTECTION_CONFIRMED" in run.decisions()[-1]["reasons"]
        amended = run.frames()[-1]
        assert len(run.frames()) == 4 and amended["order_id"] == stop["order_id"]
        assert amended["conditions"][0]["level"] == 6700.0
        assert {k: v for k, v in amended.items() if k not in ("conditions", "transmit")} == {
            k: v for k, v in stop.items() if k not in ("conditions", "transmit")}
        assert run.working()[0] == (f"{ref}.STP", "PreSubmitted", "BELOW 6700")
        assert run.protection() == ["CONFIRMED"] and run.submissions() == 4

        # 4. a restart while the exits work: nothing lost, nothing sent twice
        frames = run.frames()
        journal = [(e["order_id"], e["kind"]) for e in run.session._counter.entries]
        run.restart()
        run.cycles(3)
        assert run.frames() == frames and run.tws.count("CANCEL_ORDER") == 0
        assert [(e["order_id"], e["kind"]) for e in run.session._counter.entries] == journal
        assert run.submissions() == 4
        assert run.protection() == ["CONFIRMED"]
        assert run.working() == [(f"{ref}.STP", "PreSubmitted", "BELOW 6700"),
                                 (f"{ref}.TGT", "PreSubmitted", "ABOVE 6950")]
        assert run.open_exceptions() == []

        # 5a. the publisher closes: both exits cancelled, a SELL limit at the bid, filled
        run.post(CLOSE_TEXT)
        run.cycle()
        run.cycles(2)
        close = run.decisions()[-1]
        assert (close["action"], close["status"]) == ("CLOSE", "EXECUTED"), close
        assert run.tws.count("CANCEL_ORDER") == 2
        last = run.frames()[-1]
        assert (last["action"], last["quantity"], last["type"], last["limit"]) == (
            "SELL", "1", "LMT", 680.1)
        for oid in (stop["order_id"], target["order_id"]):
            assert run.tws.orders[oid].status == "Cancelled"  # the siblings are gone
        # 6. flat, reconciled, within the cap
        assert_flat_and_reconciled(run)
        assert run.submissions() == 5

        # one opening per journal (the binding's own rule, not the cap): a second opening is
        # refused with its own code, never sent
        run.post(ENTRY_TEXT)
        run.cycle()
        assert run.decisions()[-1]["status"] == "REJECTED"
        assert any(e.event == "SUBMIT_ERROR" and e.detail["error"].startswith(
            "ONE_OPENING_PER_JOURNAL") for e in run.service.coordinator.store.journal())
        assert len(run.frames()) == 5 and run.submissions() == 5


def plan_value(intent, key):
    import json
    return json.loads(intent.plan)[key]


@pytest.mark.parametrize("stall", ["past the deadline", "just inside it"])
def test_an_opening_stalled_after_its_last_read_meets_its_send_deadline(tmp_path, stall):
    """Correction round 2, section E. In the lead's whole suite on a heavily loaded machine one
    opening was REJECTED with BROKER_REJECTED. Reproduced by stalling an opening step by step:
    a stall after the decision's last read of the execution quote (the core's own entry check)
    longer than the slack to the opening's send deadline (the earliest of its observations plus
    its limit; the execution quote's older side plus its limit, here) makes the binding refuse
    the opening: nothing sent, nothing counted, the decision the suite saw. The product is right;
    the openings of these tests are now pinned (``PaperRun``), and this test keeps the rejection,
    the stall made explicit: the pinned clock moved just past the deadline (or just inside it)."""
    from datetime import timedelta

    import _clock
    with PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        quote, reads, deadlines = run.broker.quote, [], []

        def then_stall(contract):
            out = quote(contract)
            reads.append(out)
            if len(reads) == 2:  # the core's own entry check: the decision's last read
                deadline, why = run.broker.entry_deadline()
                deadlines.append(why)
                _clock.set_now(deadline + timedelta(seconds=0.1 if stall == "past the deadline"
                                                    else -0.1))
            return out

        run.broker.quote = then_stall
        run.cycle()
        run.cycles(2)
        (d,) = run.decisions()
        assert deadlines and deadlines[0] != "", deadlines
        if stall == "past the deadline":
            assert d["status"] == "REJECTED", run.explain()
            assert d["reasons"][-3:] == ["BROKER_REJECTED", "PROTECTION_NOT_REQUIRED",
                                         "SUBMIT_ERROR"], run.explain()
            (error,) = [e.detail["error"] for e in run.service.coordinator.store.journal()
                        if e.event == "SUBMIT_ERROR"]
            assert error.startswith("ENTRY_SEND_DEADLINE_PASSED") and "nothing was sent" in error
            assert run.frames() == [] and run.submissions() == 0
        else:
            assert d["status"] == "EXECUTED", run.explain()
            assert len(run.frames()) == 3 and run.protection() == ["CONFIRMED"]


# ================================================================== the index-fired stop


@pytest.mark.parametrize("prints", ["one print", "background prints"])
def test_the_index_fired_stop_released_at_the_broker(tmp_path, prints):
    """The fake judges a condition only at an index print (``set_index``); the adapter's
    ``ticker`` prints in the background, as the real index prints about every second."""
    from _ibkr_fake_tws_spx import ticker
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = run.frames()[1:]
        assert run.tws.orders[stop["order_id"]].status == "PreSubmitted"  # nothing printed yet
        if prints == "one print":
            run.tws.set_index(6649.0)  # the index's last at or below the stop: released
        else:  # prints falling 10 points every 50 ms from 6800.25: below 6650 within a second
            thread = ticker(run.tws, every=0.05, step=-10.0, seconds=3.0)
            thread.join()
            assert run.tws.index_last <= 6650
        run.cycles(3)
        assert run.tws.orders[stop["order_id"]].status == "Filled"
        assert run.tws.orders[target["order_id"]].status == "Cancelled"  # the broker's group
        assert_flat_and_reconciled(run)
        assert run.submissions() == 3 and run.open_exceptions() == []


# ================================================================== without the echo: unprotected


@pytest.mark.parametrize(("what", "edit"), [
    ("the level", lambda o: setattr(o.conditions[0], "price", o.conditions[0].price - 50)),
    ("the direction", lambda o: setattr(o.conditions[0], "isMore", not o.conditions[0].isMore)),
    ("the index", lambda o: setattr(o.conditions[0], "conId", SPX_CON_ID + 10)),
    ("the group", lambda o: setattr(o, "ocaGroup", "another")),
    ("the group type", lambda o: setattr(o, "ocaType", 2)),
    ("no direction", lambda o: o.conditions[0].ClearField("isMore")),
    ("no condition", lambda o: o.ClearField("conditions")),
    # the adapter's stricter comparison (correction round 1): the order's side, type, quantity
    # and parent, and the overnight flag (never sent: the SDK's False)
    ("the side", lambda o: setattr(o, "action", "BUY")),
    ("the order type", lambda o: setattr(o, "orderType", "LMT")),
    ("the quantity", lambda o: setattr(o, "totalQuantity", "2")),
    ("no parent", lambda o: o.ClearField("parentId")),
    ("the overnight flag", lambda o: setattr(o, "conditionsIncludeOvernight", True)),
])
@pytest.mark.parametrize("which", ["stop", "target"])
def test_an_echo_that_differs_leaves_the_position_unprotected(tmp_path, what, edit, which):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = run.frames()[1:]
        oid = (stop if which == "stop" else target)["order_id"]
        run.tws.echo_edit = lambda i, o: edit(o) if i == oid else None
        run.cycles(2)
        assert run.protection() == ["UNPROTECTED"], what
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        assert run.broker.echo_problems(stop["order_id"]) != ()
        assert len(run.frames()) == 3  # nothing is sent because of it
        run.tws.echo_edit = None  # the broker echoes as sent again: confirmed again
        run.cycles(2)
        assert run.protection() == ["CONFIRMED"]


# ================================================================== no usable SPY quote at the guard


def market_values(run: PaperRun, order_id: int) -> list[tuple[str, str | None, bool]]:
    """What each guard evaluation (the guard's, then its re-check before the frame) valued the
    index-fired SELL ``order_id`` at, and whether it allowed it."""
    return [(v["valued_at"], v["price"], v["decision"] == "ALLOW")
            for v in run.session.market_values if v["order_id"] == order_id]


def test_the_exits_without_a_usable_quote_are_valued_at_the_entry_limit(tmp_path):
    """The adapter's value rule (correction round 1, B2): SPY's quote turns delayed between the
    gateway's decision and the guard's own read for the exits; the bracket still goes out through
    the same guarded ``place``, each exit valued at its BUY parent's limit (before the correction:
    MARKET_PRICE_UNKNOWN, nothing sent, the entry included)."""
    with PaperRun(tmp_path) as run:
        submit = run.broker.submit

        def delayed_then_submit(order, children=()):
            run.tws.spy_market_data_type = 3  # the guard's read: a delayed quote, no live bid
            return submit(order, children)

        run.broker.submit = delayed_then_submit
        opened(run)
        entry, stop, target = run.frames()
        assert (entry["action"], entry["type"], entry["limit"]) == ("BUY", "LMT", 680.12)
        assert run.session.market_quote_reads[-1]["live"] is False
        for f in (stop, target):
            assert market_values(run, f["order_id"]) == [
                ("its BUY parent's limit", "680.12", True)] * 2
        assert run.protection() == ["CONFIRMED"] and run.submissions() == 3


def test_a_stop_change_without_a_usable_quote_is_valued_at_the_entry_limit(tmp_path):
    """The amendment of the stop's level, SPY's quote delayed at the guard's read: valued at its
    parent's limit as the session sent it (``GuardContext.parent_limit``), amended and confirmed
    by echo (before the correction: refused MARKET_PRICE_UNKNOWN, MODIFY_NOT_CONFIRMED)."""
    with PaperRun(tmp_path) as run:
        opened(run)
        stop = run.frames()[1]
        modify = run.broker.modify_condition

        def delayed_then_modify(order_ref, *, trigger_price):
            run.tws.spy_market_data_type = 3
            return modify(order_ref, trigger_price=trigger_price)

        run.broker.modify_condition = delayed_then_modify
        run.post(STOP_MOVE_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.decisions()[-1]["status"] == "EXECUTED"
        amended = run.frames()[-1]
        assert amended["order_id"] == stop["order_id"]
        assert amended["conditions"][0]["level"] == 6700.0
        assert market_values(run, stop["order_id"])[-2:] == [
            ("its BUY parent's limit", "680.12", True)] * 2
        assert run.working()[0][2] == "BELOW 6700" and run.protection() == ["CONFIRMED"]


@pytest.mark.parametrize("when", ["this session", "after a restart"])
def test_an_index_exit_placed_again_without_a_quote_is_valued_at_the_entry_fill(tmp_path, when):
    """The core never places an index-fired exit again: a position protected in the REFERENCE
    series is left to a human (``ExecutionCoordinator._restore_stop`` and ``_return_cut_stop``;
    ``test_a_close_that_ends_unfilled_is_cancelled_and_reported_unprotected``). Were the binding
    asked to, a stand-alone index-fired SELL of the held share goes through the same guarded
    ``place`` and, with no usable quote, is valued at this experiment's entry fill price (its
    executions, read again at connect after a restart). With nothing held it is refused."""
    from tradingbot.execution.broker import (
        BrokerError,
        ConditionDirection,
        OrderIntent,
        OrderSide,
        OrderType,
        PriceCondition,
    )
    with PaperRun(tmp_path) as run:
        ref = opened(run)
        stop, target = run.frames()[1:]
        spy = run.broker.open_orders()[0].contract
        for oid in (stop["order_id"], target["order_id"]):  # the pair gone, the share held
            run.session.cancel(oid)
        if when == "after a restart":
            run.restart()
        run.tws.spy_market_data_type = 3
        again = OrderIntent(
            order_ref=f"{ref}.STP2", contract=spy, side=OrderSide.SELL, quantity=1,
            order_type=OrderType.MKT, reduce_only=True,
            condition=PriceCondition(contract=run.broker.index_contract,
                                     direction=ConditionDirection.BELOW,
                                     trigger_price=Decimal(6650)))
        (ack,) = run.broker.submit(again, [])
        assert ack.order_ref == f"{ref}.STP2"
        frame = run.frames()[-1]
        assert (frame["action"], frame["type"], frame["parent_id"], frame["oca_group"]) == (
            "SELL", "MKT", 0, None)
        assert frame["conditions"][0]["level"] == 6650.0 and run.submissions() == 4
        assert market_values(run, frame["order_id"]) == [
            ("this experiment's entry fill price", "680.12", True)] * 2
        # released by the index: the share sold, then nothing held: refused, nothing sent
        run.tws.set_index(6649.0)
        assert run.tws.orders[frame["order_id"]].status == "Filled"
        with pytest.raises(BrokerError):
            run.broker.submit(again.model_copy(update={"order_ref": f"{ref}.STP3"}), [])
        assert len(run.frames()) == 4 and run.submissions() == 4


def test_a_restart_without_the_record_of_what_was_sent_is_unprotected(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        (run.config.paths.state_dir / P.SENT_RECORD).unlink()
        run.restart()
        run.cycles(2)
        assert run.protection() == ["UNPROTECTED"] and len(run.frames()) == 3


# ================================================================== quotes: not live, no decision


@pytest.mark.parametrize(("knob", "value", "status", "reason"), [
    ("index_market_data_type", 3, "HOLD", "ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE"),
    ("index_timestamp", False, "HOLD", "ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE"),
    ("index_timestamp_age", 6, "HOLD", "ENTRY_ANCHOR_REFERENCE_LAST_STALE"),
    ("spy_market_data_type", 3, "BLOCK", "QUOTE_UNAVAILABLE"),
])
def test_no_live_quote_no_decision(tmp_path, knob, value, status, reason):
    with PaperRun(tmp_path) as run:
        setattr(run.tws, knob, value)
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        (d,) = run.decisions()
        assert d["status"] == status and reason in d["reasons"], d
        assert run.frames() == [] and run.submissions() == 0


# ================================================================== the late cases


def test_an_instruction_older_than_90_seconds_is_retained_and_not_acted_on(tmp_path):
    with PaperRun(tmp_path) as run:
        run.cycle()
        run.cycles(24)  # past the service's first start, so the age rule is what decides
        run.post(ENTRY_TEXT, age=90.5)
        run.cycle()
        (d,) = run.decisions()
        assert (d["action"], d["status"], d["reasons"]) == ("OPEN", "BLOCK",
                                                            ["SOURCE_STALE_OR_FUTURE"])
        kinds = {e["kind"] for e in run.service.store.exceptions(open_only=True)}
        assert kinds == {"SIGNAL_BLOCK"} and run.frames() == []


def test_a_late_publisher_close_today(tmp_path):
    """What the product does TODAY with a close older than 90 s (the owner's later ruling is not
    built here): blocked, the publisher's idea recorded as closed, the position kept with its
    broker-held protection."""
    with PaperRun(tmp_path) as run:
        opened(run)
        run.cycles(18)
        run.post(CLOSE_TEXT, age=90.5)
        run.cycle()
        assert run.decisions()[-1]["status"] == "BLOCK"
        assert "SOURCE_STALE_OR_FUTURE" in run.decisions()[-1]["reasons"]
        (idea,) = run.service.store.load_context().ideas.values()
        assert idea.closed_at is not None
        assert run.ledger() == [1] and run.protection() == ["CONFIRMED"]
        assert len(run.frames()) == 3


def test_an_explicit_entry_price_is_held(tmp_path):
    with PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        run.post(EXPLICIT_TEXT)
        run.cycle()
        (d,) = run.decisions()
        assert d["status"] == "HOLD" and d["mapping_reason"] == "MAPPING_EXPLICIT_ENTRY_HELD"
        assert run.frames() == []


# ================================================================== the bounded exit mode, observed


def test_a_close_that_ends_unfilled_is_cancelled_and_reported_unprotected(tmp_path):
    """The bounded exit mode of the paper experiments, unchanged: a close still working after
    ``EXIT_VALIDITY_SECONDS`` is cancelled with broker confirmation; with a target in the idea no
    protection is placed again (PROTECTIVE_STOP_NOT_REPLACED) and the share is reported
    unprotected for a human. Nothing is resent."""
    with PaperRun(tmp_path, autofill=False) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.tws.fill(min(run.tws.orders), 1, run.tws.ask)
        run.cycles(2)
        assert run.protection() == ["CONFIRMED"]
        run.post(CLOSE_TEXT)
        run.cycle()
        run.cycles(3)
        events = [e for e, _ in run.journal()]
        assert "EXIT_UNFILLED_CANCELLED" in events and "PROTECTIVE_STOP_NOT_REPLACED" in events
        assert run.protection() == ["UNPROTECTED"] and run.ledger() == [1]
        assert len(run.frames()) == 4 and run.submissions() == 4


def test_a_stop_change_after_a_restart_is_refused_and_the_old_protection_stands(tmp_path):
    """The order session amends only an order it placed itself
    (``PaperOrderSession.modify_condition``); after a restart nothing is sent and the protection
    at the old level stands (reported MODIFY_NOT_CONFIRMED)."""
    with PaperRun(tmp_path) as run:
        opened(run)
        run.restart()
        run.cycles(1)
        run.post(STOP_MOVE_TEXT)
        run.cycle()
        assert run.decisions()[-1]["status"] == "REJECTED"
        assert "MODIFY_NOT_CONFIRMED" in run.open_exceptions()
        assert len(run.frames()) == 3 and run.protection() == ["CONFIRMED"]
        assert run.working()[0][2] == "BELOW 6650"


# ================================================================== constants that must agree


def test_the_exit_mode_and_the_stage_plans_agree_with_the_order_module():
    from tradingbot.ibkr_orders import experiment as X
    assert P.EXIT_VALIDITY_SECONDS == X.CLOSE_WAIT_SECONDS
    assert C.PAPER_RUNTIME_1.name not in X.PLANS  # the stage scripts refuse it
    assert P.EXPERIMENT_NAME == C.PAPER_RUNTIME_1.name


def test_an_exit_the_guard_would_refuse_never_removes_the_index_exits(tmp_path):
    """The exit dry check, for the index-fired pair: when the closing limit would be refused (here
    the broker's liquid hours end inside the check's margin), neither exit is cancelled and the
    share stays protected at the broker; the close is refused (EXIT_NOT_NETTED)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    with PaperRun(tmp_path) as run:
        opened(run)
        et = (run.clock() + timedelta(minutes=1)).astimezone(ZoneInfo("US/Eastern"))
        run.tws.liquid_hours = f"{et:%Y%m%d}:0000-{et:%Y%m%d}:{et:%H%M}"  # ends within 60 s
        run.restart()  # the session reads the contract's hours when it connects
        run.cycles(1)
        assert run.protection() == ["CONFIRMED"]
        run.post(CLOSE_TEXT)
        run.cycle()
        close = run.decisions()[-1]
        assert close["action"] == "CLOSE" and close["status"] != "EXECUTED", close
        assert "EXIT_NOT_NETTED" in close["reasons"]
        assert run.tws.count("CANCEL_ORDER") == 0 and len(run.frames()) == 3
        assert run.working()[0][2] == "BELOW 6650" and run.ledger() == [1]


# ================================================================== the record of what was sent


def test_a_record_that_cannot_be_written_never_masks_an_unknown_outcome(tmp_path):
    """Correction round 1, the review's (d): the durable record's write failing (here: its
    folder gone) is journaled; the bracket's own outcome (no acknowledgement: AckLost) is what
    the core sees, never the write's OSError."""
    with PaperRun(tmp_path, autofill=False) as run:
        run.broker._record_path = tmp_path / "gone" / P.SENT_RECORD
        run.tws.ack_lost = True  # accepted, never acknowledged
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        report = run.cycle()
        assert report.faults == []  # the cycle went on: no OSError escaped
        # the core saw the bracket's own outcome (AckLost), then settled it by its lookup
        assert "ACK_LOST" in [e for e, _ in run.journal()]
        events = [e["detail"]["detail"] for e in run.service.store.events()
                  if e["event"] == "PAPER_SENT_RECORD_NOT_WRITTEN"]
        assert events and "FileNotFoundError" in events[0]


def record_alerts(run: PaperRun) -> list[dict]:
    return [a for a in run.service.store.alerts(open_only=True) if a["key"] == "PAPER:RECORD"]


def test_a_record_left_unwritten_alerts_until_it_is_written(tmp_path):
    """The review of 9b41e1f (section 4, C4): PAPER_SENT_RECORD_NOT_WRITTEN was only an event,
    yet the exits it lacks would be reported unprotected and not secured after a restart. It now
    alerts (PAPER:RECORD), once, and the binding writes the record again (at its looks, every
    ENTRY_RETRY_SECONDS); once written, the alert resolves."""
    import time
    with PaperRun(tmp_path) as run:
        gone = tmp_path / "gone"
        run.broker._record_path = gone / P.SENT_RECORD  # its folder does not exist
        opened(run)
        (alert,) = record_alerts(run)
        assert alert["kind"] == "PAPER_SENT_RECORD_NOT_WRITTEN"
        assert "FileNotFoundError" in alert["detail"] and "do not restart" in alert["detail"]
        assert [k for k, _, _ in run.notifier.sent].count("PAPER_SENT_RECORD_NOT_WRITTEN") == 1
        failures = [e for e in run.service.store.events()
                    if e["event"] == "PAPER_SENT_RECORD_NOT_WRITTEN"]
        assert len(failures) == 1  # the same failure again is journaled once
        gone.mkdir()
        run.broker._record_retry_at = time.monotonic()  # its next look is due now
        run.cycles(1)
        assert len(json.loads((gone / P.SENT_RECORD).read_text())) == 2  # the two exits
        assert record_alerts(run) == [] and run.service.store.get("paper_record_unwritten") is None
        assert any(e["event"] == "PAPER_SENT_RECORD_WRITTEN" for e in run.service.store.events())


def test_a_record_left_unwritten_before_a_restart_stays_alerted_until_nothing_works(tmp_path):
    """C4 across a restart: the new process cannot fill an earlier process's gap (it never sent
    those orders), so the alert stays open (the exits are reported unprotected, fail closed) until
    no order of the experiment works at the broker."""
    with PaperRun(tmp_path) as run:
        run.broker._record_path = tmp_path / "gone" / P.SENT_RECORD
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        run.restart()
        run.cycles(1)
        assert len(record_alerts(run)) == 1 and run.protection() == ["UNPROTECTED"]
        for oid in (stop, target):  # the owner cancels both exits in TWS
            run.tws.set_status(oid, "Cancelled")
        run.cycles(1)
        assert record_alerts(run) == []
        assert any(e["event"] == "PAPER_SENT_RECORD_NO_LONGER_NEEDED"
                   for e in run.service.store.events())


def test_the_record_of_what_was_sent_is_written_durably(tmp_path, monkeypatch):
    """Correction round 1, the review's (d): the record (and the HALT marker and the entry
    deadlines) are written to a temporary file, fsync'd, renamed, and the folder fsync'd."""
    from tradingbot.ibkr_orders import runtime_binding as RB
    written, synced = [], []
    real_write, real_fsync = RB._write_durably, os.fsync
    monkeypatch.setattr(RB, "_write_durably", lambda p, t: (written.append(p.name),
                                                             real_write(p, t))[1])
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    with PaperRun(tmp_path) as run:
        opened(run)
        assert P.SENT_RECORD in written
        record = run.config.paths.state_dir / P.SENT_RECORD
        assert len(json.loads(record.read_text())) == 2  # the two exits
        assert not record.with_name(record.name + ".tmp").exists()
    synced.clear()
    RB._write_durably(tmp_path / "x.json", "{}")
    assert len(synced) == 2  # the file, then its folder


def test_an_amendment_without_any_echo_never_confirms_the_old_level(tmp_path):
    """Correction round 1, the review's section 3 and (d): an amendment of the stop's level whose
    acknowledgement is lost (the broker applied it, no echo came). What the session sent is the
    NEW level from the frame on, so the old echo differs: unprotected, never CONFIRMED at the old
    level; the broker's next echo (a read) confirms the level it holds."""
    with PaperRun(tmp_path) as run:
        opened(run)
        stop = run.frames()[1]["order_id"]
        seen = []
        modify = run.broker.modify_condition

        def lost(order_ref, *, trigger_price):
            run.tws.ack_lost = True  # the broker applies the amendment and answers nothing
            try:
                return modify(order_ref, trigger_price=trigger_price)
            finally:
                seen.append(run.broker.echo_problems(stop))
                run.tws.ack_lost = False

        run.broker.modify_condition = lost
        run.post(STOP_MOVE_TEXT)
        run.cycle()
        (problems,) = seen
        assert problems == (f"order {stop}: condition 0 level: sent 6700, echoed 6650.0",)
        assert run.session.sent_and_echo(stop)[0].conditions[0].price == 6700
        run.cycles(2)  # the reads bring the broker's echo of what it holds
        assert run.working()[0][2] == "BELOW 6700" and run.protection() == ["CONFIRMED"]
