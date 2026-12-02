"""P7 (a stop that really fires) with P8 (position reads 5 s apart inside its hold), on the fake
transport: the pass, every ending, the fallback close, the hazard handling, an exception at each
step and an interrupt. EVERY way out ends flat with nothing working or in a halt whose message is
built from fresh reads (or, when no read is possible, from memory) and tells the owner what to do
in TWS first. No socket is opened. Invented data only."""
from __future__ import annotations

import threading
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_paper_testing import OfflineTestSession
from _ibkr_tlt_testing import DAY_DATE, evidence, make_cfg, make_tws, placed, ready, step

from tradingbot.execution.broker import OrderStatus
from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders import tlt_session as T
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.session import _Track

D = Decimal
PLAN = ("P7", "P8")
FIRST = "This script sends nothing more. In the TWS window, FIRST"


@pytest.fixture
def tws(monkeypatch):
    return make_tws(monkeypatch)


@pytest.fixture
def path(tmp_path):
    return make_cfg(tmp_path)


def fire_on_move(tws, delay: float = 0.05) -> None:
    """The moved stop fires: a print at or under its new level, ``delay`` s after the move."""
    real = tws.on["PLACE_ORDER"]

    def place(s, conn, req):
        existing = s.orders.get(req.orderId)
        real(s, conn, req)
        if existing is not None and req.order.orderType == "STP":
            threading.Timer(delay, lambda: s.fill(req.orderId, 1, req.order.auxPrice)).start()

    tws.on["PLACE_ORDER"] = place


def stop_of(tws):
    return tws.by_ref("TB-P7.STP")


def flat(tws) -> bool:
    return tws.tlt() == 0 and not tws.working_ids()


# --- the arithmetic ------------------------------------------------------------------------------
def test_p7_at_worst_holds_a_share_under_five_minutes_and_sends_five():
    # the production constants (no fixture patches them here)
    assert T._p7_worst_hold_seconds() < TP.MAX_HOLD_SECONDS == 300
    assert (T.HOLD_SECONDS, T.FIRE_WAIT_SECONDS, T.P8_INTERVAL_SECONDS, T.P8_READS) == (
        30.0, 20.0, 5.0, 6)
    # bracket 2 + move 1 + close 1 + the stop placed again 1
    assert TP.PROBES["P7"].worst_case == 2 + 1 + 1 + 1 == 5


# --- the pass --------------------------------------------------------------------------------------
def test_p7_the_moved_stop_fires_and_the_end_is_flat_and_reconciled(tws, path):
    ready(tws, path, PLAN)
    fire_on_move(tws)
    ev = step(path, "P7", PLAN)
    assert ev["passed"] and ev["result"] == "P7_PASSED", ev.get("why_failed")
    fire = ev["fire"]
    assert fire["when"] == "after the move" and fire["fill_seconds_after_move"] is not None
    assert fire["stop_execution"]["price"] == "88.09"  # one tick under the bid of 88.10
    assert fire["entry_execution"]["price"] == "88.11"  # the ask
    assert fire["completed"] == {str(ev["orders"]["entry"]): "Filled",
                                 str(ev["orders"]["stop"]): "Filled"}
    assert fire["reconcile"]["clean"] and placed(tws) == 3 and flat(tws)
    assert ev["move"]["outcome"] == "applied" and ev["move"]["level"] == "88.09"
    assert ev["move"]["acknowledged_seconds_after_send"] is not None
    assert ev["protection_after_fill"]["ok"] and ev["protection_after_hold"]["ok"]
    # P8 inside the hold
    p8 = evidence(path, "P8")
    assert p8["verdict"] == "SHOWN" and p8["inside"] == "P7" and len(p8["proof"]["reads"]) == 6
    reads = p8["proof"]["reads"]
    assert [r["scheduled_seconds"] for r in reads] == [k * T.P8_INTERVAL_SECONDS for k in range(6)]
    assert all(r["one_and_agree"] and r["latency_seconds"] >= 0 for r in reads)
    table = {r["probe"]: r for r in ev["probe_table"]}
    assert table["P7"]["verdict"] == "SHOWN" and table["P8"]["verdict"] == "SHOWN"
    with pytest.raises(T.StepRefused, match="at most once"):
        step(path, "P7", PLAN)


def test_p7_without_p8_reads_nothing_in_the_hold(tws, path):
    ready(tws, path, ("P7",))
    fire_on_move(tws)
    ev = step(path, "P7", ("P7",))
    assert ev["passed"] and ev["p8"]["reads"] == [] and evidence(path, "P8") is None


def test_p7_a_stop_that_fires_during_the_hold_passes_and_p8_is_not_shown(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["REQ_POSITIONS"]
    n = {"k": 0}

    def positions(s, conn, req):
        real(s, conn, req)
        n["k"] += 1
        if n["k"] == 8:  # a few reads into the hold: the market falls through the stop
            st = stop_of(s)
            threading.Timer(0.02, lambda: s.fill(st.order_id, 1, st.order.auxPrice)).start()

    tws.on["REQ_POSITIONS"] = positions
    ev = step(path, "P7", PLAN)
    assert ev["passed"] and ev["fire"]["when"] == "during the hold", ev.get("why_failed")
    assert placed(tws) == 2 and flat(tws)
    assert evidence(path, "P8")["verdict"] == "NOT SHOWN"


# --- the fallback ---------------------------------------------------------------------------------
def test_p7_no_fire_the_fallback_close_ends_flat_not_shown(tws, path):
    ready(tws, path, PLAN)
    ev = step(path, "P7", PLAN)
    assert ev["result"] == "P7_STOP_DID_NOT_FIRE" and ev["verdict"] == "NOT SHOWN"
    assert not ev["halt"] and not ev["passed"] and flat(tws)
    assert ev["fallback"]["close"] == "filled" and ev["fallback"]["stop_as_read"][
        "completed_status"] == "Cancelled"
    assert placed(tws) == 4  # bracket 2, move 1, close 1
    # the stop was cancelled and confirmed BEFORE the close was sent
    frames = [(f["event"], f["order_id"]) for f in ev["frames"]]
    stop = ev["orders"]["stop"]
    close = tws.by_ref("TB-P7.CLOSE").order_id
    assert frames.index(("SENT_CANCEL", stop)) < frames.index(("SENT_PLACE", close))


def test_p7_the_close_not_filling_restores_the_stop_and_halts_at_five(tws, path):
    ready(tws, path, PLAN)
    tws.no_fill_refs = {"TB-P7.CLOSE"}
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_CLOSE_NOT_FILLED", ev.get("why_failed")
    assert placed(tws) == 5 == TP.PROBES["P7"].worst_case  # the worst case, exactly
    restored = tws.by_ref("TB-P7.STP2")
    assert restored.working and D(str(restored.order.auxPrice)) == D("87.11")  # its first level
    assert not restored.order.parentId and tws.tlt() == 1
    assert FIRST in ev["why_failed"] and "HELD" in ev["why_failed"]
    assert "Protective stop working" in ev["why_failed"]  # built from the fresh reads


def test_p7_no_quote_for_the_close_leaves_the_stop_and_halts(tws, path, monkeypatch):
    ready(tws, path, PLAN)
    real = T._tlt_quote
    calls = {"n": 0}

    def quote(s, stop=None):
        calls["n"] += 1
        return real(s, stop) if calls["n"] < 3 else (None, [{"usable": False}])

    monkeypatch.setattr(T, "_tlt_quote", quote)
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_CLOSE_NO_QUOTE"
    assert stop_of(tws).working and tws.tlt() == 1 and placed(tws) == 3
    assert tws.count("CANCEL_ORDER") == 0  # no protection removed without a price


def test_p7_the_stop_firing_during_the_fallbacks_quote_read_is_the_fire(tws, path, monkeypatch):
    ready(tws, path, PLAN)
    real = T._tlt_quote
    calls = {"n": 0}

    def quote(s, stop=None):
        calls["n"] += 1
        if calls["n"] == 3:  # the fallback's read: the stop fires now, as the session sees it
            st = stop_of(tws)
            tws.fill(st.order_id, 1, st.order.auxPrice)
            assert T._until(lambda: T._filled(s, st.order_id) > 0, 10.0)
        return real(s, stop)

    monkeypatch.setattr(T, "_tlt_quote", quote)
    ev = step(path, "P7", PLAN)
    assert ev["passed"] and ev["fire"]["when"] == "during the fallback's quote read", (
        ev["result"], ev.get("fire"), ev.get("why_failed"))
    assert flat(tws) and tws.count("CANCEL_ORDER") == 0


def test_p7_the_stops_cancel_not_confirmed_halts_before_any_close(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["CANCEL_ORDER"]
    tws.on["CANCEL_ORDER"] = lambda s, c, r: None if s.orders.get(r.orderId) is stop_of(s) \
        else real(s, c, r)
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_STOP_CANCEL_NOT_CONFIRMED"
    assert placed(tws) == 3  # no close beside a stop that may still work


def test_p7_a_close_of_unknown_outcome_halts_and_places_nothing_beside_it(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["PLACE_ORDER"]

    def place(s, conn, req):
        if req.order.orderRef.endswith("TB-P7.CLOSE"):
            s.ack_lost = True
        real(s, conn, req)

    tws.on["PLACE_ORDER"] = place
    tws.no_fill_refs = {"TB-P7.CLOSE"}
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_CLOSE_OUTCOME_UNKNOWN"
    assert placed(tws) == 4 and "MAY STILL BE WORKING" in ev["why_failed"]


def test_p7_a_refused_close_restores_the_stop_and_halts(tws, path, monkeypatch):
    ready(tws, path, PLAN)
    real = T._Run.place

    def place(self, specs):
        if specs[0].order_ref == "TB-P7.CLOSE":
            from tradingbot.ibkr_orders.guard import Refusal, RefusalReason
            from tradingbot.ibkr_orders.records import OrderRefused
            raise OrderRefused(Refusal(RefusalReason.NOTIONAL_CAP, "test"))
        return real(self, specs)

    monkeypatch.setattr(T._Run, "place", place)
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_CLOSE_REFUSED"
    assert tws.by_ref("TB-P7.STP2").working and tws.tlt() == 1


def test_p7_the_stop_not_restored_is_a_halt_saying_possibly_unprotected(tws, path):
    ready(tws, path, PLAN)
    tws.no_fill_refs = {"TB-P7.CLOSE"}
    tws.reject_refs = {"TB-P7.STP2": (201, "Order rejected - reason: test")}
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_PROTECTION_NOT_RESTORED"
    assert "POSSIBLY UNPROTECTED" in ev["why_failed"] and placed(tws) == 5


# --- the endings before the hold ---------------------------------------------------------------
def test_p7_an_entry_that_does_not_fill_is_cancelled_and_not_shown(tws, path):
    ready(tws, path, PLAN)
    tws.no_fill_refs = {"TB-P7"}
    ev = step(path, "P7", PLAN)
    assert ev["result"] == "P7_ENTRY_NOT_FILLED" and ev["verdict"] == "NOT SHOWN"
    assert not ev["halt"] and flat(tws) and placed(tws) == 2
    assert evidence(path, "P8")["verdict"] == "NOT SHOWN"


def test_p7_no_quote_before_the_entry_sends_nothing(tws, path):
    ready(tws, path, PLAN)
    tws.market_data_type = 3
    ev = step(path, "P7", PLAN)
    assert ev["result"] == "P7_NO_USABLE_QUOTE" and ev["retryable"] and placed(tws) == 0
    assert evidence(path, "P8") is None  # P8 not run: it runs with P7 when P7 runs


def test_p7_protection_not_shown_after_the_fill_goes_to_the_fallback(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["REQ_ALL_OPEN_ORDERS"]

    def open_orders(s, conn, req):  # the broker's answer never lists the stop
        hidden = [o for o in s.orders.values() if o.order.orderType == "STP" and o.working]
        for o in hidden:
            o.hidden = True
        try:
            real(s, conn, req)
        finally:
            for o in hidden:
                o.hidden = False

    tws.on["REQ_ALL_OPEN_ORDERS"] = open_orders
    ev = step(path, "P7", PLAN)
    assert ev["fallback"]["why"] == "P7_PROTECTION_UNCONFIRMED"
    assert ev["result"] == "P7_PROTECTION_UNCONFIRMED" and flat(tws)


def test_p7_a_position_disagreement_after_the_fill_halts(tws, path):
    ready(tws, path, PLAN)
    tws.positions_lag = True  # the read stays 0 while the own fills say 1
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_POSITION_DISAGREEMENT"
    assert stop_of(tws).working  # the stop is left as it is


def test_p7_a_missing_acknowledgement_of_the_bracket_halts(tws, path):
    ready(tws, path, PLAN)
    tws.ack_lost, tws.autofill = True, False
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_ACK_UNKNOWN" and placed(tws) == 2
    assert tws.count("CANCEL_ORDER") == 0  # nothing cancelled automatically


def test_p7_a_bracket_not_acknowledged_by_callback_is_cancelled_and_confirmed(tws, path):
    ready(tws, path, PLAN)
    tws.autofill = False
    real = tws.announce

    def announce(fo):  # the open-order message only: no order status naming this client
        tws.push(tws._open(fo))

    tws.announce = announce
    ev = step(path, "P7", PLAN)
    tws.announce = real
    assert ev["result"] == "P7_ACK_NOT_BY_CALLBACK" and ev["verdict"] == "FAILED"
    assert not ev["halt"] and flat(tws) and placed(tws) == 2
    assert not any(r["ok"] for r in ev["callback_ack"].values())


def test_p7_an_entry_filled_with_its_stop_unacknowledged_is_a_partial_bracket_halt(tws, path):
    ready(tws, path, PLAN)
    tws.ack_lost = True  # no acknowledgement, but the entry's execution arrives
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED"
    assert FIRST in ev["why_failed"] and placed(tws) == 2


def test_p7_the_hold_limit_sends_the_share_to_the_close(tws, path, monkeypatch):
    ready(tws, path, PLAN)
    monkeypatch.setattr(TP, "MAX_HOLD_SECONDS", 5)
    ev = step(path, "P7", PLAN)
    assert ev["result"] == "P7_HOLD_LIMIT" and flat(tws) and placed(tws) == 3


# --- the move -----------------------------------------------------------------------------------
def test_p7_a_rejected_move_keeps_the_stop_and_closes(tws, path):
    ready(tws, path, PLAN)
    tws.modify_error = (201, "Order rejected - reason: test")
    ev = step(path, "P7", PLAN)
    assert ev["result"] == "P7_MOVE_REJECTED" and flat(tws) and not ev["halt"]


def test_p7_a_move_of_unknown_outcome_without_a_fill_halts(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["PLACE_ORDER"]

    def place(s, conn, req):
        if s.orders.get(req.orderId) is not None:
            s.ack_lost = True
        real(s, conn, req)

    tws.on["PLACE_ORDER"] = place
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_MOVE_OUTCOME_UNKNOWN" and placed(tws) == 3


def test_p7_a_move_of_unknown_outcome_that_fires_is_the_fire(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["PLACE_ORDER"]

    def place(s, conn, req):
        existing = s.orders.get(req.orderId)
        if existing is not None:
            s.ack_lost = True
        real(s, conn, req)
        if existing is not None:
            threading.Timer(0.6, lambda: s.fill(req.orderId, 1, req.order.auxPrice)).start()

    tws.on["PLACE_ORDER"] = place
    ev = step(path, "P7", PLAN)
    assert ev["passed"] and ev["move"]["outcome"] == "unknown" and flat(tws)


# --- every way out by an exception -------------------------------------------------------------
@pytest.mark.parametrize("where", ["protection", "hold", "move", "fallback-cancel",
                                   "fallback-close", "fired"])
def test_p7_an_exception_at_each_step_halts_from_fresh_reads(tws, path, monkeypatch, where):
    ready(tws, path, PLAN)
    boom = RuntimeError(f"boom at {where}")

    def raising(*a, **k):
        raise boom

    if where == "protection":
        monkeypatch.setattr(T._P7, "protection", raising)
    elif where == "hold":
        monkeypatch.setattr(T._P7, "hold", raising)
    elif where == "move":
        monkeypatch.setattr(OfflineTestSession, "modify", raising)
    elif where == "fallback-cancel":
        real = T._cancelled_confirmed
        monkeypatch.setattr(T, "_cancelled_confirmed", lambda s, oids: raising()
                            if len(oids) == 1 else real(s, oids))
    elif where == "fallback-close":
        real_place = T._Run.place
        monkeypatch.setattr(T._Run, "place", lambda self, specs: raising()
                            if specs[0].order_ref == "TB-P7.CLOSE" else real_place(self, specs))
    else:  # the reconciliation's first read after the fire fails once
        fire_on_move(tws)
        real_l = T._lookups
        once = {"done": False}

        def lookups(s):
            if T._filled(s, stop_of(tws).order_id) > 0 and not once["done"]:
                once["done"] = True
                raise boom
            return real_l(s)

        monkeypatch.setattr(T, "_lookups", lookups)
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_INTERRUPTED", (ev.get("result"), ev.get("error"))
    assert "boom" in ev["error"] and FIRST in ev["why_failed"]
    assert ev["state"]["position_read"] is not None  # built from fresh reads
    if where == "fallback-close":  # the stop was cancelled for the close: said so, from reads
        assert "No protective stop of this client is working" in ev["why_failed"]
    if where in ("protection", "hold", "move"):
        assert stop_of(tws).working and "Protective stop working" in ev["why_failed"]
    if where == "fired":
        assert flat(tws)
    assert placed(tws) <= 5


def test_p7_an_interrupt_in_the_hold_prints_writes_and_propagates(tws, path, monkeypatch, capsys):
    ready(tws, path, PLAN)

    def hold(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(T._P7, "hold", hold)
    with pytest.raises(KeyboardInterrupt):
        step(path, "P7", PLAN)
    err = capsys.readouterr().err
    assert "P7: HALTED - P7_INTERRUPTED" in err and FIRST in err
    ev = evidence(path, "P7")
    assert ev["halt"] and ev["interrupted"] == "KeyboardInterrupt"
    assert stop_of(tws).working and tws.tlt() == 1
    cfg = load_order_config(path)
    assert not list(T.evidence_dir(cfg, DAY_DATE).glob("*.running"))


def test_p7_a_second_interrupt_in_the_handling_names_the_orders_from_memory(tws, path,
                                                                            monkeypatch, capsys):
    ready(tws, path, PLAN)
    monkeypatch.setattr(T._P7, "hold", lambda self: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(X, "_position_state", lambda s: (_ for _ in ()).throw(
        KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        step(path, "P7", PLAN)
    ev = evidence(path, "P7")
    assert ev["halt"] and ev["escaped"]["handler_error"].startswith("KeyboardInterrupt")
    assert "TB-P7.STP" in ev["why_failed"] and "CANCEL ANY OF THEM" in ev["why_failed"]


# --- THE HAZARD: a SELL of a share that is gone -------------------------------------------------
def _held_with_a_sold_close(tws, path):
    """The entry filled and its stop working, and a closing SELL of this probe reported FILLED
    (an impossible ordering for the steps themselves: the hazard handler's own test)."""
    from _ibkr_tlt_testing import init

    from tradingbot.ibkr_orders.records import OrderSpec
    init(path, ("P7",))
    run = T._Run(load_order_config(path), DAY_DATE, ("P7",), "P7", {})
    s = run.connect()
    s.place([OrderSpec("TB-P7", "BUY", 1, "LMT", limit_price=D("88.11")),
             OrderSpec("TB-P7.STP", "SELL", 1, "STP", stop_price=D("87.11"))])
    p7 = T._P7(run, False)
    p7.ids_from_session()
    with s._cond:
        t = s._tracks[999] = _Track(order_id=999, own=True, client_id=s._cfg.client_id)
        t.status, t.filled, t.action = OrderStatus.FILLED, D(1), "SELL"
    p7.close = 999
    return run, s, p7


def test_the_hazard_cancels_the_working_stop_of_a_sold_share(tws, path):
    run, _s, p7 = _held_with_a_sold_close(tws, path)
    try:
        note: dict = {}
        assert p7.secure(note) is False  # handled: the stop cancelled and confirmed
        assert note["sold_by"] == 999 and not stop_of(tws).working
        assert note["others_as_read"][str(p7.stop)]["completed_status"] == "Cancelled"
    finally:
        run.close()


def test_the_hazard_halts_naming_a_stop_it_cannot_confirm_cancelled(tws, path):
    run, _s, p7 = _held_with_a_sold_close(tws, path)
    tws.on["CANCEL_ORDER"] = lambda s_, c, r: None
    try:
        note: dict = {}
        assert p7.secure(note) is True
        assert run.ev["halt"] and run.ev["result"] == "P7_SELL_NOT_CONFIRMED_CANCELLED"
        assert f"CANCEL ORDER {p7.stop} IN THE TWS WINDOW AT ONCE" in run.ev["why_failed"]
    finally:
        run.close()


def test_a_second_interrupt_inside_the_hazard_still_names_the_stop_from_memory(tws, path,
                                                                             monkeypatch):
    run, _s, p7 = _held_with_a_sold_close(tws, path)
    monkeypatch.setattr(T, "_cancelled_confirmed", lambda s_, oids: (_ for _ in ()).throw(
        KeyboardInterrupt()))
    tws.on["CANCEL_ORDER"] = lambda s_, c, r: None  # the hazard's cancel is not answered
    try:
        run.escaped(RuntimeError("boom"))
        assert run.ev["halt"] and run.ev["escaped"]["handler_error"].startswith(
            "KeyboardInterrupt")
        assert f"CANCEL ORDER {p7.stop} IN THE TWS WINDOW AT ONCE" in run.ev["why_failed"]
        assert "Order 999 sold the share" in run.ev["why_failed"]
    finally:
        run.close()


def test_an_escape_runs_the_hazard_first(tws, path):
    run, _s, _p7 = _held_with_a_sold_close(tws, path)
    try:
        run.escaped(RuntimeError("boom"))
        assert not stop_of(tws).working and run.ev["escaped"]["sold_by"] == 999
        assert run.ev["halt"] and run.ev["result"] == "P7_INTERRUPTED"
    finally:
        run.close()


# --- P8 -------------------------------------------------------------------------------------------
def test_p8_a_failed_read_in_the_hold_fails_p8_not_p7(tws, path, monkeypatch):
    ready(tws, path, PLAN)
    fire_on_move(tws)
    real = OfflineTestSession.positions
    calls = {"n": 0}

    def positions(self, **kw):
        calls["n"] += 1
        if calls["n"] == 9:
            raise RuntimeError("read failed")
        return real(self, **kw)

    monkeypatch.setattr(OfflineTestSession, "positions", positions)
    ev = step(path, "P7", PLAN)
    p8 = evidence(path, "P8")
    assert ev["passed"] and p8["verdict"] == "FAILED"
    assert any(r["error"] for r in p8["proof"]["reads"])


def test_p7_a_close_whose_cancel_is_not_confirmed_halts_and_places_nothing_beside_it(tws, path):
    ready(tws, path, PLAN)
    tws.no_fill_refs = {"TB-P7.CLOSE"}
    real = tws.on["CANCEL_ORDER"]

    def cancel(s, c, r):  # the close's cancel is never answered
        fo = s.orders.get(r.orderId)
        if fo is not None and fo.order.orderRef.endswith(":TB-P7.CLOSE"):
            return
        real(s, c, r)

    tws.on["CANCEL_ORDER"] = cancel
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_CLOSE_OUTCOME_UNKNOWN"
    assert placed(tws) == 4  # no stop placed beside a close that may still work


def test_p7_a_fire_whose_end_does_not_read_flat_is_not_clean_and_a_halt(tws, path):
    ready(tws, path, PLAN)
    real = tws.on["PLACE_ORDER"]

    def place(s, conn, req):
        existing = s.orders.get(req.orderId)
        real(s, conn, req)
        if existing is not None and req.order.orderType == "STP":
            def fire():
                s.positions_lag = True  # the position read never follows the stop's fill
                s.fill(req.orderId, 1, req.order.auxPrice)
            threading.Timer(0.05, fire).start()

    tws.on["PLACE_ORDER"] = place
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and not ev["passed"] and ev["result"] == "P7_NOT_FLAT_AT_END"
    assert "the reconciliation is not clean" in ev["why_failed"]


def test_p7_an_entry_whose_cancel_is_not_confirmed_halts_and_leaves_its_stop(tws, path):
    ready(tws, path, PLAN)
    tws.no_fill_refs = {"TB-P7"}
    tws.on["CANCEL_ORDER"] = lambda s, c, r: None
    ev = step(path, "P7", PLAN)
    assert ev["halt"] and ev["result"] == "P7_ENTRY_NOT_CONFIRMED_CANCELLED"
    assert tws.count("CANCEL_ORDER") == 1  # the entry's only: its stop left alone
