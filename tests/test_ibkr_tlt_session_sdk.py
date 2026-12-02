"""The repeatable TLT session on the fake transport (``tests/_ibkr_fake_tws_tlt.py``), through the
real SDK EClient / EReader / Decoder: the session dated by its own clock; the session checks; the
order of the steps, restarts, the time limits; P1, P2, P3, P4, P5, P6 and P9, each pass, each
halt, an exception at each step and an interrupt. No socket is opened. Invented data only."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import _clock
from _ibkr_fake_tws_tlt import TEXT_161
from _ibkr_paper_testing import OfflineTestSession
from _ibkr_tlt_testing import (
    DAY_DATE,
    MIDDAY,
    evidence,
    init,
    make_cfg,
    make_tws,
    placed,
    ready,
    step,
)

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders import tlt_session as T
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import journal_paths
from tradingbot.ibkr_orders.guard import RefusalReason
from tradingbot.ibkr_orders.records import OrderModeViolation, OrderRefused, OrderSpec

D = Decimal


@pytest.fixture
def tws(monkeypatch):
    return make_tws(monkeypatch)


@pytest.fixture
def path(tmp_path):
    return make_cfg(tmp_path)


def clean(tws) -> bool:
    return tws.tlt() == 0 and not tws.working_ids()


# --- the session dates itself ------------------------------------------------------------------
def test_the_order_session_is_todays_session_by_its_own_clock(tws, path):
    init(path, ("P1",))
    cfg = load_order_config(path)
    s = OfflineTestSession(cfg)
    assert s.session_day == DAY_DATE and s.caps.name == "paper-tlt-session-20261111"
    assert s.caps == C.daily_caps(C.PAPER_TLT_SESSION, DAY_DATE)
    assert s._counter.path == journal_paths(cfg.state_dir, s.caps.name)[0]
    s.connect()
    try:
        assert s.submissions_used == 0 and s.caps.max_submissions == 12
        snap = s.place([OrderSpec("TB-x", "BUY", 1, "LMT", limit_price=D("79.00"))])[0]
        sent = tws.placed()[-1].order
        assert sent.orderRef == "paper-tlt-session-20261111:TB-x"  # the day's own prefix
        s.cancel(snap.order_id)
    finally:
        s.disconnect()
    # the next day's session is another experiment with another (absent) journal
    _clock.set_now(MIDDAY + timedelta(days=1))
    s2 = OfflineTestSession(cfg)
    assert s2.caps.name == "paper-tlt-session-20261112"
    s2.connect()
    try:
        assert s2.submissions_used is None  # no journal for that day: nothing can be placed
        with pytest.raises(OrderRefused) as exc:
            s2.place([OrderSpec("TB-y", "BUY", 1, "LMT", limit_price=D("79.00"))])
        assert exc.value.refusal.reason == RefusalReason.SUBMISSION_COUNT_UNKNOWN
    finally:
        s2.disconnect()


def test_an_experiment_session_is_not_dated(tws, tmp_path):
    from test_ibkr_paper_orders_pure import write_cfg
    cfg = load_order_config(write_cfg(tmp_path, orders="paper-test-2"))
    s = OfflineTestSession(cfg)
    assert s.session_day is None and s.caps is C.PAPER_TEST_2


def test_the_wire_check_refuses_another_days_prefix(tws, path):
    init(path, ("P1",))
    s = OfflineTestSession(load_order_config(path))
    s.connect()
    try:
        from tradingbot.ibkr_orders import session as S
        req = s._proto(s._build([OrderSpec("TB-z", "BUY", 1, "LMT", limit_price=D("79.00"))],
                                [500])[0])
        policy = S._POLICY[s._client.conn._token]
        assert S._wire_check(req, policy) == []
        req.order.orderRef = "paper-tlt-session-20261110:TB-z"
        assert "transmit / orderRef / action" in S._wire_check(req, policy)
    finally:
        s.disconnect()


# --- the session checks and the order of the steps -----------------------------------------------
def test_the_session_checks_come_first_and_pass(tws, path):
    plan = ("P1", "P3")
    init(path, plan)
    with pytest.raises(T.StepRefused, match="session-refusal"):
        step(path, "session-lookups", plan)
    with pytest.raises(T.StepRefused, match="session-refusal"):
        step(path, "P1", plan)
    ev = step(path, "session-refusal", plan)  # Read-Only OFF: order mode starts: not passed
    assert not ev["passed"] and ev["retryable"] and "Read-Only API is OFF" in ev["why_failed"]
    tws.api_settings["readOnlyApi"] = True
    ev = step(path, "session-refusal", plan)
    assert ev["passed"] and ev["order_frames_sent"] == 0
    with pytest.raises(T.StepRefused, match="already passed"):
        step(path, "session-refusal", plan)
    with pytest.raises(T.StepRefused, match="session-lookups"):
        step(path, "P1", plan)
    tws.api_settings["readOnlyApi"] = False
    tws.positions = [("DU9990001", "TLT", 15547841, "1")]  # not flat: refused, repeatable
    ev = step(path, "session-lookups", plan)
    assert not ev["passed"] and ev["result"] == "SESSION_LOOKUPS_NOT_FLAT"
    tws.positions = []
    ev = step(path, "session-lookups", plan)
    assert ev["passed"], ev.get("why_failed")
    assert ev["config_reads"][0]["precautions"] == {"bypassOrderPrecautions": True}
    assert ev["config_reads"][0]["api_settings"]["createApiMessageLogFile"] is True
    assert placed(tws) == 0


def test_the_plan_on_every_command_must_be_the_sealed_one(tws, path):
    plan = ("P1", "P3")
    ready(tws, path, plan)
    for other in (("P3", "P1"), ("P1",), ("P1", "P3", "P4")):
        with pytest.raises(T.StepRefused, match="sealed"):
            step(path, "P1", other)
    with pytest.raises(T.StepRefused, match="not today's"):
        step(path, "P1", plan, day="2026-11-10")
    with pytest.raises(T.StepRefused):
        step(path, "P1", ("P1", "P1"))  # a probe named twice: not a plan at all
    assert placed(tws) == 0


def test_a_probe_not_named_or_out_of_order_or_inside_is_refused(tws, path):
    plan = ("P1", "P7", "P8")
    ready(tws, path, plan)
    with pytest.raises(T.StepRefused, match="not named"):
        step(path, "P5", plan)
    with pytest.raises(T.StepRefused, match="comes after P1"):
        step(path, "P7", plan)
    with pytest.raises(T.StepRefused, match="inside P7"):
        step(path, "P8", plan)
    assert placed(tws) == 0


def test_yesterdays_journal_never_counts_for_today(tws, path):
    plan = ("P1",)
    init(path, plan, day=DAY_DATE - timedelta(days=1))
    with pytest.raises(T.StepRefused, match="not today's"):
        step(path, "session-refusal", plan, day="2026-11-10")
    with pytest.raises(T.StepRefused, match="no usable journal"):
        step(path, "session-refusal", plan)  # today's journal does not exist


@pytest.mark.parametrize(("ny", "needle"), [((15, 0), "at or after 15:00"),
                                            ((16, 5), "at or after 15:00")])
def test_no_probe_starts_at_or_after_15_00(tws, path, ny, needle):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.clock["now"] = MIDDAY.replace(hour=ny[0] + 5, minute=ny[1])  # EST: UTC-5
    with pytest.raises(T.StepRefused, match=needle):
        step(path, "P1", plan)
    assert placed(tws) == 0


def test_a_probe_that_could_run_past_15_45_is_refused(tws, path, monkeypatch):
    plan = ("P1",)
    ready(tws, path, plan)
    monkeypatch.setattr(TP, "FLAT_BY_NEW_YORK", (12, 1))
    with pytest.raises(T.StepRefused, match="flat"):
        step(path, "P1", plan)
    assert placed(tws) == 0


def test_too_few_liquid_hours_left_sends_nothing_and_may_run_again(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.liquid_hours = "20261111:0930-20261111:1230"  # an early close in 30 minutes
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_TOO_LATE" and ev["retryable"] and not ev["halt"]
    assert placed(tws) == 0


def test_the_buy_time_rule_refuses_an_entry_sent_at_15_00(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.clock["now"] = MIDDAY.replace(hour=19, minute=59)  # the start rule: 14:59
    _clock.set_now(MIDDAY.replace(hour=20))  # the session's own clock: 15:00 at the send
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_REFUSED" and ev["retryable"]
    assert "BUY_AFTER_LATEST_TIME" in ev["why_failed"] and placed(tws) == 0


def test_precautions_read_unchecked_refuse_an_order_probe(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.bypass = False
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_PRECAUTIONS_UNCHECKED" and ev["retryable"] and placed(tws) == 0


# --- P1 -------------------------------------------------------------------------------------------
def test_p1_passes_and_records_what_tws_did_to_the_child(tws, path):
    plan = ("P1", "P3")
    ready(tws, path, plan)
    ev = step(path, "P1", plan)
    assert ev["passed"] and ev["result"] == "P1_PASSED", ev.get("why_failed")
    rec = ev["child_on_parent_cancel"]
    assert rec["tws_cancelled_the_child"] and rec["cancelled_by"] == "TWS"
    assert rec["frames_sent_during_wait"] == 0 and rec["wait_seconds"] == T.CHILD_OBSERVE_SECONDS
    assert rec["status_after_wait"] == "Cancelled" and rec["callbacks_within_wait"]
    assert placed(tws) == 2 and ev["submissions_after"] == 2 and clean(tws)
    assert ev["proof"]["child_on_parent_cancel"] == rec and ev["verdict"] == "SHOWN"
    assert [f["event"] for f in ev["frames"]] == ["SENT_PLACE", "SENT_PLACE", "SENT_CANCEL"]
    table = {r["probe"]: r for r in ev["probe_table"]}
    assert table["P1"]["verdict"] == "SHOWN" and table["P3"]["verdict"] == "NOT SHOWN"
    with pytest.raises(T.StepRefused, match="at most once"):
        step(path, "P1", plan)


@pytest.mark.parametrize("mode", ["keep", "late"])
def test_p1_the_runner_cancels_a_child_tws_left_working(tws, path, mode):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.child_on_parent_cancel = mode
    tws.child_cancel_delay = 1.0  # after the observation
    ev = step(path, "P1", plan)
    assert ev["passed"], ev.get("why_failed")
    rec = ev["child_on_parent_cancel"]
    assert not rec["tws_cancelled_the_child"] and rec["cancelled_by"] == "this runner"
    assert rec["frames_sent_during_wait"] == 0
    # the child's cancel came only after the wait
    sent = [f for f in ev["frames"] if f["event"] == "SENT_CANCEL"]
    assert len(sent) == 2 and clean(tws)


def test_p1_waits_before_touching_the_child(tws, path, monkeypatch):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.child_on_parent_cancel = "keep"
    ev = step(path, "P1", plan)
    events = ev["session_diagnostics"]["order_events"]
    child = ev["placed"][1]["order_id"]
    parent = ev["placed"][0]["order_id"]
    p_at = next(e["mono"] for e in events if e["event"] == "orderStatus"
                and e["order_id"] == parent and e["status"] == "Cancelled")
    c_at = next(e["mono"] for e in events if e["event"] == "SENT_CANCEL"
                and e["order_id"] == child)
    assert c_at - p_at >= T.CHILD_OBSERVE_SECONDS


def test_p1_parent_fill_halts_and_leaves_the_stop(tws, path):
    plan = ("P1", "P3")
    ready(tws, path, plan)
    tws.cancel_fills = True
    orig = tws.on["CANCEL_ORDER"]

    def cancel_after_fill(s, conn, req):
        fo = s.orders.get(req.orderId)
        if fo is not None and not fo.order.parentId and fo.status not in ("Filled",):
            s.fill(fo.order_id, 1, 79.0)  # the entry filled before the cancel arrived
        orig(s, conn, req)

    tws.on["CANCEL_ORDER"] = cancel_after_fill
    ev = step(path, "P1", plan)
    assert ev["halt"] and ev["result"] == "P1_UNEXPECTED_FILL"
    assert "This script sends nothing more" in ev["why_failed"]
    stop = ev["placed"][1]["order_id"]
    assert tws.orders[stop].working  # the stop protects the share; never cancelled
    with pytest.raises(T.StepRefused, match="ENDED"):
        step(path, "P3", plan)


def test_p1_parent_cancel_not_confirmed_halts(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.on["CANCEL_ORDER"] = lambda s, c, r: None  # TWS never answers the cancel
    ev = step(path, "P1", plan)
    assert ev["halt"] and ev["result"] == "P1_PARENT_NOT_CONFIRMED_CANCELLED"
    assert placed(tws) == 2 and tws.count("CANCEL_ORDER") == 1  # the child was left alone


def test_p1_child_cancel_not_confirmed_halts(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.child_on_parent_cancel = "keep"
    real = tws.on["CANCEL_ORDER"]

    def cancel(s, conn, req):
        fo = s.orders.get(req.orderId)
        if fo is not None and fo.order.parentId:
            return  # the child's cancel is never answered
        real(s, conn, req)

    tws.on["CANCEL_ORDER"] = cancel
    ev = step(path, "P1", plan)
    assert ev["halt"] and ev["result"] == "P1_CANCEL_NOT_CONFIRMED_BY_READ"


def test_p1_missing_acknowledgement_halts_and_resends_nothing(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.ack_lost = True
    ev = step(path, "P1", plan)
    assert ev["halt"] and ev["result"] == "P1_ACK_UNKNOWN" and placed(tws) == 2
    assert tws.count("CANCEL_ORDER") == 0  # nothing cancelled automatically


def test_p1_no_quote_sends_nothing_and_may_run_again(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.market_data_type = 3
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_NO_USABLE_QUOTE" and ev["retryable"] and placed(tws) == 0
    tws.market_data_type = 1
    assert step(path, "P1", plan)["passed"]


@pytest.mark.parametrize("where", ["place", "cancel", "lookups", "sleep"])
def test_p1_an_exception_at_each_step_halts_with_reads(tws, path, monkeypatch, where):
    plan = ("P1",)
    ready(tws, path, plan)
    boom = RuntimeError(f"boom at {where}")
    if where == "place":
        monkeypatch.setattr(T._Run, "place", lambda self, specs: (_ for _ in ()).throw(boom))
    elif where == "cancel":
        real = OfflineTestSession.cancel

        def cancel(self, oid):
            real(self, oid)
            raise boom

        monkeypatch.setattr(OfflineTestSession, "cancel", cancel)
    elif where == "lookups":
        calls = {"n": 0}
        real_l = T._lookups

        def lookups(s):
            calls["n"] += 1
            if calls["n"] == 2:  # the read after the 5 s
                raise boom
            return real_l(s)

        monkeypatch.setattr(T, "_lookups", lookups)
    else:
        real_sleep = T.time.sleep

        def sleep(sec):
            if sec == T.CHILD_OBSERVE_SECONDS:
                raise boom
            real_sleep(sec)

        monkeypatch.setattr(T.time, "sleep", sleep)
    ev = step(path, "P1", plan)
    if where == "cancel":  # a cancel's own error is recorded; the READ decides (it went through)
        assert ev["passed"] and any("boom" in e["error"] for e in ev["cancel_errors"])
        return
    assert ev["result"] == "P1_INTERRUPTED" and "boom" in ev["error"]
    if where == "place":  # before any frame: nothing sent, may run again
        assert ev["retryable"] and not ev["halt"] and placed(tws) == 0
    else:
        assert ev["halt"] and "This script sends nothing more" in ev["why_failed"]
        assert ev["state"]["position_read"] == "0"  # built from fresh reads


def test_p1_an_interrupt_prints_and_writes_the_evidence_then_propagates(tws, path, monkeypatch,
                                                                       capsys):
    plan = ("P1",)
    ready(tws, path, plan)
    real_sleep = T.time.sleep

    def sleep(sec):
        if sec == T.CHILD_OBSERVE_SECONDS:
            raise KeyboardInterrupt
        real_sleep(sec)

    monkeypatch.setattr(T.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        step(path, "P1", plan)
    err = capsys.readouterr().err
    assert "P1: HALTED - P1_INTERRUPTED" in err and "TWS window, FIRST" in err
    ev = evidence(path, "P1")
    assert ev["halt"] and ev["interrupted"] == "KeyboardInterrupt" and ev["state"]
    cfg = load_order_config(path)
    assert not list(T.evidence_dir(cfg, DAY_DATE).glob("*.running"))
    with pytest.raises(T.StepRefused, match="ENDED"):
        step(path, "P1", plan)


def test_a_probe_that_cannot_connect_sent_nothing_and_may_run_again(tws, path):
    plan = ("P1",)
    ready(tws, path, plan)
    tws.api_settings["socketPort"] = 4001  # TWS answers, but order mode refuses to start
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_INTERRUPTED" and ev["retryable"] and not ev["halt"]
    assert placed(tws) == 0
    tws.api_settings["socketPort"] = 7497
    assert step(path, "P1", plan)["passed"]


def test_a_step_that_never_wrote_its_evidence_ends_the_session(tws, path):
    plan = ("P1", "P3")
    ready(tws, path, plan)
    cfg = load_order_config(path)
    (T.evidence_dir(cfg, DAY_DATE) / "P1.running").write_text("x")
    with pytest.raises(T.StepRefused, match="wrote no evidence"):
        step(path, "P1", plan)


def test_a_wire_refusal_is_a_halt_with_its_evidence(tws, path, monkeypatch):
    plan = ("P1",)
    ready(tws, path, plan)
    from tradingbot.ibkr_orders import session as S

    monkeypatch.setattr(S, "_wire_check", lambda req, policy: ["refused for the test"])
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_INTERRUPTED" and "OrderModeViolation" in ev["error"]
    assert ev["halt"]  # the parent's frame was counted; its outcome is a defect: a halt
    assert tws.count("PLACE_ORDER") == 0


# --- restarts, the cap -------------------------------------------------------------------------------
def test_a_restart_between_probes_continues_the_same_session(tws, path):
    plan = ("P1", "P3", "P5", "P4")
    ready(tws, path, plan)
    assert step(path, "P1", plan)["passed"]
    assert step(path, "P3", plan)["passed"]  # a new process, a new session, the same journal
    ev = step(path, "P5", plan)
    assert ev["passed"] and ev["submissions_before"] == 3 and ev["submissions_after"] == 6
    assert placed(tws) == 6


def test_the_session_cap_of_12_is_a_hard_backstop(tws, path):
    plan = ("P1",)
    init(path, plan)
    cfg = load_order_config(path)
    s = OfflineTestSession(cfg)
    s.connect()
    try:
        for i in range(12):
            snap = s.place([OrderSpec(f"TB-{i}", "BUY", 1, "LMT", limit_price=D("79.00"))])[0]
            s.cancel(snap.order_id)
        with pytest.raises(OrderRefused) as exc:
            s.place([OrderSpec("TB-13", "BUY", 1, "LMT", limit_price=D("79.00"))])
        assert exc.value.refusal.reason == RefusalReason.EXPERIMENT_FINISHED
    finally:
        s.disconnect()
    assert placed(tws) == 12


def test_a_probe_cannot_send_beyond_its_own_worst_case(tws, path, monkeypatch):
    plan = ("P5",)
    ready(tws, path, plan)
    monkeypatch.setattr(T, "P5_ORDERS", 4)  # a defect: a fourth order
    ev = step(path, "P5", plan)
    assert placed(tws) == 3 and ev["halt"] and "ProbeBudgetExceeded" in ev["error"]


def test_a_failed_wire_send_ends_the_session(tws, path, monkeypatch):
    plan = ("P1",)
    ready(tws, path, plan)
    monkeypatch.setattr(OfflineTestSession, "place", lambda self, specs: (_ for _ in ()).throw(
        OrderModeViolation("refused at the wire")))
    ev = step(path, "P1", plan)
    assert ev["result"] == "P1_INTERRUPTED" and ev["retryable"]  # nothing reached the wire


# --- P2 -------------------------------------------------------------------------------------------
def test_p2_reads_the_box_unchecked_and_records_the_acknowledgement(tws, path):
    plan = ("P2",)
    ready(tws, path, plan)
    tws.bypass = False  # the owner unchecked it before P2 connects
    tws.words.append("UNCHECKED")
    ev = step(path, "P2", plan)
    assert ev["passed"] and ev["result"] == "P2_PASSED", ev.get("why_failed")
    assert ev["bypass_as_read"] is False and ev["proof"]["bypass_as_read"] is False
    assert "UNCHECK 'Bypass Order Precautions" in tws.asked[0]
    assert "CHECK 'Bypass Order Precautions" in ev["owner_next"]
    assert placed(tws) == 1 and clean(tws)


@pytest.mark.parametrize(("word", "bypass", "result"), [
    ("", False, "P2_OWNER_DID_NOT_CONFIRM"), ("yes", False, "P2_OWNER_DID_NOT_CONFIRM"),
    ("UNCHECKED", True, "P2_PRECAUTIONS_NOT_UNCHECKED_AS_READ"),
    ("UNCHECKED", None, "P2_PRECAUTIONS_NOT_UNCHECKED_AS_READ")])
def test_p2_never_takes_the_owners_word_for_the_box(tws, path, word, bypass, result):
    plan = ("P2",)
    ready(tws, path, plan)
    tws.bypass = bypass
    tws.words.append(word)
    n = len(tws.connections)
    ev = step(path, "P2", plan)
    assert ev["result"] == result and ev["retryable"] and placed(tws) == 0
    if result == "P2_OWNER_DID_NOT_CONFIRM":
        assert len(tws.connections) == n  # nothing connected


def test_p2_no_acknowledgement_with_the_box_unchecked_is_a_halt(tws, path):
    plan = ("P2", "P1")
    ready(tws, path, plan)
    tws.bypass = False
    tws.ack_lost = True
    tws.words.append("UNCHECKED")
    ev = step(path, "P2", plan)
    assert ev["halt"] and ev["result"] == "P2_ACK_UNKNOWN" and ev["verdict"] == "FAILED"
    assert "dialog about this order" in ev["why_failed"] and placed(tws) == 1
    assert tws.count("CANCEL_ORDER") == 0
    with pytest.raises(T.StepRefused, match="ENDED"):
        step(path, "P1", plan)


# --- P3 -------------------------------------------------------------------------------------------
def test_p3_cancels_its_order_by_reference_after_a_reconnect(tws, path):
    plan = ("P3",)
    ready(tws, path, plan)
    n = len(tws.connections)
    ev = step(path, "P3", plan)
    assert ev["passed"] and ev["result"] == "P3_PASSED", ev.get("why_failed")
    assert len(tws.connections) == n + 2  # the first session, then the reconnect
    assert ev["after_reconnect"]["by_reference"]["own"]
    assert ev["cancel_by_reference"]["same_id"] and placed(tws) == 1 and clean(tws)
    assert ev["before_disconnect"]["maintain_and_resubmit_on_reconnect"] is True


def test_p3_a_row_without_this_clients_id_is_a_halt_naming_the_order(tws, path):
    plan = ("P3",)
    ready(tws, path, plan)
    tws.strip_client_id_on_reconnect = True
    ev = step(path, "P3", plan)
    assert ev["halt"] and ev["result"] == "P3_NOT_OWN_AFTER_RECONNECT"
    oid = tws.by_ref("TB-P3").order_id
    assert f"CANCEL ORDER {oid}" in ev["why_failed"] and tws.orders[oid].working


def test_p3_an_order_tws_cancelled_at_the_disconnect_is_not_shown(tws, path):
    plan = ("P3",)
    ready(tws, path, plan)
    tws.cancel_on_disconnect = True
    ev = step(path, "P3", plan)
    assert ev["result"] == "P3_NOT_WORKING_AFTER_RECONNECT" and ev["verdict"] == "NOT SHOWN"
    assert not ev["halt"] and clean(tws) and tws.count("CANCEL_ORDER") == 0


def test_p3_an_order_found_nowhere_is_a_halt(tws, path):
    plan = ("P3",)
    ready(tws, path, plan)
    tws.vanish_on_disconnect = True
    ev = step(path, "P3", plan)
    assert ev["halt"] and ev["result"] == "P3_ORDER_NOT_FOUND_AFTER_RECONNECT"


def test_p3_the_reconnect_failing_is_a_halt_from_memory(tws, path, monkeypatch):
    plan = ("P3",)
    ready(tws, path, plan)
    calls = {"n": 0}
    real = T._Run.connect

    def connect(self):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionRefusedError("TWS is gone")
        return real(self)

    monkeypatch.setattr(T._Run, "connect", connect)
    ev = step(path, "P3", plan)
    assert ev["halt"] and ev["result"] == "P3_INTERRUPTED"
    assert "TB-P3" in ev["why_failed"] and "CANCEL ANY OF THEM" in ev["why_failed"]


# --- P5 -------------------------------------------------------------------------------------------
def test_p5_reads_each_order_back_at_once_and_at_one_second(tws, path):
    plan = ("P5",)
    ready(tws, path, plan)
    ev = step(path, "P5", plan)
    assert ev["passed"] and ev["result"] == "P5_PASSED", ev.get("why_failed")
    assert len(ev["read_backs"]) == 3 and placed(tws) == 3 and clean(tws)
    for r in ev["read_backs"]:
        assert r["at_once"]["in_broker_answer"] and r["at_one_second"]["in_broker_answer"]
        assert r["at_one_second"]["issued_seconds_after_send"] >= T.P5_SECOND_READ_SECONDS


def test_p5_an_order_only_in_the_sessions_state_is_recorded_as_such(tws, path):
    plan = ("P5",)
    ready(tws, path, plan)
    tws.invisible = True  # accepted, but no view shows it yet
    tws.ack_lost = False
    ev = step(path, "P5", plan)
    # an order the broker never shows cannot be acknowledged: the first is a halt
    assert ev["halt"] and placed(tws) == 1


def test_p5_a_refusal_after_the_first_order_ends_the_probe_failed_not_halted(tws, path,
                                                                            monkeypatch):
    plan = ("P5",)
    ready(tws, path, plan)
    real = T._Run.place
    calls = {"n": 0}

    def place(self, specs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OrderRefused(type("R", (), {"reason": RefusalReason.POSITION_CAP,
                                              "detail": "test"})())
        return real(self, specs)

    monkeypatch.setattr(T._Run, "place", place)
    ev = step(path, "P5", plan)
    assert ev["result"] == "P5_REFUSED" and not ev["halt"] and not ev["retryable"]
    assert placed(tws) == 1 and clean(tws)


# --- P4 -------------------------------------------------------------------------------------------
def test_p4_reads_every_row_at_the_end_and_again_an_hour_later(tws, path):
    plan = ("P1", "P3", "P4")
    ready(tws, path, plan)
    assert step(path, "P1", plan)["passed"]
    assert step(path, "P3", plan)["passed"]
    ev = step(path, "P4", plan)
    assert ev["passed"] and ev["result"] == "P4_FIRST_READ_COMPLETE", ev.get("why_failed")
    assert set(ev["p4"]["orders"]) == {str(o.order_id) for o in tws.orders.values()}
    assert all(o["shown"] for o in ev["p4"]["orders"].values())
    row = {r["probe"]: r for r in ev["probe_table"]}["P4"]
    assert row["verdict"] == "NOT SHOWN" and "not made yet" in row["second_read"]
    with pytest.raises(T.StepRefused, match="second read is due"):
        step(path, "P4", plan)
    tws.clock["now"] = MIDDAY + timedelta(minutes=61)
    ev2 = step(path, "P4", plan)
    assert ev2["step"] == "P4-second-read" and ev2["passed"] and ev2["result"] == "P4_PASSED"
    assert ev2["proof"]["lost_since_first"] == []
    assert {r["probe"]: r for r in ev2["probe_table"]}["P4"]["verdict"] == "SHOWN"
    with pytest.raises(T.StepRefused, match="both its reads"):
        step(path, "P4", plan)
    assert placed(tws) == 3


def test_p4_a_row_lost_by_the_second_read_fails(tws, path):
    plan = ("P1", "P4")
    ready(tws, path, plan)
    assert step(path, "P1", plan)["passed"]
    assert step(path, "P4", plan)["passed"]
    tws.orders.clear()  # TWS no longer lists the day's orders
    tws.clock["now"] = MIDDAY + timedelta(minutes=61)
    ev = step(path, "P4", plan)
    assert ev["result"] == "P4_SECOND_READ_INCOMPLETE" and ev["verdict"] == "FAILED"
    assert ev["proof"]["lost_since_first"]


def test_p4_not_flat_is_a_halt(tws, path):
    plan = ("P4",)
    ready(tws, path, plan)
    tws.positions = [("DU9990001", "TLT", 15547841, "1")]
    ev = step(path, "P4", plan)
    assert ev["halt"] and ev["result"] == "P4_NOT_FLAT"


# --- P6 -------------------------------------------------------------------------------------------
def test_p6_sees_the_order_by_hand_cannot_cancel_it_and_sends_nothing(tws, path):
    plan = ("P6",)
    ready(tws, path, plan)

    def on_ask(prompt):
        if "place BY HAND" in prompt:
            tws.place_by_hand(79.29)
        elif "cancel that order BY HAND" in prompt:
            tws.cancel_by_hand()

    tws.on_ask = on_ask
    tws.words.extend(["PLACED", "CANCELLED"])
    ev = step(path, "P6", plan)
    assert ev["passed"] and ev["result"] == "P6_PASSED", ev.get("why_failed")
    p = ev["proof"]
    assert len(p["seen_in_open_orders"]) == 1 and not p["seen_in_open_orders"][0]["own"]
    assert p["bot_frames_sent"] == 0 and tws.count("CANCEL_ORDER") == 0
    assert p["bot_cancel"][0]["refused"].startswith("OrderNotWorking")
    assert p["completed_api_only_foreign_rows"] == []  # apiOnly: the order by hand is not there
    assert len(p["completed_with_manual_foreign_rows"]) == 1
    assert placed(tws) == 0 and clean(tws)


def test_p6_an_order_by_hand_never_seen_fails(tws, path):
    plan = ("P6",)
    ready(tws, path, plan)
    tws.words.extend(["PLACED", "CANCELLED"])  # he said so, but there is nothing
    ev = step(path, "P6", plan)
    assert ev["result"] == "P6_NOT_SEEN" and ev["verdict"] == "FAILED" and not ev["halt"]


def test_p6_an_order_by_hand_left_working_is_a_halt(tws, path):
    plan = ("P6",)
    ready(tws, path, plan)
    tws.on_ask = lambda prompt: tws.place_by_hand(79.29) if "place BY HAND" in prompt else None
    tws.words.extend(["PLACED", "CANCELLED"])
    ev = step(path, "P6", plan)
    assert ev["halt"] and ev["result"] == "P6_MANUAL_ORDER_STILL_WORKING"
    assert "CANCEL IT IN THE TWS WINDOW AT ONCE" in ev["why_failed"]


def test_p6_the_owner_declining_sends_nothing_and_may_run_again(tws, path):
    plan = ("P6",)
    ready(tws, path, plan)
    tws.words.append("no")
    ev = step(path, "P6", plan)
    assert ev["result"] == "P6_NOT_PLACED" and ev["retryable"]


def test_p6_an_exception_after_the_order_by_hand_is_a_halt(tws, path, monkeypatch):
    plan = ("P6",)
    ready(tws, path, plan)
    tws.on_ask = lambda prompt: tws.place_by_hand(79.29) if "place BY HAND" in prompt else None
    tws.words.append("PLACED")
    calls = {"n": 0}
    real = OfflineTestSession.executions

    def executions(self, **kw):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("boom")
        return real(self, **kw)

    monkeypatch.setattr(OfflineTestSession, "executions", executions)
    ev = step(path, "P6", plan)
    assert ev["halt"] and ev["result"] in ("P6_INTERRUPTED", "P6_MANUAL_ORDER_STILL_WORKING")


# --- P9 -------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("ended", "unknown", "differs"), [
    ("161", "10147", "YES"), ("10147", "10147", "NO"), ("none", "10147", "YES"),
    ("none", "none", "NO")])
def test_p9_records_the_answers_to_a_cancel_of_an_ended_order(tws, path, ended, unknown, differs):
    plan = ("P9",)
    ready(tws, path, plan)
    tws.ended_cancel_answer, tws.unknown_cancel_answer = ended, unknown
    ev = step(path, "P9", plan)
    assert ev["passed"] and ev["result"] == "P9_PASSED", ev.get("why_failed")
    lines = ev["p9_lines"]
    key = "a cancel of an ended order is answered differently from a cancel of an unknown order"
    assert lines[key]["answer"] == differs
    relisted = lines["an ended order was listed as working again by a read"]
    assert relisted["answer"] == f"NO in {2 * T.P9_READS} reads"
    c = ev["cancels"]
    assert [r["label"] for r in c] == ["ended order, same session", "unused order id (control)",
                                       "ended order, after a reconnect"]
    assert all(r["sent"] and r["count_unchanged"] for r in c)
    if ended == "161":
        assert [a["code"] for a in c[0]["answers"]] == [161]
        assert c[0]["answers"][0]["message"] == TEXT_161
    if ended == "none":
        assert c[0]["answers"] == [] and not c[0]["answered"]
    assert c[1]["order_id"] == ev["control_order_id"]
    assert c[1]["order_id"] not in tws.orders  # the control: an id that never existed
    # the terminal row of the ended order: the same id, Cancelled, nothing filled
    rows = c[0]["reads"][0]["completed_rows"]
    assert rows and rows[0]["status"] == "Cancelled" and rows[0]["filled"] == "0"
    assert placed(tws) == 1 and tws.count("CANCEL_ORDER") == 4 and clean(tws)
    assert ev["submissions_after"] == 1
    row = {r["probe"]: r for r in ev["probe_table"]}["P9"]
    assert row["lines"][key] == differs


def test_p9_an_ended_order_listed_as_working_again_is_recorded(tws, path):
    plan = ("P9",)
    ready(tws, path, plan)
    tws.relist_ended = True
    ev = step(path, "P9", plan)
    relisted = ev["p9_lines"]["an ended order was listed as working again by a read"]
    assert relisted["answer"] == "YES" and relisted["where"][0]["read"] == 1
    assert relisted["where"][0]["rows"][0]["raw_status"] == "PreSubmitted"
    assert ev["passed"] and clean(tws)


def test_p9_a_cancel_never_reaches_the_journal_or_the_guard(tws, path, monkeypatch):
    plan = ("P9",)
    ready(tws, path, plan)
    from tradingbot.ibkr_orders import session as S
    calls = []
    real = S.order_guard
    monkeypatch.setattr(S, "order_guard", lambda o, c: calls.append(o.order_id) or real(o, c))
    ev = step(path, "P9", plan)
    assert ev["passed"] and len(calls) == 2  # the one order: the guard and its re-check
    cfg = load_order_config(path)
    lines = journal_paths(cfg.state_dir, C.daily_caps(cfg.experiment, DAY_DATE).name)[0]
    assert len(lines.read_text().splitlines()) == 2  # the header and the one order


def test_p9_a_refused_or_failed_record_fails_the_probe(tws, path, monkeypatch):
    plan = ("P9",)
    ready(tws, path, plan)
    real = OfflineTestSession.cancel_ended
    calls = {"n": 0}

    def cancel_ended(self, oid):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("not sent")
        return real(self, oid)

    monkeypatch.setattr(OfflineTestSession, "cancel_ended", cancel_ended)
    ev = step(path, "P9", plan)
    assert ev["result"] == "P9_RECORD_INCOMPLETE" and ev["verdict"] == "FAILED"
    key = "a cancel of an ended order is answered differently from a cancel of an unknown order"
    assert ev["p9_lines"][key]["answer"] == "NOT SHOWN"


def test_cancel_ended_refuses_a_working_order(tws, path):
    init(path, ("P9",))
    s = OfflineTestSession(load_order_config(path))
    s.connect()
    try:
        snap = s.place([OrderSpec("TB-w", "BUY", 1, "LMT", limit_price=D("79.00"))])[0]
        frames = s.order_frames_sent
        from tradingbot.ibkr_orders.records import OrderNotWorking
        with pytest.raises(OrderNotWorking):
            s.cancel_ended(snap.order_id)  # working: never through this path
        with pytest.raises(OrderNotWorking):
            s.cancel_ended(snap.order_id + 50)  # neither ended nor an allocated unused id
        assert s.order_frames_sent == frames
        s.cancel(snap.order_id)
        s.cancel_ended(snap.order_id)  # ended: one frame, never counted
        assert s.order_frames_sent == frames + 2 and s.submissions_used == 1
    finally:
        s.disconnect()


# --- abort ------------------------------------------------------------------------------------------
def test_abort_when_flat_cancels_this_clients_orders(tws, path):
    init(path, ("P1",))
    s = OfflineTestSession(load_order_config(path))
    s.connect()
    s.place([OrderSpec("TB-a", "BUY", 1, "LMT", limit_price=D("79.00"))])
    s.disconnect()
    ev, _ = T.run_abort(path)
    assert ev["passed"] and ev["result"] == "ABORT_DONE" and clean(tws)


def test_abort_never_cancels_the_stop_of_a_held_share(tws, path):
    init(path, ("P7",))
    s = OfflineTestSession(load_order_config(path))
    s.connect()
    s.place([OrderSpec("TB-b", "BUY", 1, "LMT", limit_price=D("88.11")),
             OrderSpec("TB-b.STP", "SELL", 1, "STP", stop_price=D("87.11"))])
    s.disconnect()
    assert tws.tlt() == 1
    ev, _ = T.run_abort(path)
    assert ev["result"] == "ABORT_STOP_LEFT_WORKING" and ev["halt"]
    stop = tws.by_ref("TB-b.STP")
    assert stop.working and "the moment your sale shows Filled, cancel this session's TLT stop" \
        in ev["why_failed"]
    assert "run abort at once" not in ev["why_failed"]


def test_abort_that_cannot_read_the_orders_cancels_nothing(tws, path, monkeypatch):
    init(path, ("P1",))
    real = OfflineTestSession.open_orders
    calls = {"n": 0}

    def open_orders(self, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("read failed")
        return real(self, **kw)

    monkeypatch.setattr(OfflineTestSession, "open_orders", open_orders)
    ev, _ = T.run_abort(path)
    assert ev["result"] == "ABORT_ORDERS_NOT_READ" and tws.count("CANCEL_ORDER") == 0


# --- an exception and an interrupt in every probe ------------------------------------------------
ORDER_PROBES = {"P1": 2, "P2": 1, "P3": 1, "P5": 1, "P9": 1}  # frames placed before the failure


def _arm(tws, probe):
    if probe == "P2":
        tws.bypass = False
        tws.words.append("UNCHECKED")


@pytest.mark.parametrize("probe", sorted(ORDER_PROBES))
@pytest.mark.parametrize("kind", [RuntimeError, KeyboardInterrupt])
def test_every_order_probe_ends_in_a_halt_on_an_exception_or_interrupt_after_its_order(
        tws, path, monkeypatch, capsys, probe, kind):
    plan = (probe,)
    ready(tws, path, plan)
    _arm(tws, probe)

    def boom(s, oids):  # the first confirming read after the probe's first order
        raise kind("boom")

    monkeypatch.setattr(T, "_cancelled_confirmed", boom)
    if kind is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            step(path, probe, plan)
        assert f"{probe}: HALTED - {probe}_INTERRUPTED" in capsys.readouterr().err
        ev = evidence(path, probe)
        assert ev["interrupted"] == "KeyboardInterrupt"
    else:
        ev = step(path, probe, plan)
        assert "boom" in ev["error"]
    assert ev["halt"] and ev["result"] == f"{probe}_INTERRUPTED"
    assert placed(tws) == ORDER_PROBES[probe] and "This script sends nothing more" in \
        ev["why_failed"]
    assert ev["state"]["position_read"] == "0"  # the message is built from fresh reads
    with pytest.raises(T.StepRefused, match="ENDED"):
        step(path, probe, plan)


@pytest.mark.parametrize("kind", [RuntimeError, KeyboardInterrupt])
def test_p4_an_exception_or_interrupt_in_its_reads_sent_nothing_and_may_run_again(
        tws, path, monkeypatch, kind):
    plan = ("P4",)
    ready(tws, path, plan)
    real = T._p4_reads
    once = {"done": False}

    def reads(run, s):
        if not once["done"]:
            once["done"] = True
            raise kind("boom")
        return real(run, s)

    monkeypatch.setattr(T, "_p4_reads", reads)
    if kind is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            step(path, "P4", plan)
        ev = evidence(path, "P4")
    else:
        ev = step(path, "P4", plan)
    assert ev["result"] == "P4_INTERRUPTED" and ev["retryable"] and not ev["halt"]
    assert step(path, "P4", plan)["passed"]  # the session is not ended: P4 runs again


def test_p9_the_reconnected_session_records_its_own_answer(tws, path):
    plan = ("P9",)
    ready(tws, path, plan)
    n = len(tws.connections)
    ev = step(path, "P9", plan)
    assert len(tws.connections) == n + 2
    third = ev["cancels"][2]
    assert third["label"] == "ended order, after a reconnect" and third["sent"]
    assert [a["code"] for a in third["answers"]] == [161]
    assert third["reads"][0]["completed_rows"][0]["status"] == "Cancelled"


def test_every_ending_literal_is_listed():
    import re
    from pathlib import Path
    src = Path(T.__file__).read_text()
    found = set(re.findall(r'"((?:P\d|SESSION_[A-Z]+|ABORT)_[A-Z_]+)"', src))
    found -= {f"P{n}_PASSED" for n in range(1, 10)} | {"SESSION_REFUSAL_PASSED",
                                                         "SESSION_LOOKUPS_PASSED", "ABORT_DONE",
                                                         "P4_FIRST_READ_COMPLETE"}
    assert found <= T.ENDINGS, found - T.ENDINGS


# --- the rules that only a failing side can show ---------------------------------------------------
def test_an_ending_that_does_not_read_flat_is_a_halt_whatever_the_probe_said(tws, path):
    plan = ("P1", "P3")
    ready(tws, path, plan)
    tws.positions = [("DU9990001", "TLT", 15547841, "1")]  # bought by hand after the lookups
    ev = step(path, "P1", plan)
    assert ev["halt"] and ev["result"] == "P1_NOT_FLAT_AT_END" and placed(tws) == 0
    assert "do not show the account flat" in ev["why_failed"]
    with pytest.raises(T.StepRefused, match="ENDED"):
        step(path, "P3", plan)


def test_p6_a_bot_cancel_that_is_not_refused_fails_p6(tws, path, monkeypatch):
    plan = ("P6",)
    ready(tws, path, plan)

    def on_ask(prompt):
        if "place BY HAND" in prompt:
            tws.place_by_hand(79.29)
        elif "cancel that order BY HAND" in prompt:
            tws.cancel_by_hand()

    tws.on_ask = on_ask
    tws.words.extend(["PLACED", "CANCELLED"])
    monkeypatch.setattr(OfflineTestSession, "cancel", lambda self, oid: None)  # a defect
    ev = step(path, "P6", plan)
    assert ev["result"] == "P6_FAILED" and ev["verdict"] == "FAILED"


def test_p9_a_cancel_that_changed_the_count_fails_the_record(tws, path, monkeypatch):
    plan = ("P9",)
    ready(tws, path, plan)
    real = OfflineTestSession.cancel_ended

    def counted(self, oid):  # a defect: the cancel journaled as a submission
        real(self, oid)
        self._counter.record(order_id=oid, order_ref="x", kind="MODIFY", action="BUY",
                             quantity=D(1), order_type="LMT", limit_price=D("1"),
                             stop_price=None, parent_id=0)

    monkeypatch.setattr(OfflineTestSession, "cancel_ended", counted)
    ev = step(path, "P9", plan)
    assert ev["result"] == "P9_RECORD_INCOMPLETE"
    assert not ev["cancels"][0]["count_unchanged"]
