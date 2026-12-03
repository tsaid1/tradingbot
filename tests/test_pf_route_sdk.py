"""paper-portfolio-1 (DECIDED 80) through the runtime's own assembly in mode "paper" on the FAKE SDK
session (``tests/pf_harness.py``): the sizer and the balance; a position held across a day; a
protective order missing at a start; the sibling of a filled stop; protection only from the broker's
listing; the contract confirmed against the campaign journal; the wire. No socket, no private file,
no real post. Requires the real ``ibapi``."""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

from decimal import Decimal

import pf_harness as H
from _ibkr_fake_tws import frame
from _ibkr_fake_tws_orders import TLT_CON_ID
from ibapi.message import IN
from ibapi.protobuf.AccountSummary_pb2 import AccountSummary
from ibapi.protobuf.AccountSummaryEnd_pb2 import AccountSummaryEnd
from ibapi.protobuf.PlaceOrderRequest_pb2 import PlaceOrderRequest

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.session import _wire_check


def _balance(run, value: str | None, currency: str = "USD") -> None:
    """The fake account's net liquidation from now on (None: the tag is not reported)."""
    def summary(s, conn, req):
        for tag in req.tags.split(","):
            if tag == "NetLiquidation" and value is None:
                continue
            v, ccy = (value, currency) if tag == "NetLiquidation" else ("0", "USD")
            conn.push(frame(IN.ACCOUNT_SUMMARY, AccountSummary(
                reqId=req.reqId, account=s.summary_account, tag=tag, value=v, currency=ccy)))
        conn.push(frame(IN.ACCOUNT_SUMMARY_END, AccountSummaryEnd(reqId=req.reqId)))
    run.tws.on["REQ_ACCOUNT_SUMMARY"] = summary


def _opened(run) -> dict:
    run.post(H.OPEN_A)
    run.cycles(2)
    return run.last_decision()


@pytest.mark.parametrize(("value", "code"), [
    ("890000.00", "PORTFOLIO_BALANCE_OUT_OF_TOLERANCE"),
    ("1110000.00", "PORTFOLIO_BALANCE_OUT_OF_TOLERANCE"),
    (None, "PORTFOLIO_BALANCE_UNKNOWN"),
])
def test_an_opening_on_a_balance_out_of_tolerance_or_unread_is_held(tmp_path, value, code):
    with H.PortfolioRun(tmp_path) as run:
        assert run.session.start_balance_check == "WITHIN_TOLERANCE"
        _balance(run, value)
        d = _opened(run)
        assert d["status"] == "HOLD" and code in d["reasons"], d
        assert run.tws.placed() == [] and run.broker_position() == 0
        run.restart()  # read at the start as well: the code in the campaign journal's start line
        assert run.session.start_balance_check == code
        assert run.journal_lines()[-1]["balance_check"] == code


def test_an_opening_that_sizes_to_zero_is_held_with_its_own_code(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        # the account already holds nearly its whole balance in another contract
        run.tws.positions.append((H.PAPER, "XYZ", 999, "10000"))
        run.tws.on["REQ_POSITIONS"] = _positions_at(Decimal("99.95"))
        d = _opened(run)
        assert d["status"] == "HOLD" and "PORTFOLIO_SIZE_ZERO" in d["reasons"], d
        assert run.tws.placed() == []


def _positions_at(avg: Decimal):
    from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
    from ibapi.protobuf.Position_pb2 import Position
    from ibapi.protobuf.PositionEnd_pb2 import PositionEnd

    def handler(s, conn, req):
        for account, symbol, con_id, qty in s.positions:
            c = ContractProto(conId=con_id, symbol=symbol, secType="STK", exchange="NASDAQ",
                              currency="USD")
            conn.push(frame(IN.POSITION_DATA, Position(account=account, contract=c, position=qty,
                                                       avgCost=float(avg))))
        conn.push(frame(IN.POSITION_END, PositionEnd()))
    return handler


def test_a_second_same_side_opening_is_held_by_the_interpreter_today(tmp_path):
    """FINDING (phase 1): two ideas in one contract on the same side come only after the
    publisher's first idea was recorded closed while the bot still holds it (the rehearsal); a
    second opening while the first is open is held by the interpreter, and so is every later
    follow-up on that asset, because the held opening stays an open idea of the publisher."""
    with H.PortfolioRun(tmp_path) as run:
        _opened(run)
        n = len(run.tws.placed())
        run.post(H.OPEN_B)
        run.cycles(2)
        d = run.last_decision()
        assert d["status"] == "HOLD" and "EXISTING_OPEN_IDEA_SAME_SIDE_IN_CONTEXT" in d["reasons"]
        run.post(H.RAISE_A)
        run.cycles(2)
        d = run.last_decision()
        assert d["status"] == "HOLD" and "MULTIPLE_OPEN_IDEAS_IN_CONTEXT" in d["reasons"]
        assert len(run.tws.placed()) == n


def test_a_position_held_across_a_day_is_implied_by_the_campaign_journal(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        assert _opened(run)["status"] == "EXECUTED"
        held = run.broker_position()
        run.service.close()
        run.service = None
        run.tws.execs.clear()  # a new day: the broker reports today's executions only
        run.advance(86400)
        run.tws.liquid_hours = H.all_day_hours(run.clock())
        run.start_service()
        run.cycle()
        check = run.session.position_check
        assert check == {"read": str(held), "implied": str(held), "agree": True}
        run.post(H.RAISE_A)  # an amendment of the stop held overnight still passes the guard
        run.cycles(2)
        d = run.last_decision()
        assert d["status"] == "EXECUTED" and "BROKER_APPLIED" in d["reasons"], d
        stop = next(fo for fo in run.tws.orders.values() if fo.working)
        assert stop.order.tif == "GTC" and stop.order.orderType == "STP"


def test_a_protective_order_missing_at_a_start_is_reported_and_blocks_the_contract(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        assert _opened(run)["status"] == "EXECUTED"
        run.post(H.RAISE_A)  # the idea's risk budget then leaves room for an addition
        run.cycles(2)
        run.service.close()
        run.service = None
        stop = next(fo for fo in run.tws.orders.values() if fo.working)
        run.tws._set(stop, "Cancelled")  # the broker no longer holds it (overnight)
        n = len(run.tws.placed())
        run.start_service()
        run.cycles(2)
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        assert len(run.tws.placed()) == n  # the product places nothing on its own
        run.post(H.ADD_A)  # new exposure in the contract is refused
        run.cycles(2)
        d = run.last_decision()
        assert d["action"] == "ADD" and d["status"] != "EXECUTED", d
        # DECIDED 89, point 4: held by the session's halt of new exposure (every idea, before the
        # gateway, whose own block of the contract, INSTRUMENT_BLOCKED_UNPROTECTED_POSITION, stands
        # behind it)
        assert "PORTFOLIO_PROTECTION_UNCONFIRMED" in d["reasons"], d
        assert len(run.tws.placed()) == n


def test_the_sibling_of_a_filled_stop_is_secured_when_the_broker_does_not_cancel_it(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        run.post(H.OPEN_B)  # a stop and a target
        run.cycles(2)
        assert run.last_decision()["status"] == "EXECUTED"
        stop = next(fo for fo in run.tws.orders.values() if fo.working
                    and fo.order.orderType == "STP")
        target = next(fo for fo in run.tws.orders.values() if fo.working
                      and fo.order.orderType == "LMT")
        children = run.tws.children
        run.tws.children = lambda parent_id: []  # the broker's group fails to cancel the target
        try:
            run.tws.fill(stop.order_id, stop.order.totalQuantity, stop.order.auxPrice)
        finally:
            run.tws.children = children
        assert target.working
        run.cycles(2)
        events = [e for e in run.service.store.events() if e["event"].startswith("PAPER_SIBLING")]
        assert [e["event"] for e in events] == ["PAPER_SIBLING_SECURED"], events
        assert events[0]["detail"]["cancelled_by"] == "this binding"
        assert target.status == "Cancelled" and run.broker.halted() is None
        assert run.broker_position() == 0 and run.open_exceptions() == []


def test_an_own_stop_the_broker_does_not_list_protects_nothing(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        assert _opened(run)["status"] == "EXECUTED"
        stop = next(fo for fo in run.tws.orders.values() if fo.working)
        stop.hidden = True  # the broker's open orders no longer list it
        run.cycles(2)
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        stop.hidden = False
        run.cycles(2)
        assert "UNPROTECTED_POSITION" not in run.open_exceptions()
        assert [p for _, _, p in run.ideas().values()] == ["CONFIRMED"]


def test_a_contract_the_broker_resolves_differently_is_refused_at_start(tmp_path, monkeypatch):
    import _ibkr_fake_tws_orders as F

    from tradingbot.ibkr_orders.portfolio import ContractChanged
    with H.PortfolioRun(tmp_path) as run:
        run.cycle()
        run.service.close()
        run.service = None
        monkeypatch.setattr(F, "TLT_CON_ID", TLT_CON_ID + 1)  # the fake resolves another id
        with pytest.raises(ContractChanged, match="contract id"):
            run.start_service()
        assert run.service is None


def test_the_wire_takes_several_shares_in_this_mode_only_and_never_a_gtc_entry():
    req = PlaceOrderRequest()
    req.orderId = 1
    c, o = req.contract, req.order
    c.conId, c.symbol, c.secType, c.currency, c.exchange = TLT_CON_ID, "TLT", "STK", "USD", "SMART"
    o.action, o.totalQuantity, o.orderType, o.lmtPrice, o.tif = "BUY", "948", "LMT", 88.12, "DAY"
    o.account, o.orderRef, o.transmit, o.outsideRth = "DU9990001", "paper-portfolio-1:TB-a", \
        True, False
    policy = ("DU9990001", TLT_CON_ID, C.PAPER_PORTFOLIO_1)
    assert _wire_check(req, policy) == []
    o.tif = "GTC"
    assert "an entry is a DAY order" in _wire_check(req, policy)
    o.tif, o.totalQuantity = "DAY", "1.5"
    assert "quantity" in _wire_check(req, policy)
    o.totalQuantity, o.orderRef = "2", "paper-test-1:TB-a"
    assert "quantity" in _wire_check(req, ("DU9990001", TLT_CON_ID, C.PAPER_TEST_1))


def _two_ideas(run) -> tuple[str, str]:
    """A held (stop only), its publisher's close recorded late, then B (stop and target): two
    ideas in one contract, as the rehearsal makes them."""
    ref_a = _opened(run)["order_ref"]
    run.cycles(20)
    run.post(H.CLOSE, age=100)  # late: blocked; A stays held
    run.cycles(2)
    run.post(H.OPEN_B)
    run.cycles(2)
    d = run.last_decision()
    assert d["status"] == "EXECUTED", d
    return ref_a, d["order_ref"]


def test_a_publisher_close_of_one_idea_while_another_is_held_in_the_contract(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        ref_a, _ = _two_ideas(run)
        held_a = run.ideas()[run.service.coordinator.store.intent(ref_a).idea_id][0]
        run.post(H.CLOSE)  # B is the publisher's one open idea: closes B only
        run.cycles(3)
        d = run.last_decision()
        assert d["action"] == "CLOSE" and d["status"] == "EXECUTED", d
        assert run.broker_position() == held_a  # A untouched, still protected at the broker
        working = run.working()
        assert [(w[2], w[3], w[4]) for w in working] == [("STP", held_a, "GTC")], working
        assert run.open_exceptions() == []


def test_a_round_trip_counts_only_once_the_ledger_and_the_broker_agree(tmp_path):
    import runpy

    from tradingbot.runtime.portfolio import count_round_trips
    with H.PortfolioRun(tmp_path) as run:
        ref_a = _opened(run)["order_ref"]
        run.tws.positions_lag = True  # the broker's position read lags the stop's fill
        stop = run.stop_order(ref_a)
        run.tws.fill(stop.order_id, stop.order.totalQuantity, stop.order.auxPrice)
        run.cycles(2)
        report = count_round_trips(run.root / "state")
        assert report["completed"] == 0
        assert report["ideas"][0]["ended_by"] == "stop" and not report["ideas"][0]["completed"]
        run.tws.catch_up_positions()
        run.cycles(2)
        report = count_round_trips(run.root / "state")
        assert report["completed"] == 1 and report["per_family"]["TLT"]["completed"] == 1
    script = H.REPO / "scripts" / "paper_portfolio_count.py"
    import contextlib
    import io
    import sys
    out = io.StringIO()
    argv = sys.argv
    sys.argv = [str(script), "--state-dir", str(tmp_path / "state")]
    try:
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as end:
            runpy.run_path(str(script), run_name="__main__")
    finally:
        sys.argv = argv
    assert end.value.code == 0
    assert out.getvalue().startswith("completed round trips: 1 of 36 (35 to go)")


def test_a_difference_between_the_ledger_and_the_broker_blocks_new_exposure(tmp_path):
    with H.PortfolioRun(tmp_path) as run:
        assert _opened(run)["status"] == "EXECUTED"
        run.post(H.RAISE_A)
        run.cycles(2)
        n = len(run.tws.placed())
        acct, sym, con, qty = run.tws.positions[0]  # 12 shares sold by hand, outside the bot
        run.tws.positions[0] = (acct, sym, con, str(Decimal(qty) - 12))
        run.cycles(2)
        assert "UNPROTECTED_POSITION" in run.open_exceptions()
        run.post(H.ADD_A)
        run.cycles(2)
        d = run.last_decision()
        assert d["action"] == "ADD" and d["status"] != "EXECUTED", d
        assert len(run.tws.placed()) == n


def test_a_sold_stop_whose_group_is_not_the_two_exits_halts(tmp_path):
    """As for the index pair since the connection's correction 2 (C2): the record of what was sent
    lost the target, the process restarted, and the stop sells with the broker's group off: never
    secured vacuously, the session HALTS naming the stop; the target is left to the owner."""
    import json
    with H.PortfolioRun(tmp_path) as run:
        run.post(H.OPEN_B)
        run.cycles(2)
        stop = next(fo for fo in run.tws.orders.values() if fo.working
                    and fo.order.orderType == "STP")
        target = next(fo for fo in run.tws.orders.values() if fo.working
                      and fo.order.orderType == "LMT")
        path = run.config.paths.state_dir / H.P.SENT_RECORD
        raw = json.loads(path.read_text())
        assert {str(stop.order_id), str(target.order_id)} <= set(raw)  # the pair was recorded
        del raw[str(target.order_id)]
        path.write_text(json.dumps(raw))
        run.restart()
        run.cycle()
        children = run.tws.children
        run.tws.children = lambda parent_id: []  # the broker's group off
        try:
            run.tws.fill(stop.order_id, stop.order.totalQuantity, stop.order.auxPrice)
        finally:
            run.tws.children = children
        run.cycles(2)
        text = run.broker.halted()
        assert text is not None and f"order {stop.order_id}" in text, text
        events = [e for e in run.service.store.events() if e["event"].startswith("PAPER_SIBLING")]
        assert [e["detail"]["result"] for e in events] == ["NOT_THE_TWO_EXITS"]
        assert target.working  # nothing cancelled vacuously: the owner acts in TWS
