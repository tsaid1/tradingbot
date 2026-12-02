"""paper-test-3's stages on the fake transport (``tests/_ibkr_fake_tws_spx.py``), through the real
SDK EClient/EReader/Decoder: each pass, each halt, the fallback close, THE HAZARD in every ordering,
the echo comparison, the submission count at its limit, a restart between stages, every stage
refusing to run twice, abort. No socket is opened. Invented data only."""
from __future__ import annotations

import re
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("ibapi")

import _clock
import ibapi.client
from _ibkr_fake_tws_orders import TERMINAL, FakeOrder, all_day_hours
from _ibkr_fake_tws_spx import SPX_CON_ID, SPY_CON_ID, FakeSpxTws, ticker
from _ibkr_paper_testing import OfflineTestSession
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from test_ibkr_paper_experiment import run
from test_ibkr_paper_orders_pure import write_cfg

from tradingbot.ibkr import errors as E
from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import paper_test_3 as P3
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import CounterError, init_journal
from tradingbot.ibkr_orders.guard import RefusalReason
from tradingbot.ibkr_orders.records import (
    OrderModeViolation,
    OrderNotWorking,
    OrderOutcomeUnknown,
    OrderRefused,
    OrderSpec,
)

S0, S1, S2, S3, S4 = X.PAPER_TEST_3_STAGES
MIDDAY = datetime(2026, 11, 11, 17, 0, tzinfo=UTC)  # 12:00 New York (EST), invented
D = Decimal


@pytest.fixture
def tws(monkeypatch):
    import socket

    def no_network(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    _clock.install()
    monkeypatch.setattr(_clock.ShiftedDatetime, "offset", _clock.ShiftedDatetime.offset)
    _clock.set_now(MIDDAY)
    server = FakeSpxTws()
    server.server_version = 226
    server.liquid_hours = all_day_hours(MIDDAY)
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    monkeypatch.setattr(X, "PaperOrderSession", OfflineTestSession)
    for name, value in (("READ_BACK_WAIT_SECONDS", 0.1), ("POLL_SECONDS", 0.05),
                        ("FILL_TIMEOUT_SECONDS", 2.0), ("PROTECTION_SETTLE_SECONDS", 3.0),
                        ("POSITION_SETTLE_SECONDS", 1.0), ("RECONCILE_SETTLE_SECONDS", 2.0),
                        ("QUOTE_RETRY_SECONDS", 1.0), ("CLOSE_WAIT_SECONDS", 0.5),
                        ("STOP_HOLD_SECONDS", 0.3)):
        monkeypatch.setattr(X, name, value)
    monkeypatch.setattr(X, "_wall_clock", lambda: MIDDAY)
    for name, value in (("TRIGGER_WAIT_SECONDS", 3.0), ("CHILD_OBSERVE_SECONDS", 0.4),
                        ("SIBLING_WAIT_SECONDS", 1.0), ("INDEX_READ_SECONDS", 2.0),
                        ("INDEX_CADENCE_SECONDS", 0.3)):
        monkeypatch.setattr(P3, name, value)
    yield server
    server.ticking = False


@pytest.fixture
def p3(tmp_path):
    root = tmp_path / "p3"
    root.mkdir()
    path = write_cfg(root, orders="paper-test-3")
    cfg = load_order_config(path)
    init_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
    return path


def through(tws, path, last):
    """Run the stages before ``last``; each must pass."""
    tws.api_settings["readOnlyApi"] = True
    assert run(S0, path)["passed"]
    tws.api_settings["readOnlyApi"] = False
    for stage in X.PAPER_TEST_3_STAGES[1:X.PAPER_TEST_3_STAGES.index(last)]:
        ev = run(stage, path)
        assert ev["passed"], (stage, ev.get("result"), ev.get("why_failed"), ev.get("error"))


def exits(tws):
    """(stop exit, target exit) of the latest bracket at the fake broker."""
    kids = [o for o in tws.orders.values() if o.order.orderType == "MKT" and o.order.parentId]
    stop = max((o for o in kids if not o.order.conditions[0].isMore), key=lambda o: o.order_id)
    target = max((o for o in kids if o.order.conditions[0].isMore), key=lambda o: o.order_id)
    return stop, target


def no_working(tws) -> bool:
    return not [o for o in tws.orders.values() if o.working]


def position(tws) -> Decimal:
    return sum((Decimal(q) for _, _, con, q in tws.positions if con == SPY_CON_ID), Decimal(0))


# --- the plan ---------------------------------------------------------------------------------------
def test_the_plan_is_13_submissions_and_stage_4_at_worst_is_9():
    plan = X.PAPER_TEST_3_PLAN
    assert plan.stages == ("stage0-refusal", "stage1-lookups", "stage2-conditional-single",
                           "stage3-conditional-bracket", "stage4-index-lifecycle")
    assert plan.submissions == (0, 0, 1, 3, 9)
    assert sum(plan.submissions) == C.PAPER_TEST_3.max_submissions == 13
    assert plan.ack_timeout == X.ACK_HALT and plan.callback_ack_required and plan.strict_stop_read
    # stage 4: bracket 3 + raise 1 + trigger 1 = 5 on a pass; the fallback adds per close attempt
    # the closing limit 1 and the protection placed again 1, two attempts
    assert 3 + 1 + 1 + (1 + 1) * P3.CLOSE_ATTEMPTS == plan.of(S4) == 9
    assert X.PLANS["paper-test-3"] is plan and "paper-test-3" in X.PLANS


def test_every_ending_literal_is_listed():
    src = Path(P3.__file__).read_text()
    found = set(re.findall(r'"((?:STAGE\d|ABORT)_[A-Z_]+)"', src))
    found -= {f"STAGE{n}_PASSED" for n in range(5)}
    assert found <= P3.ENDINGS, found - P3.ENDINGS
    assert X.ending_codes(X.PAPER_TEST_3_PLAN) == P3.ENDINGS


def test_the_script_offers_the_paper_test_3_stages():
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("ibkr_paper_experiment",
                                                  root / "scripts" / "ibkr_paper_experiment.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert set(X.PAPER_TEST_3_STAGES) <= set(mod.ALL_STAGES)


def test_each_config_runs_only_its_own_stages(tws, p3):
    with pytest.raises(X.StageRefused):
        X.run_stage("stage2-unfillable-bracket", p3)
    with pytest.raises(X.StageRefused):  # stage 1 not passed yet
        X.run_stage(S2, p3)
    assert tws.count("PLACE_ORDER") == 0


# --- stage 1 ---------------------------------------------------------------------------------------
def test_stage1_passes_on_live_spy_and_a_live_spx_last_with_its_timestamp(tws, p3):
    through(tws, p3, S1)
    ev = run(S1, p3)
    assert ev["passed"] and ev["result"] == "STAGE1_PASSED", ev.get("why_failed")
    assert ev["index_contract"]["con_id"] == SPX_CON_ID
    assert ev["index_contract"]["min_tick"] == "0.01"
    assert "read-only quote check" in ev["index_contract"]["check_by_hand"]
    assert ev["index_cadence"]["prints_seen"] == 0  # no print in this test: recorded, not judged
    assert ev["index_quote"]["usable"] and ev["index_quote"]["deciding"]["market_data_type"] == 1
    assert ev["index_quote"]["deciding"]["last_trade_time"]
    assert ev["quote"]["live"] and ev["quote"]["usable"]
    assert ev["order_frames_sent"] == 0 and tws.count("PLACE_ORDER") == 0
    assert ev["capabilities"]["C1"]["verdict"] == "SHOWN"
    assert ev["capabilities"]["C2"]["verdict"] == "NOT SHOWN"
    with pytest.raises(X.StageRefused):  # never twice
        X.run_stage(S1, p3)


@pytest.mark.parametrize(("knob", "result"), [
    ("index delayed", "STAGE1_QUOTE_NOT_USABLE"), ("no index timestamp", "STAGE1_QUOTE_NOT_USABLE"),
    ("index timestamp 10 s old", "STAGE1_QUOTE_NOT_USABLE"),
    ("spy delayed", "STAGE1_QUOTE_NOT_USABLE"), ("no index", "STAGE1_INDEX_NOT_RESOLVED"),
    ("two indexes", "STAGE1_INDEX_NOT_RESOLVED"), ("spy held", "STAGE1_NOT_FLAT")])
def test_stage1_fails_and_stays_repeatable(tws, p3, knob, result):
    through(tws, p3, S1)
    if knob == "index delayed":
        tws.index_market_data_type = 3
    elif knob == "no index timestamp":
        tws.index_timestamp = False
    elif knob == "index timestamp 10 s old":
        tws.index_timestamp_age = 10
    elif knob == "spy delayed":
        tws.spy_market_data_type = 3
    elif knob == "no index":
        tws.index_matches = 0
    elif knob == "two indexes":
        tws.index_matches = 2
    elif knob == "spy held":
        tws.positions = [("DU9990001", "SPY", SPY_CON_ID, "1")]
    ev = run(S1, p3)
    assert not ev["passed"] and ev["result"] == result, (ev.get("result"), ev.get("why_failed"))
    assert "stage 1 may run again" in ev["why_failed"] and tws.count("PLACE_ORDER") == 0
    tws.__init__()  # a fresh, healthy broker: stage 1 runs again and passes
    tws.server_version, tws.liquid_hours = 226, all_day_hours(MIDDAY)
    tws.api_settings["readOnlyApi"] = False
    assert run(S1, p3)["passed"]


# --- stage 2 ---------------------------------------------------------------------------------------
def test_stage2_passes_with_the_condition_echoed_and_the_cancel_confirmed(tws, p3):
    through(tws, p3, S2)
    ev = run(S2, p3)
    assert ev["passed"] and ev["result"] == "STAGE2_PASSED", ev.get("why_failed")
    sent = tws.placed()[0].order
    (c,) = sent.conditions
    # BELOW (isMore false): the direction whose echo TWS might omit, probed with no exposure
    assert sent.action == "BUY" and sent.orderType == "LMT" and c.isMore is False
    assert c.HasField("isMore")  # sent explicitly, even false
    assert c.conId == SPX_CON_ID and c.exchange == "CBOE" and c.triggerMethod == 2
    assert Decimal(str(c.price)) == Decimal(ev["order"]["condition"].split()[-1])
    assert ev["order"]["condition"].startswith("SPX at or below ")
    last = Decimal(ev["order"]["index_last"])
    assert last * D("0.90") - D("0.01") < Decimal(str(c.price)) <= last * D("0.90")
    assert ev["echo"]["ok"] and ev["echo"]["by_callback"]
    assert ev["echo"]["echoed"]["conditions"][0]["is_more"] is False
    assert ev["capabilities"]["C2"]["verdict"] == "SHOWN"
    assert ev["submissions_after"] == 1 and no_working(tws)
    with pytest.raises(X.StageRefused):
        X.run_stage(S2, p3)


def test_stage2_buys_a_fifth_under_the_bid_and_stage3s_parent_a_tenth(tws, p3):
    """The review's recommendation, adopted: stage 2's BUY limit is 80% of the bid, rounded down
    to the tick, through a constant of this experiment only; stage 3's parent (no condition)
    stays at the shared 90%, which paper-test-2 uses and which is unchanged."""
    from decimal import ROUND_FLOOR
    assert P3.STAGE2_LIMIT_FRACTION == D("0.80") and X.UNFILLABLE_FRACTION == D("0.90")
    tws.bid, tws.ask = 680.13, 680.15  # 80%: 544.104 -> 544.10; 90%: 612.117 -> 612.11

    def floor(x):
        return (x / D("0.01")).to_integral_value(rounding=ROUND_FLOOR) * D("0.01")

    through(tws, p3, S2)
    ev = run(S2, p3)
    assert ev["passed"], ev.get("why_failed")
    sent = tws.placed()[0].order
    assert D(str(sent.lmtPrice)) == floor(D("680.13") * D("0.80")) == D("544.10")
    assert ev["order"]["buy_limit"] == "544.10" and ev["order"]["bid"] == "680.13"
    assert ev["order"]["buy_limit_fraction_of_bid"] == "0.80"
    assert ev["capabilities"]["C2"]["proof"]["order"] == ev["order"]
    ev3 = run(S3, p3)
    assert ev3["passed"], ev3.get("why_failed")
    parent = tws.placed()[-3].order
    assert parent.action == "BUY" and not len(parent.conditions)
    assert D(str(parent.lmtPrice)) == floor(D("680.13") * D("0.90")) == D("612.11")
    assert ev3["bracket"]["buy_limit"] == "612.11"


def _edit(field):
    def edit(order_id, o: OrderProto):
        if not len(o.conditions):
            return
        if field == "missing":
            del o.conditions[:]
        elif field == "level":
            o.conditions[0].price += 0.01
        elif field == "direction":
            o.conditions[0].isMore = not o.conditions[0].isMore
        elif field == "contract":
            o.conditions[0].conId = SPY_CON_ID
        elif field == "cancel flag":
            o.conditionsCancelOrder = True
        elif field == "group" and o.ocaGroup:
            o.ocaGroup = "SOMETHING.ELSE"
        elif field == "action":
            o.action = "SELL" if o.action == "BUY" else "BUY"
        elif field == "order type":
            o.orderType = "MKT" if o.orderType == "LMT" else "LMT"
        elif field == "quantity":
            o.totalQuantity = "2"
        elif field == "overnight":
            o.conditionsIncludeOvernight = True
        elif field == "parent" and o.parentId:
            o.parentId = 0
        elif field == "flag absent":
            o.ClearField("conditionsCancelOrder")
    return edit


@pytest.mark.parametrize("field", ["missing", "level", "direction", "contract", "cancel flag",
                                   "action", "order type", "quantity", "overnight"])
def test_stage2_echo_differences_fail_the_stage_with_both_sides(tws, p3, field):
    through(tws, p3, S2)
    tws.echo_edit = _edit(field)
    ev = run(S2, p3)
    assert not ev["passed"] and ev["result"] == "STAGE2_ECHO_MISMATCH", ev.get("why_failed")
    assert ev["echo"]["differences"] and ev["echo"]["sent"]["conditions"]
    assert no_working(tws) and tws.count("PLACE_ORDER") == 1  # cancelled, never re-sent
    with pytest.raises(X.StageRefused):  # stage 3 needs stage 2
        X.run_stage(S3, p3)


def test_stage2_acknowledgement_lost_halts_and_cancels_nothing(tws, p3):
    through(tws, p3, S2)
    tws.ack_lost = True
    ev = run(S2, p3)
    assert ev["result"] == "STAGE2_ACK_UNKNOWN_HALTED" and not ev["passed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    assert tws.count("CANCEL_ORDER") == 0 and tws.count("PLACE_ORDER") == 1
    again = run(S2, p3)  # submitted: never again (refused after connecting)
    assert not again["passed"] and "starts from 0" in again["why_failed"]


def test_stage2_rejected(tws, p3):
    through(tws, p3, S2)
    tws.reject_refs["TB-paper-test-3-stage2"] = (201, "Order rejected - reason: invented")
    ev = run(S2, p3)
    assert ev["result"] == "STAGE2_REJECTED" and ev["capabilities"]["C2"]["verdict"] == "FAILED"


def test_stage2_unexpected_fill_blocks_stage3(tws, p3):
    through(tws, p3, S2)
    real = tws.announce

    def announce(fo):
        real(fo)
        if fo.order.action == "BUY" and not fo.filled:
            tws.fill(fo.order_id, 1, fo.order.lmtPrice)

    tws.announce = announce
    ev = run(S2, p3)
    assert ev["result"] == "STAGE2_UNEXPECTED_FILL" and ev["filled"]
    with pytest.raises(X.StageRefused):
        X.run_stage(S3, p3)


# --- stage 3 ---------------------------------------------------------------------------------------
def test_stage3_passes_and_records_what_tws_did_to_the_exits(tws, p3):
    through(tws, p3, S3)
    ev = run(S3, p3)
    assert ev["passed"] and ev["result"] == "STAGE3_PASSED", ev.get("why_failed")
    parent, low, high = tws.placed()[-3:]
    assert parent.order.transmit is False and high.order.transmit is True
    assert low.order.conditions[0].isMore is False and high.order.conditions[0].isMore is True
    assert low.order.ocaGroup == high.order.ocaGroup == "paper-test-3:TB-paper-test-3-stage3.OCA"
    assert all(e["ok"] for e in ev["echoes"].values())
    kids = ev["children_on_parent_cancel"]["by_child"]
    assert {k["cancelled_by"] for k in kids.values()} == {"broker"}
    assert all(any(c["status"] == "Cancelled" for c in k["callbacks_within_wait"])
               for k in kids.values())
    assert ev["capabilities"]["C3"]["verdict"] == "SHOWN"
    assert ev["capabilities"]["C4"]["verdict"] == "SHOWN"
    assert ev["submissions_after"] == 4 and no_working(tws)


def test_stage3_waits_before_touching_exits_tws_left_working(tws, p3):
    through(tws, p3, S3)
    tws.cancel_children_with_parent = False
    ev = run(S3, p3)
    assert ev["passed"], ev.get("why_failed")
    kids = ev["children_on_parent_cancel"]["by_child"]
    assert {k["cancelled_by"] for k in kids.values()} == {"runner"}
    assert all(k["status_after_wait"] == "PreSubmitted" for k in kids.values())
    events = ev["session_diagnostics"]["order_events"]
    parent_cancel = next(e["mono"] for e in events if e["event"] == "SENT_CANCEL")
    child_cancels = [e["mono"] for e in events if e["event"] == "SENT_CANCEL"][1:]
    assert len(child_cancels) == 2
    assert min(child_cancels) - parent_cancel >= P3.CHILD_OBSERVE_SECONDS


@pytest.mark.parametrize(("field", "named"), [("group", "ocaGroup"), ("parent", "parent"),
                                              ("order type", "order type")])
def test_stage3_a_wrong_group_parent_or_type_in_the_echo_fails(tws, p3, field, named):
    through(tws, p3, S3)
    tws.echo_edit = _edit(field)
    ev = run(S3, p3)
    assert ev["result"] == "STAGE3_ECHO_MISMATCH" and not ev["passed"]
    assert any(d.startswith(named) for e in ev["echoes"].values() for d in e["differences"])
    assert ev["capabilities"]["C3"]["verdict"] == "FAILED" and no_working(tws)


def test_a_flag_sent_explicitly_but_absent_in_the_echo_is_its_own_line_not_a_failure(tws, p3):
    through(tws, p3, S2)
    tws.echo_edit = _edit("flag absent")
    ev = run(S2, p3)
    assert ev["passed"], ev.get("why_failed")  # the SDK reads False either way: not a failure
    line = ev["capabilities"]["FLAGS"]
    assert line["verdict"] == "ABSENT IN THE ECHO"
    assert list(line["proof"]["absent"].values()) == [["conditionsCancelOrder"]]
    assert "not a failure" in line["proof"]["note"]


def test_the_flags_line_is_shown_when_the_broker_echoes_both(tws, p3):
    through(tws, p3, S2)
    ev = run(S2, p3)
    assert ev["passed"] and ev["capabilities"]["FLAGS"]["verdict"] == "SHOWN"


def test_stage3_partial_bracket_is_the_named_exception(tws, p3):
    through(tws, p3, S3)
    tws.reject_refs["TB-paper-test-3-stage3.TARGET"] = (201, "Order rejected - reason: invented")
    ev = run(S3, p3)
    assert ev["result"] == "STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED"
    assert "PartialBracket" in ev["error"] and "Reconcile by hand" in ev["why_failed"]


# --- stage 4 ---------------------------------------------------------------------------------------
def start4(tws, p3, **knobs):
    through(tws, p3, S4)
    tws.autofill = True  # the entry at the ask fills; a closing limit at the bid fills
    for k, v in knobs.items():
        setattr(tws, k, v)
    ticker(tws)


def test_stage4_passes_the_trigger_fires_and_the_broker_cancels_the_sibling(tws, p3):
    start4(tws, p3)
    ev = run(S4, p3)
    assert ev["passed"] and ev["result"] == "STAGE4_PASSED", (ev.get("result"),
                                                              ev.get("why_failed"))
    stop, target = exits(tws)
    assert stop.status == "Filled" and target.status == "Cancelled"
    assert position(tws) == 0 and no_working(tws)
    assert ev["submissions_after"] == 9  # 1 + 3 + a pass's 5 (bracket 3, raise, trigger)
    levels = ev["levels"]
    assert Decimal(levels["stop_exit"]) < Decimal(levels["index_last"]) < \
        Decimal(levels["target_exit"])
    raise_, trig = ev["amendments"]
    assert Decimal(raise_["level"]) == Decimal(levels["stop_exit"]) + 10 and raise_["echo"]["ok"]
    assert Decimal(trig["level"]) > Decimal(ev["trigger"]["index_last"]) and trig["echo"]["ok"]
    t = ev["trigger"]
    assert t["release_seen"] and t["fill_seconds_after_send"] <= P3.TRIGGER_WAIT_SECONDS
    first = t["first_print_at_or_beyond_level"]
    assert first is not None and first["last_trade_time"]
    assert first["arrived_seconds_after_send"] is not None
    whats = [x["what"] for x in ev["timeline"]]
    for need in ("trigger amendment sent", "trigger amendment acknowledged (echo)",
                 "first index print at or beyond the level seen", "stop exit released (Submitted)",
                 "exit fill reported", "sibling cancelled"):
        assert need in whats, need
    sib = ev["sibling_hazard"][-1]
    assert sib["cancelled_by"] == "broker" and sib["cancel_by_callback"]
    prices = {e["side"]: Decimal(e["price"]) for e in ev["executions"]}
    assert prices == {"BUY": D("680.12"), "SELL": D("680.10")}  # the fill prices, recorded
    assert ev["reconcile"]["clean"]
    assert {k: v["verdict"] for k, v in ev["capabilities"].items()
            if k in ("C5", "C6", "C7", "C8")} == dict.fromkeys(("C5", "C6", "C7", "C8"), "SHOWN")
    with pytest.raises(X.StageRefused):  # a passed stage never runs again
        X.run_stage(S4, p3)


def test_stage4_no_release_falls_back_to_the_limit_close_and_never_passes(tws, p3):
    start4(tws, p3, release_on_condition=False)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_TRIGGER_NOT_RELEASED" and not ev["passed"], ev.get("why_failed")
    assert ev["closed_on_attempt"] == 1 and position(tws) == 0 and no_working(tws)
    stop, target = exits(tws)
    assert stop.status == target.status == "Cancelled"
    assert ev["submissions_after"] == 4 + 3 + 1 + 1 + 1
    assert ev["capabilities"]["C6"]["verdict"] == "FAILED"
    close = tws.placed()[-1].order
    assert (close.action, close.orderType, close.lmtPrice) == ("SELL", "LMT", 680.10)


def test_stage4_close_never_fills_protection_restored_count_at_the_cap(tws, p3):
    start4(tws, p3, release_on_condition=False)
    real_place = FakeSpxTws.place

    def place(s, conn, req):  # closing limits rest unfilled
        if req.order.orderType == "LMT" and req.order.action == "SELL":
            s.autofill = False
        real_place(s, conn, req)
        s.autofill = True

    tws.on["PLACE_ORDER"] = place
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_CLOSE_NOT_FILLED" and not ev["passed"], ev.get("why_failed")
    assert ev["submissions_after"] == 13  # 4 + 3 + 1 + 1 + (1 + 1) x 2: the cap, exactly
    assert position(tws) == 1
    working = [o for o in tws.orders.values() if o.working]
    assert len(working) == 1 and working[0].order.orderType == "MKT"  # protection placed again
    assert working[0].order.conditions[0].isMore is False and not working[0].order.parentId
    assert [a["outcome"] for a in ev["fallback"]["attempts"]] == ["cancelled unfilled"] * 2
    s = OfflineTestSession(load_order_config(p3))  # a restart at the cap
    s.connect()
    try:
        assert s.submissions_used == 13
        with pytest.raises(OrderRefused) as exc:  # even a sale: the budget is spent
            s.place([OrderSpec("TB-X", "SELL", 1, "LMT", limit_price=D("600.00"))])
        assert exc.value.refusal.reason == RefusalReason.EXPERIMENT_FINISHED
    finally:
        s.disconnect()


def _hold_hook(monkeypatch, action):
    real = P3._Lifecycle.watch

    def watch(self, seconds, done=None):
        if seconds == X.STOP_HOLD_SECONDS:
            action(self)
        return real(self, seconds, done)

    monkeypatch.setattr(P3._Lifecycle, "watch", watch)


def test_hazard_target_fills_first_the_stop_is_cancelled_by_the_broker(tws, p3, monkeypatch):
    start4(tws, p3)
    _hold_hook(monkeypatch, lambda lc: tws.set_index(9999.0))  # the index far above the target
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY" and not ev["passed"]
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled"
    assert ev["sibling_hazard"][-1]["sibling"] == stop.order_id
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "broker"
    assert position(tws) == 0 and no_working(tws)


def test_hazard_stop_fills_first_during_the_hold(tws, p3, monkeypatch):
    start4(tws, p3)
    _hold_hook(monkeypatch, lambda lc: tws.set_index(1.0))  # the index far below the stop exit
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY" and not ev["passed"]
    stop, target = exits(tws)
    assert stop.status == "Filled" and target.status == "Cancelled" and position(tws) == 0


def test_the_hazard_is_seen_at_once_not_at_the_end_of_the_hold(tws, p3, monkeypatch):
    """'The moment either exit reports any fill': during a long hold, the stop exit fills at its
    start; the runner sees it within a fraction of a second, not when the hold ends."""
    monkeypatch.setattr(X, "STOP_HOLD_SECONDS", 3.0)
    start4(tws, p3, oca_broker_cancels=False)
    _hold_hook(monkeypatch, lambda lc: tws.set_index(1.0))
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY"
    events = ev["session_diagnostics"]["order_events"]
    stop, _ = exits(tws)
    fill_at = next(e["at"] for e in events if e["event"] == "execDetails"
                   and e["order_id"] == stop.order_id)
    seen = ev["sibling_hazard"][0]["fill_seen_at"]
    lag = (datetime.fromisoformat(seen) - datetime.fromisoformat(fill_at)).total_seconds()
    assert 0 <= lag < 1.0, lag
    assert ev["sibling_hazard"][0]["cancelled_by"] == "runner"


def test_hazard_fill_and_sibling_cancel_in_one_callback_batch(tws, p3):
    """The broker's fill of the stop exit and its cancel of the target arrive back to back, before
    the runner looks: the cancel is the broker's, by callback; the stage passes."""
    start4(tws, p3)

    def release(fo):
        stop = fo
        target = next(o for o in tws.siblings(stop))
        tws.oca_broker_cancels = False
        tws.fill(stop.order_id, 1, tws.bid)
        tws._set(target, "Cancelled")
        tws.push(tws._status(target))  # same batch as the fill

    tws.on_release = release
    ev = run(S4, p3)
    assert ev["passed"], (ev.get("result"), ev.get("why_failed"))
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "broker"
    assert ev["sibling_hazard"][-1]["seconds_to_status"] < P3.SIBLING_WAIT_SECONDS


def test_hazard_both_exits_fill_in_one_batch_halts_with_the_short(tws, p3):
    start4(tws, p3)

    def release(fo):
        tws.oca_broker_cancels = False
        target = next(o for o in tws.siblings(fo))
        tws.fill(fo.order_id, 1, tws.bid)
        tws.fill(target.order_id, 1, tws.bid)

    tws.on_release = release
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_BOTH_EXITS_FILLED" and not ev["passed"]
    assert "SHORT" in ev["why_failed"] and "Reconcile by hand" in ev["why_failed"]
    assert "cancel that sibling at once" in ev["why_failed"]
    assert position(tws) == -1


def test_hazard_broker_does_not_cancel_the_runner_does_and_confirms(tws, p3):
    start4(tws, p3, oca_broker_cancels=False)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_SIBLING_CANCELLED_BY_RUNNER" and not ev["passed"]
    sib = ev["sibling_hazard"][-1]
    assert sib["cancelled_by"] == "runner" and sib["confirmed_by_read"]
    assert ev["capabilities"]["C7"]["verdict"] == "FAILED"
    assert position(tws) == 0 and no_working(tws)


def test_hazard_sibling_cancel_unconfirmed_halts_naming_the_order(tws, p3):
    start4(tws, p3, oca_broker_cancels=False)
    tws.on["CANCEL_ORDER"] = lambda s, conn, req: None  # TWS never answers the cancel
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_SIBLING_NOT_CONFIRMED_CANCELLED" and not ev["passed"]
    _, target = exits(tws)
    assert f"CANCEL ORDER {target.order_id} IN THE TWS WINDOW AT ONCE" in ev["why_failed"]
    assert target.working  # still working at the broker: the owner must act
    assert tws.count("PLACE_ORDER") == 4 + 5  # nothing re-sent


def test_hazard_a_silent_broker_cancel_is_confirmed_by_the_read_but_not_a_pass(tws, p3):
    start4(tws, p3, oca_cancel_silent=True)
    ev = run(S4, p3)
    assert not ev["passed"] and position(tws) == 0 and no_working(tws)
    assert ev["capabilities"]["C7"]["verdict"] == "FAILED"


def test_no_pass_with_a_working_spy_order_at_the_end(tws, p3):
    start4(tws, p3)
    real_fill = tws.fill

    def release(fo):
        real_fill(fo.order_id, 1, tws.bid)
        stray = FakeOrder(order_id=999, client_id=tws.client_id, perm_id=1, contract=fo.contract,
                          order=OrderProto(action="BUY", totalQuantity="1", orderType="LMT",
                                           lmtPrice=1.0, tif="DAY", account="DU9990001",
                                           orderRef="paper-test-3:STRAY"),
                          transmit_present=True, held=False, status="Submitted")
        tws.orders[999] = stray

    tws.on_release = release
    ev = run(S4, p3)
    assert not ev["passed"] and ev["result"] == "STAGE4_NOT_CLEAN", ev.get("result")


def test_stage4_entry_not_filled_cancels_all_three_confirmed(tws, p3):
    through(tws, p3, S4)
    ticker(tws)  # no autofill: the entry rests
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ENTRY_NOT_FILLED" and not ev["passed"], ev.get("why_failed")
    assert no_working(tws) and position(tws) == 0
    assert ev["submissions_after"] == 7


def test_stage4_echo_mismatch_at_placement_abandons_the_entry(tws, p3):
    through(tws, p3, S4)
    tws.echo_edit = _edit("level")
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ECHO_MISMATCH" and not ev["passed"]
    assert no_working(tws) and position(tws) == 0


def test_stage4_raise_rejected_falls_back(tws, p3, monkeypatch):
    start4(tws, p3)
    _hold_hook(monkeypatch, lambda lc: setattr(tws, "modify_error",
                                               (201, "Order rejected - reason: invented")))
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_RAISE_NOT_ECHOED" and not ev["passed"]
    assert ev["amendments"][0]["outcome"] == "rejected"
    assert position(tws) == 0 and no_working(tws)
    assert ev["capabilities"]["C5"]["verdict"] == "FAILED"


def test_stage4_lost_trigger_acknowledgement_without_release_halts(tws, p3, monkeypatch):
    start4(tws, p3, release_on_condition=False)
    real = P3._Lifecycle.amend

    def amend(self, oid, level, label):
        if label == "trigger":
            tws.ack_lost = True
        return real(self, oid, level, label)

    monkeypatch.setattr(P3._Lifecycle, "amend", amend)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_TRIGGER_OUTCOME_UNKNOWN" and not ev["passed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    # stage 4's one cancel is C10a's, of the filled entry (DECIDED 79): no exit was cancelled
    assert tws.count("CANCEL_ORDER") == tws_cancels_before_stage4(ev) + 1
    assert ev["c10a_parent_cancel"]["sent"]


def tws_cancels_before_stage4(ev) -> int:
    """Stage 2 sent one cancel, stage 3 one (TWS cancelled the exits with the parent)."""
    return 2


def test_stage4_lost_trigger_acknowledgement_with_a_fill_is_a_failed_stage(tws, p3, monkeypatch):
    """The trigger fired, but the amendment's echo never came: secured, flat, NOT passed."""
    start4(tws, p3)
    real = P3._Lifecycle.amend

    def amend(self, oid, level, label):
        if label == "trigger":
            tws.ack_lost = True
        return real(self, oid, level, label)

    monkeypatch.setattr(P3._Lifecycle, "amend", amend)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ECHO_MISMATCH" and not ev["passed"], ev.get("why_failed")
    assert position(tws) == 0 and no_working(tws)


def test_stage4_position_disagreement_halts(tws, p3):
    start4(tws, p3, positions_lag=True)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_POSITION_DISAGREEMENT" and not ev["passed"]
    assert X.NO_SELL_ON_NUMBERS in ev["why_failed"]


def test_stage4_exits_not_echoed_in_the_open_orders_fall_back(tws, p3, monkeypatch):
    start4(tws, p3)
    real = tws.all_open_orders

    def all_open(s, conn, req):  # after the fill, the lookup shows another level
        if any(o.status == "Filled" for o in s.orders.values()):
            s.echo_edit = _edit("level")
        real(s, conn, req)
        s.echo_edit = None

    tws.on["REQ_ALL_OPEN_ORDERS"] = all_open
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_PROTECTION_UNCONFIRMED" and not ev["passed"]
    assert position(tws) == 0 and no_working(tws)


# --- restart, repeat, abort ----------------------------------------------------------------------------
def test_a_restart_between_stages_keeps_the_count_and_the_order(tws, p3):
    through(tws, p3, S3)
    assert run(S3, p3)["passed"]
    s = OfflineTestSession(load_order_config(p3))
    s.connect()
    try:
        assert s.submissions_used == 4 and s.position_check["agree"]
    finally:
        s.disconnect()
    with pytest.raises(X.StageRefused):
        X.run_stage(S3, p3)  # passed: never again
    with pytest.raises(X.StageRefused):
        X.run_stage(S2, p3)


def test_abort_never_cancels_an_index_exit_of_a_held_share(tws, p3, monkeypatch):
    start4(tws, p3)
    tws.ticking = False

    def stop_after_fill(self):  # the runner dies during the hold: the share and its exits stay
        raise KeyboardInterrupt

    _hold_hook(monkeypatch, stop_after_fill)
    with pytest.raises(KeyboardInterrupt):
        X.run_stage(S4, p3)
    assert position(tws) == 1
    ev = run("abort", p3)
    assert ev["result"] == "ABORT_EXIT_LEFT_WORKING" and not ev["passed"]
    stop, target = exits(tws)
    assert stop.working and target.working
    assert "leave it working" in ev["why_failed"]
    # after a manual sale (TWS shows 0, the script's own fills still 1): a disagreement, kept
    tws.positions = [("DU9990001", "SPY", SPY_CON_ID, "0")]
    ev = run("abort", p3)
    assert ev["result"] == "ABORT_EXIT_LEFT_WORKING" and stop.working


def test_abort_when_flat_cancels_every_order_of_this_client(tws, p3):
    through(tws, p3, S2)
    s = OfflineTestSession(load_order_config(p3))
    s.connect()
    try:
        s.resolve_index()
        from tradingbot.ibkr_orders.conditions import ABOVE, IndexTrigger
        s.place([OrderSpec("TB-A", "BUY", 1, "LMT", limit_price=D("600.00"),
                           index_triggers=(IndexTrigger(ABOVE, D("9000.00")),))])
    finally:
        s.disconnect()
    ev = run("abort", p3)
    assert ev["passed"], ev
    assert all(o.status in TERMINAL for o in tws.orders.values())


def test_no_ending_message_contains_an_unconditional_sell():
    states = [
        {"agree": True, "held": "1", "position_read": "1", "own_fills": "1", "own_working": 2,
         "stop_working": True, "stop_status": "5:PreSubmitted", "close_working": False},
        {"agree": True, "held": "0", "position_read": "0", "own_fills": "0", "own_working": 1,
         "stop_working": True, "stop_status": "5:PreSubmitted", "close_working": False},
        {"agree": False, "held": None, "position_read": "0", "own_fills": "1", "own_working": 1,
         "stop_working": False, "stop_status": None, "close_working": True},
        {"agree": False, "held": None, "position_read": None, "own_fills": None,
         "own_working": None},
    ]
    for code in sorted(P3.ENDINGS):
        for st in states:
            for text in (P3._ending(code, "x", st), P3._halt(code, "x", st)):
                assert text.startswith(f"{code}: x. Now: ")
                for m in re.finditer(r"\bsell 1\b", text):
                    assert "Only if it shows 1" in text[:m.start()], text


def test_the_paper_test_3_session_reads_quotes_at_type_1_only(tws, p3):
    through(tws, p3, S2)
    run(S2, p3)
    types = {r.marketDataType for n, r in tws.requests if n == "REQ_MARKET_DATA_TYPE"}
    assert types == {1}


def test_stage_threads_do_not_leak(tws, p3):
    before = threading.active_count()
    through(tws, p3, S2)
    assert run(S2, p3)["passed"]
    time.sleep(0.2)
    assert threading.active_count() <= before + 2  # the fake's ticker is not running here
    assert replace(C.PAPER_TEST_3).name == "paper-test-3"


# --- B1: no exception after the bracket skips the hazard or the state-based message -----------------
def _seen_lag(ev, tws, order_id) -> float:
    """Seconds from the exit's execution reaching the session to the hazard seeing it."""
    events = ev["session_diagnostics"]["order_events"]
    fill_at = next(e["at"] for e in events if e["event"] == "execDetails"
                   and e["order_id"] == order_id)
    seen = ev["sibling_hazard"][0]["fill_seen_at"]
    return (datetime.fromisoformat(seen) - datetime.fromisoformat(fill_at)).total_seconds()


def test_b1_an_exit_fills_during_the_triggers_index_read_and_the_broker_does_not_cancel(
        tws, p3, monkeypatch):
    """The reviewer's first test: the stop exit fills while the trigger reads the index (a read
    that would last its whole bound: the index prints arrive stale), the broker does NOT cancel
    the sibling. The read ends at the fill, no trigger is sent, the runner cancels the target and
    confirms it."""
    monkeypatch.setattr(P3, "INDEX_READ_SECONDS", 3.0)
    start4(tws, p3, oca_broker_cancels=False)
    # from the hold on, every index print carries a time too old to be used
    _hold_hook(monkeypatch, lambda lc: setattr(tws, "index_timestamp_age", 10))
    real = P3._index_read

    def index_read(stream, stop=None):
        if stop is not None:  # the trigger's read (the stage's first read has no stop)
            threading.Timer(0.3, lambda: tws.set_index(1.0)).start()  # the stop exit fires
        return real(stream, stop)

    monkeypatch.setattr(P3, "_index_read", index_read)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", (ev["result"], ev["why_failed"])
    assert "during the trigger's index read" in ev["why_failed"]
    assert ev["trigger_index_read"]["stopped_by"]
    assert [a["step"] for a in ev["amendments"]] == ["raise"]  # no trigger was sent
    assert tws.count("PLACE_ORDER") == 4 + 3 + 1
    stop, target = exits(tws)
    assert stop.status == "Filled" and target.status == "Cancelled"
    sib = ev["sibling_hazard"][-1]
    assert sib["cancelled_by"] == "runner" and sib["confirmed_by_read"]
    assert 0 <= _seen_lag(ev, tws, stop.order_id) < 1.0  # not at the end of the 3 s read
    assert position(tws) == 0 and no_working(tws)


def _close_hook(tws, action):
    """``action(s, conn, req)`` instead of the fake's handling of the first closing limit."""
    real_place = FakeSpxTws.place

    def place(s, conn, req):
        if req.order.orderType == "LMT" and req.order.action == "SELL":
            return action(s, conn, req)
        return real_place(s, conn, req)

    tws.on["PLACE_ORDER"] = place


def test_b1_the_connection_is_lost_at_the_fallbacks_close_after_the_exits_were_cancelled(
        tws, p3):
    """The reviewer's second test: the exits are cancelled (confirmed), the closing limit goes
    out and the connection drops before any answer. The stage ends in a HALT whose message is
    built from the reads after it (here they fail: said so), never a bare error."""
    start4(tws, p3, release_on_condition=False)
    _close_hook(tws, lambda s, conn, req: s.drop())
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_INTERRUPTED" and not ev["passed"], ev.get("why_failed")
    assert "IbkrConnectionError" in ev["error"] and "IbkrConnectionError" in ev["why_failed"]
    assert "could not be read" in ev["why_failed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    stop, target = exits(tws)
    assert stop.status == target.status == "Cancelled" and position(tws) == 1


def test_b1_an_error_at_the_close_with_the_reads_working_says_the_share_is_unprotected(
        tws, p3, monkeypatch):
    start4(tws, p3, release_on_condition=False)
    real = OfflineTestSession.place

    def place(self, specs):
        if specs[0].order_ref.endswith(".CLOSE1"):
            raise E.IbkrConnectionError("connection lost: invented")
        return real(self, specs)

    monkeypatch.setattr(OfflineTestSession, "place", place)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_INTERRUPTED", ev.get("why_failed")
    assert "reads a SPY position of 1" in ev["why_failed"]
    assert "the share is UNPROTECTED" in ev["why_failed"]
    assert ev["state"]["exits_working"] == [] and position(tws) == 1
    assert tws.count("PLACE_ORDER") == 4 + 5  # no close left


def _raise_at(monkeypatch, where, exc):
    """Make the session raise ``exc`` at the raise amendment ("raise"), the trigger amendment
    ("trigger"), the first closing limit ("close") or the protection placed again ("restore")."""
    real_modify, real_place = OfflineTestSession.modify_condition, OfflineTestSession.place
    calls = {"modify": 0}

    def modify_condition(self, order_id, *, level):
        calls["modify"] += 1
        if (where, calls["modify"]) in (("raise", 1), ("trigger", 2)):
            raise exc
        return real_modify(self, order_id, level=level)

    def place(self, specs):
        ref = specs[0].order_ref
        if (where == "close" and ref.endswith(".CLOSE1")) or (
                where == "restore" and ref.endswith(".STP1")):
            raise exc
        return real_place(self, specs)

    monkeypatch.setattr(OfflineTestSession, "modify_condition", modify_condition)
    monkeypatch.setattr(OfflineTestSession, "place", place)


@pytest.mark.parametrize(("where", "exc"), [
    ("raise", OrderNotWorking("order 7 is not a working order of this client")),
    ("raise", E.SessionStateError("session is DISCONNECTED, not READY")),
    ("trigger", E.IbkrTimeout("no nextValidId after reqIds")),
    ("trigger", CounterError("the journal could not be written (invented)")),
    ("close", E.IbkrConnectionError("connection lost: invented")),
    ("restore", OrderModeViolation("PLACE_ORDER refused at the wire: ['invented']"))],
    ids=lambda x: x if isinstance(x, str) else type(x).__name__)
def test_b1_every_exception_type_that_can_escape_ends_in_a_halt_from_reads(
        tws, p3, monkeypatch, where, exc):
    """Every exception type found able to leave a step of stage 4 (an amendment: OrderNotWorking,
    SessionStateError, IbkrError subclasses, CounterError; a placement: the same and the wire's
    OrderModeViolation, a BaseException): a HALT whose message is built from fresh reads, the
    error recorded, nothing re-sent. A refusal at the wire ends the stage with its evidence
    written (no except Exception catches it)."""
    start4(tws, p3, release_on_condition=where not in ("close", "restore"))
    if where == "restore":  # the first closing limit rests unfilled, then the protection
        _close_hook(tws, lambda s, conn, req: (setattr(s, "autofill", False),
                                               FakeSpxTws.place(s, conn, req),
                                               setattr(s, "autofill", True)))
    _raise_at(monkeypatch, where, exc)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_INTERRUPTED" and not ev["passed"], ev.get("why_failed")
    assert type(exc).__name__ in ev["why_failed"] and type(exc).__name__ in ev["error"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    assert ev["escaped"]["error"].startswith(type(exc).__name__)
    assert "this script reads a SPY position of 1" in ev["why_failed"]  # fresh reads
    stop, target = exits(tws)
    if where in ("raise", "trigger"):  # the exits still protect the share: said so, untouched
        assert stop.working and target.working
        assert "Index exit(s) working as the broker shows them" in ev["why_failed"]
    else:
        assert "the share is UNPROTECTED" in ev["why_failed"]
    assert position(tws) == 1


def test_b1_an_exception_after_an_exit_filled_runs_the_hazard_first(tws, p3, monkeypatch):
    """An exception when an exit has reported a fill: the sibling is secured (cancelled by the
    runner here, the broker does not) BEFORE the halt."""
    start4(tws, p3, oca_broker_cancels=False)
    real = P3._Lifecycle.protection
    calls = {"n": 0}

    def protection(self, since, deadline):
        calls["n"] += 1
        got = real(self, since, deadline)
        if calls["n"] == 2:  # after the hold: the target fires, then something breaks
            tws.set_index(9999.0)
            assert _until_true(lambda: self.exit_fill() is not None)
            raise RuntimeError("invented failure after the fill")
        return got

    monkeypatch.setattr(P3._Lifecycle, "protection", protection)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_INTERRUPTED", ev.get("why_failed")
    assert "sold the share and its sibling is confirmed cancelled" in ev["why_failed"]
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled"
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "runner"
    assert position(tws) == 0 and no_working(tws)


def test_b1_no_amendment_is_sent_after_an_exit_reported_a_fill(tws, p3, monkeypatch):
    """The look before every amendment: the target has filled (the broker does not cancel the
    stop exit) when the raise is due: the raise is not sent, the hazard runs."""
    start4(tws, p3, oca_broker_cancels=False)
    real = P3._Lifecycle.protection
    calls = {"n": 0}

    def protection(self, since, deadline):
        calls["n"] += 1
        got = real(self, since, deadline)
        if calls["n"] == 2:
            tws.set_index(9999.0)
            assert _until_true(lambda: _target_filled_seen(self))
        return got

    monkeypatch.setattr(P3._Lifecycle, "protection", protection)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", ev.get("why_failed")
    assert "before the raise was sent" in ev["why_failed"]
    (rec,) = ev["amendments"]
    assert rec["sent"] is False and rec["outcome"].startswith("not sent")
    assert tws.count("PLACE_ORDER") == 4 + 3  # the bracket only
    assert position(tws) == 0 and no_working(tws)


def _target_filled_seen(lc) -> bool:
    return P3._filled(lc.s, lc.target) > 0


def _until_true(pred, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


# --- B2: the fallback never removes protection it cannot put back -----------------------------------
def test_b2_close_attempt_2_reads_the_quote_before_cancelling_the_restored_exit(tws, p3):
    """The first close rests unfilled and is cancelled; from then on no usable SPY quote. The
    protection is placed again anyway (valued at the entry's fill price), and the second attempt
    reads the quote FIRST: none, so it ends with that exit still working, and says so."""
    start4(tws, p3, release_on_condition=False)
    _close_hook(tws, lambda s, conn, req: (setattr(s, "autofill", False),
                                           FakeSpxTws.place(s, conn, req),
                                           setattr(s, "autofill", True)))
    real_cancel = FakeSpxTws.cancel

    def cancel(s, conn, req):
        real_cancel(s, conn, req)
        fo = s.orders.get(req.orderId)
        if fo is not None and fo.order.orderType == "LMT" and fo.order.action == "SELL":
            s.spy_market_data_type = 3  # the closing limit is gone: no live quote from now on

    tws.on["CANCEL_ORDER"] = cancel
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_CLOSE_NO_QUOTE" and not ev["passed"], ev.get("why_failed")
    assert "read BEFORE anything was cancelled" in ev["why_failed"]
    assert "was left working" in ev["why_failed"]
    restored = ev["fallback"]["attempts"][0]["restored"]
    fo = tws.orders[restored]
    assert fo.working and fo.order.orderType == "MKT" and not fo.order.parentId
    assert position(tws) == 1
    cancels = [r.orderId for n, r in tws.requests if n == "CANCEL_ORDER"]
    assert restored not in cancels  # never cancelled
    values = [v for v in ev["session_diagnostics"]["market_values"] if v["order_id"] == restored]
    assert {v["valued_at"] for v in values} == {"this experiment's entry fill price"}
    assert ev["submissions_after"] == 4 + 3 + 1 + 1 + 1 + 1  # no second close, no second restore
    assert "Index exit(s) working as the broker shows them" in ev["why_failed"]


def test_b2_close_attempt_1_without_a_quote_cancels_nothing(tws, p3, monkeypatch):
    """No usable SPY quote from the hold on: the raise and the trigger still go out (valued at
    the entry's limit), the trigger does not release, and the fallback's first look at the quote
    finds none: nothing is cancelled, both exits work."""
    start4(tws, p3, release_on_condition=False)
    _hold_hook(monkeypatch, lambda lc: setattr(tws, "spy_market_data_type", 3))
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_CLOSE_NO_QUOTE" and not ev["passed"], ev.get("why_failed")
    assert "nothing was cancelled, the index exits were left working" in ev["why_failed"]
    assert [a["outcome"] for a in ev["amendments"]] == ["applied", "applied"]
    values = ev["session_diagnostics"]["market_values"]
    stop, target = exits(tws)
    assert {v["valued_at"] for v in values if v["order_id"] == stop.order_id
            and v["at"] > ev["timeline"][0]["at"]} >= {"its BUY parent's limit"}
    assert stop.working and target.working and position(tws) == 1
    stage4_cancels = [r.orderId for n, r in tws.requests if n == "CANCEL_ORDER"][
        tws_cancels_before_stage4(ev):]
    # only C10a's one cancel of the filled entry (DECIDED 79): no exit was cancelled
    assert stage4_cancels == [ev["c10a_parent_cancel"]["order_id"]]
    assert stop.order_id not in stage4_cancels and target.order_id not in stage4_cancels


# --- B4: no printed instruction leaves a market SELL working on a share that is gone ------------------
def test_b4_a_manual_sale_is_followed_at_once_by_the_exits_cancel_then_abort_checks():
    text = P3.TWS_PROCEDURE
    sale = text.index("sell 1 there")
    cancel = text.index("The moment your sale shows Filled, cancel every SPY index exit")
    abort = text.index("run abort")
    assert sale < cancel < abort  # cancel the exits by hand first; abort only checks after
    assert "run abort at once" not in text
    assert "if an index exit shows Filled while your sale still rests, cancel your sale" in text
    assert "If it shows 0: do NOT sell, and cancel at once every SPY index exit" in text
    assert ("if an index exit shows Filled while a closing limit of this experiment (this "
            "script's or yours) still rests, cancel that closing limit at once") in text
    assert "do not sell in step (4)" in text and "skip step (4)" not in text  # (4) also cancels
    assert P3.MANUAL_SALE in P3.HALT_RECONCILE
    assert "If TWS shows SPY 0 while an index exit of this experiment still works, cancel" in \
        P3.HALT_RECONCILE


def test_b4_an_exit_working_with_no_share_held_is_cancelled_by_hand_before_abort():
    state = {"agree": True, "held": "0", "position_read": "0", "own_fills": "0",
             "own_working": 1, "stop_working": True, "stop_status": "9:PreSubmitted",
             "close_working": False}
    for code in sorted(P3.ENDINGS):
        text = P3._ending(code, "x", state)
        assert "AN INDEX EXIT IS WORKING WHILE NO SHARE IS HELD" in text
        assert text.index("cancel every SPY index exit") < text.index("run abort")
    other = {**state, "stop_working": False, "stop_status": None, "close_working": True}
    assert "Run abort to cancel this client's 1 working order(s)" in P3._ending("X", "x", other)


def test_b4_every_message_puts_the_exits_cancel_before_abort():
    """In every ending and halt message, wherever a manual sale or a flat account with an exit is
    possible, the cancel of the index exits by hand comes before any abort."""
    states = [
        {"agree": True, "held": "1", "position_read": "1", "own_fills": "1", "own_working": 2,
         "stop_working": True, "stop_status": "5:PreSubmitted", "close_working": False},
        {"agree": False, "held": None, "position_read": "0", "own_fills": "1", "own_working": 1,
         "stop_working": True, "stop_status": "5:PreSubmitted", "close_working": False},
        {"agree": False, "held": None, "position_read": None, "own_fills": None,
         "own_working": None},
    ]
    for code in sorted(P3.ENDINGS):
        for st in states:
            for text in (P3._ending(code, "x", st), P3._halt(code, "x", st)):
                assert "cancel every SPY index exit of this experiment" in text, (code, text)
                if "run abort" in text:
                    assert text.index("cancel every SPY index exit") < text.index("run abort")
                if "abort can cancel" in text:
                    assert text.index("cancel every SPY index exit") < \
                        text.index("abort can cancel")


def test_stage1_records_the_index_print_cadence_with_its_timestamps(tws, p3, monkeypatch):
    monkeypatch.setattr(P3, "INDEX_CADENCE_SECONDS", 1.0)
    through(tws, p3, S1)
    ticker(tws, every=0.2, step=0.25)
    ev = run(S1, p3)
    assert ev["passed"], ev.get("why_failed")
    cad = ev["index_cadence"]
    assert cad["seconds"] == 1.0 and cad["prints_seen"] >= 3, cad
    assert all(x["last_trade_time"] and x["market_data_type"] == 1 for x in cad["prints"])
    assert len(cad["gaps_seconds"]) == cad["prints_seen"] - 1
    assert 0 < cad["max_gap_seconds"] < 1.0
    lasts = [x["last"] for x in cad["prints"]]
    assert lasts == sorted(lasts) and len(set(lasts)) == len(lasts)  # each a new print
    assert tws.count("PLACE_ORDER") == 0


# --- the fallback's report after a secured sibling ------------------------------------------------
def test_an_exit_that_sold_while_the_fallback_confirmed_its_cancel_is_reported_as_a_sale(
        tws, p3, monkeypatch):
    """The target ignores its cancel and sells the share while the fallback's read confirms the
    cancels: the read cannot confirm it, the hazard secures the sibling (already cancelled), and
    the stage ends with the sale reported, not as an unconfirmed cancel."""
    start4(tws, p3, release_on_condition=False)
    real_cancel, real_confirm = FakeSpxTws.cancel, P3._cancelled_confirmed

    def cancel(s, conn, req):
        fo = s.orders.get(req.orderId)
        if fo is not None and fo.order.orderType == "MKT" and fo.order.conditions[0].isMore:
            return  # the target: TWS does not answer its cancel
        real_cancel(s, conn, req)

    def confirmed(s, oids):
        _, target = exits(tws)
        if target.working and target.order_id in oids:
            tws.fill(target.order_id, 1, tws.bid)  # it sells the share now
            assert _until_true(lambda: P3._filled(s, target.order_id) > 0)
        return real_confirm(s, oids)

    tws.on["CANCEL_ORDER"] = cancel
    monkeypatch.setattr(P3, "_cancelled_confirmed", confirmed)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_TRIGGER_NOT_RELEASED", (ev["result"], ev.get("why_failed"))
    assert "while the exits were cancelled, exit" in ev["why_failed"]
    assert "sold the share (its sibling confirmed cancelled)" in ev["why_failed"]
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled" and position(tws) == 0
    assert not any(r.order.orderType == "LMT" and r.order.action == "SELL"
                   for r in tws.placed())  # no close was sent


def test_b1_an_amendment_that_raises_after_an_exit_filled_is_the_hazard(tws, p3, monkeypatch):
    """The amendment itself raises (here: the order is no longer working) while the target sells
    the share and the broker does not cancel the stop exit: amend routes it to the hazard (the
    runner cancels the stop exit) and the stage ends as a sale, the amendment's error recorded."""
    start4(tws, p3, oca_broker_cancels=False)

    def modify_condition(self, order_id, *, level):
        tws.set_index(9999.0)  # the target fires while the raise is under way
        assert _until_true(lambda: any(P3._filled(self, k) > 0 for k in self._tracks
                                       if k != order_id and self._tracks[k].order_type == "MKT"))
        raise OrderNotWorking(f"order {order_id} is not a working order of this client")

    monkeypatch.setattr(OfflineTestSession, "modify_condition", modify_condition)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", (ev["result"], ev.get("why_failed"))
    (rec,) = ev["amendments"]
    assert rec["outcome"] == "error" and "OrderNotWorking" in rec["error"]
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled"
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "runner"
    assert position(tws) == 0 and no_working(tws)


def test_b1_a_bracket_of_unknown_outcome_whose_exit_sold_runs_the_hazard(tws, p3, monkeypatch):
    """The bracket's outcome is reported unknown, yet its entry filled and the target sold the
    share (the broker cancels the sibling): the halt names the sale after the hazard confirmed
    the sibling cancelled."""
    start4(tws, p3)
    real = OfflineTestSession.place

    def place(self, specs):
        snaps = real(self, specs)
        if len(specs) == 3:
            tws.set_index(9999.0)  # the entry has filled: the target fires at this print
            assert _until_true(lambda: P3._filled(self, snaps[2].order_id) > 0)
            raise OrderOutcomeUnknown("no acknowledgement (invented)", orders=tuple(snaps))
        return snaps

    monkeypatch.setattr(OfflineTestSession, "place", place)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_ACK_UNKNOWN_HALTED", (ev["result"], ev.get("why_failed"))
    assert "reported a fill and its sibling was confirmed cancelled" in ev["why_failed"]
    assert ev["sibling_hazard"][-1]["confirmed_by_read"]
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "broker"
    assert position(tws) == 0 and no_working(tws)


# --- an interruption (Ctrl-C, SystemExit) of stage 4: printed and written before it propagates ----
def _evidence(p3, stage):
    import json
    return json.loads(X.evidence_path(load_order_config(p3), stage).read_text())


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_an_interruption_prints_and_writes_its_halt_from_reads_before_it_propagates(
        tws, p3, monkeypatch, capsys, interruption):
    """The review's B1 residual: the runner catches only Exception, so a Ctrl-C left no evidence
    and no message. Now the same STAGE4_INTERRUPTED halt, built from fresh reads, is printed at
    once and written as the stage's evidence (diagnostics included), then the interruption
    propagates."""
    start4(tws, p3)
    tws.ticking = False

    def interrupt(lc):  # during the hold: the share is held, both exits work
        raise interruption()

    _hold_hook(monkeypatch, interrupt)
    with pytest.raises(interruption):
        X.run_stage(S4, p3)
    err = capsys.readouterr().err
    ev = _evidence(p3, S4)
    assert ev["result"] == "STAGE4_INTERRUPTED" and ev["passed"] is False
    assert ev["interrupted"] == interruption.__name__
    assert ev["error"].startswith(interruption.__name__)
    assert interruption.__name__ in ev["why_failed"]
    assert "this script reads a SPY position of 1" in ev["why_failed"]  # fresh reads
    assert "Index exit(s) working as the broker shows them" in ev["why_failed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    assert ev["session_diagnostics"]["order_events"] and ev["submissions_after"] == 4 + 3
    printed = err.index(f"{S4}: FAILED - {ev['why_failed']}")  # the same message, printed
    assert printed < err.index("evidence: ") and str(X.evidence_path(
        load_order_config(p3), S4)) in err
    stop, target = exits(tws)
    assert stop.working and target.working and position(tws) == 1  # nothing touched


def test_an_interruption_after_an_exit_filled_secures_the_sibling_first(tws, p3, monkeypatch,
                                                                        capsys):
    """A Ctrl-C when an exit has reported a fill and the broker does not cancel the sibling: the
    runner cancels it (confirmed) BEFORE the halt, which is printed and written, then the
    interruption propagates."""
    start4(tws, p3, oca_broker_cancels=False)
    real = P3._Lifecycle.protection
    calls = {"n": 0}

    def protection(self, since, deadline):
        calls["n"] += 1
        got = real(self, since, deadline)
        if calls["n"] == 2:  # after the hold: the target fires, then the owner presses Ctrl-C
            tws.set_index(9999.0)
            assert _until_true(lambda: self.exit_fill() is not None)
            raise KeyboardInterrupt
        return got

    monkeypatch.setattr(P3._Lifecycle, "protection", protection)
    with pytest.raises(KeyboardInterrupt):
        X.run_stage(S4, p3)
    ev = _evidence(p3, S4)
    assert ev["result"] == "STAGE4_INTERRUPTED", ev.get("why_failed")
    assert "sold the share and its sibling is confirmed cancelled" in ev["why_failed"]
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "runner"
    assert ev["why_failed"] in capsys.readouterr().err
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled"
    assert position(tws) == 0 and no_working(tws)


# --- abort: a failed read of the open orders is a halt, never a bare error ------------------------
def test_abort_with_an_unreadable_order_book_halts_and_cancels_nothing(tws, p3, monkeypatch):
    """The review's (c): abort's read of the open orders was unguarded and ended with a bare
    error. Now a failed read is a HALT with the manual reconciliation: nothing is cancelled, the
    message is built from the reads abort made before it, no exception."""
    through(tws, p3, S2)
    s = OfflineTestSession(load_order_config(p3))
    s.connect()
    try:
        s.resolve_index()
        from tradingbot.ibkr_orders.conditions import ABOVE, IndexTrigger
        s.place([OrderSpec("TB-A", "BUY", 1, "LMT", limit_price=D("600.00"),
                           index_triggers=(IndexTrigger(ABOVE, D("9000.00")),))])
    finally:
        s.disconnect()
    real_state = P3._position_state

    def position_state(sess):  # the reads before work; abort's own read of the orders fails
        state = real_state(sess)

        def fail(*args, **kwargs):
            raise E.IbkrTimeout("open orders: no answer (invented)")

        monkeypatch.setattr(sess, "open_orders", fail)
        return state

    monkeypatch.setattr(P3, "_position_state", position_state)
    cancels = tws.count("CANCEL_ORDER")
    ev = run("abort", p3)
    assert ev["result"] == "ABORT_ORDERS_NOT_READ" and not ev["passed"], ev
    assert "error" not in ev and "IbkrTimeout" in ev["open_orders_error"]
    assert "could not read this client's working orders" in ev["why_failed"]
    assert "this script reads a SPY position of 0" in ev["why_failed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    assert tws.count("CANCEL_ORDER") == cancels  # nothing was cancelled
    assert [o.order.action for o in tws.orders.values() if o.working] == ["BUY"]


# --- the trigger's re-check immediately before its frame: no sibling fill -------------------------
def test_the_trigger_is_not_sent_when_the_target_fills_after_its_guard_and_before_its_frame(
        tws, p3, monkeypatch):
    """The review's inherent race, hardened: after amend's look and the guard's evaluation of the
    trigger (its reads), the target exit sells the share and the broker does NOT cancel the stop
    exit. The session's re-check before the frame refuses (a sibling has reported a fill): the
    trigger never leaves, the runner cancels the stop exit (confirmed), and the stage ends as a
    sale before the trigger was sent (C6 not shown)."""
    start4(tws, p3, oca_broker_cancels=False)
    real = OfflineTestSession._evaluate
    amendments = []

    def evaluate(self, p, *args, **kwargs):
        decision = real(self, p, *args, **kwargs)
        if kwargs.get("original") is not None:
            amendments.append(repr(decision))
            if len(amendments) == 3:  # the trigger's guard (the raise had its guard and re-check)
                tws.set_index(9999.0)  # the target fires
                assert _until_true(lambda: any(P3._filled(self, k) > 0 for k in self._tracks
                                               if k != p.order_id and self._tracks[k].own
                                               and self._tracks[k].parent_id == p.parent_id))
        return decision

    monkeypatch.setattr(OfflineTestSession, "_evaluate", evaluate)
    ev = run(S4, p3)
    assert ev["result"] == "STAGE4_EXIT_FILLED_UNEXPECTEDLY", (ev["result"], ev.get("why_failed"))
    assert "before the trigger amendment was sent" in ev["why_failed"]
    assert amendments == ["ALLOW"] * 3  # the trigger's re-check refused before the guard
    raise_, trig = ev["amendments"]
    assert raise_["outcome"] == "applied" and trig["sent"] is False
    assert trig["outcome"] == "refused" and "a sibling of order" in trig["error"]
    assert tws.count("PLACE_ORDER") == 4 + 3 + 1  # the bracket and the raise; no trigger frame
    stop, target = exits(tws)
    assert target.status == "Filled" and stop.status == "Cancelled"
    assert ev["sibling_hazard"][-1]["cancelled_by"] == "runner"
    assert ev["capabilities"]["C6"]["verdict"] == "NOT SHOWN"
    assert position(tws) == 0 and no_working(tws)


# --- the review's wording points and stage 2's wire refusal ---------------------------------------
def test_the_manual_texts_point_forward_and_name_any_short():
    """The review's B4 wording nits: the halt's reconciliation points FORWARD to the two
    manual-sale rules ("mind both of these" read as pointing back), and step (4) handles -1
    whatever caused it (an exit firing plus the owner's own sale can also give it)."""
    halt = P3.HALT_RECONCILE
    assert "mind both of these" not in halt
    assert halt.index("both of the next two rules apply") < halt.index(P3.MANUAL_SALE)
    assert "If it shows -1 (for any reason): cancel every working order" in P3.TWS_PROCEDURE
    assert "both exits sold" not in P3.TWS_PROCEDURE
    doc = (Path(__file__).resolve().parents[1] / "docs" / "IBKR_PAPER_ORDERS.md").read_text()
    assert "> (for any reason): cancel every working order of this experiment there" in doc


def test_stage2_refused_at_the_wire_leaves_its_evidence_and_halts(tws, p3, monkeypatch):
    """The review's (c): a refusal at the wire is a BaseException (OrderModeViolation) that the
    runner's except Exception never records, so stage 2 left no evidence. Now its evidence is
    written: a halt with the error named, no frame reached the broker, the submission counted."""
    from tradingbot.ibkr_orders import session as S
    through(tws, p3, S2)
    monkeypatch.setattr(S, "_wire_check", lambda req, policy: ["invented wire refusal"])
    ev = run(S2, p3)  # returns: the evidence file is written and read back
    assert ev["result"] == "STAGE2_WIRE_REFUSED" and not ev["passed"], ev.get("why_failed")
    assert ev["error"].startswith("OrderModeViolation") and "invented wire refusal" in ev["error"]
    assert "OrderModeViolation" in ev["why_failed"]
    assert "Reconcile by hand in TWS" in ev["why_failed"]
    assert tws.count("PLACE_ORDER") == 0 and ev["submissions_after"] == 1
    again = run(S2, p3)  # counted: stage 2 never runs again
    assert not again["passed"] and "starts from 0" in again["why_failed"]
