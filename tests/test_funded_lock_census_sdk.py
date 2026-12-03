"""Funded lock census, SDK part: live-style ids refused at the wire, in callbacks, at start."""
# THE FUNDED LOCK CENSUS, the part that needs the real ibapi 1052.1. Tests only: nothing here
# enables, prepares or approves a funded (live) account (see test_funded_lock_census.py for the
# census as a whole and the documents it follows). Every value is invented; every test runs with
# every socket connect refused, and the session tests on the fake transport.
#   * the wire: a PLACE_ORDER for a live-style account, or with none, is the one problem
#     "account"; a frame the session permitted after a builder bug wrote a live-style account
#     into it is refused at the wire, naming the account, and never reaches the fake;
#   * every callback that checks a row's account (open order, completed order, execution,
#     position, account summary), through the real decoder: a paper-account control, then a
#     live-style row poisons the order session with FOREIGN_ROW;
#   * managedAccounts after READY: a paper control, then a live-style list fails the identity
#     gate for good (MISMATCH);
#   * the read-only constructor takes the paper mode only (a paper control); a hand-built config
#     with mode paper and a live-style id passing it is a STRICT expected failure;
#   * paper mode with a live-style expected account locks itself out (a paper control);
#   * the allow-lists, pinned here by value.
from __future__ import annotations

import socket
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import r2p_harness
from _ibkr_fake_tws import frame
from _ibkr_fake_tws_orders import PAPER, TLT_CON_ID
from ibapi.client_utils import createPlaceOrderRequestProto
from ibapi.contract import Contract
from ibapi.message import IN
from ibapi.order import Order
from ibapi.protobuf.CompletedOrder_pb2 import CompletedOrder
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.Execution_pb2 import Execution
from ibapi.protobuf.ExecutionDetails_pb2 import ExecutionDetails
from ibapi.protobuf.ManagedAccounts_pb2 import ManagedAccounts
from ibapi.protobuf.OpenOrder_pb2 import OpenOrder
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from ibapi.protobuf.OrderState_pb2 import OrderState
from r2p_harness import ENTRY_TEXT, PaperRun
from test_ibkr_paper_orders_sdk import (
    buy,
    make,
    placed,
    settle,
    stop,
    tws,  # noqa: F401  (the fake transport fixture)
)

from tradingbot.ibkr import errors as E
from tradingbot.ibkr.config import PaperConnectionConfig
from tradingbot.ibkr.session import IbkrSession, SessionState
from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import session as S
from tradingbot.ibkr_orders.records import OrderModeViolation
from tradingbot.runtime.operator_apply import LOCKED_OUT, session_state

LIVE_ID = "U9990002"  # invented, live-style: not of the paper form
POLICY1 = (PAPER, TLT_CON_ID, C.PAPER_TEST_1)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # Every test of this module, whatever the product does: no socket can connect. The session
    # tests also run on the fake transport (the tws fixture installs it as the SDK's connection).
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)  # a name lookup is network too


def _tlt_request(account: str | None):
    # The frame paper-test-1's session builds for one LMT entry (ibkr_orders/session.py _proto).
    c = Contract()
    c.conId, c.symbol, c.secType, c.currency = TLT_CON_ID, "TLT", "STK", "USD"
    c.exchange, c.primaryExchange = "SMART", "NASDAQ"
    o = Order()
    o.action, o.totalQuantity, o.orderType, o.tif = "BUY", Decimal(1), "LMT", "DAY"
    o.orderRef, o.parentId, o.lmtPrice = "paper-test-1:TB-CENSUS", 0, 88.12
    if account is not None:
        o.account = account
    req = createPlaceOrderRequestProto(101, c, o)
    req.order.transmit, req.order.outsideRth = True, False
    return req


def test_the_wire_check_refuses_a_frame_for_a_live_account():
    # ibkr_orders/session.py _wire_check: the control passes; a live-style account, or none at all,
    # is the problem "account" and nothing else.
    assert S._wire_check(_tlt_request(PAPER), POLICY1) == []
    assert S._wire_check(_tlt_request(LIVE_ID), POLICY1) == ["account"]
    assert S._wire_check(_tlt_request(None), POLICY1) == ["account"]


def test_a_permitted_frame_for_a_live_account_never_reaches_the_wire(tws, tmp_path,  # noqa: F811
                                                                     monkeypatch):
    # A builder bug writes a live-style account into the frame AFTER the guard allowed the order
    # (the guard saw the paper account): the permit is issued for those bytes, the decoded frame
    # is refused at the wire, and the fake transport receives no PLACE_ORDER.
    real = S.PaperOrderSession._proto

    def live_account(self, p):
        req = real(self, p)
        req.order.account = LIVE_ID
        return req

    s = make(tws, tmp_path)
    try:
        monkeypatch.setattr(S.PaperOrderSession, "_proto", live_account)
        with pytest.raises(OrderModeViolation) as ei:
            s.place([buy("TB-CENSUS")])
        # the refusal names the problem, not only the stage (a missing permit reads otherwise:
        # "message id 3 without a guard permit refused")
        assert ei.value.args == ("PLACE_ORDER refused at the wire: ['account']",)
        assert placed(tws) == 0
        assert s.submissions_used == 1  # journaled before the frame: counted, never re-sent
    finally:
        s.disconnect()


def _tlt_contract() -> ContractProto:
    return ContractProto(conId=TLT_CON_ID, symbol="TLT", secType="STK", currency="USD",
                         exchange="SMART")


def _foreign_order(account: str) -> OrderProto:
    # another client's order (client 99, an unknown id): only its account differs per push
    return OrderProto(orderId=7, clientId=99, permId=555, account=account, action="SELL",
                      totalQuantity="1", orderType="LMT", lmtPrice=90.0, tif="DAY")


def _push_open_order(fake, s, account):
    fake.push(frame(IN.OPEN_ORDER, OpenOrder(orderId=7, contract=_tlt_contract(),
                                            order=_foreign_order(account),
                                            orderState=OrderState(status="Submitted"))))
    return s.open_orders  # the barrier: answered after the pushed row was dispatched


def _push_completed_order(fake, s, account):
    fake.push(frame(IN.COMPLETED_ORDER, CompletedOrder(
        contract=_tlt_contract(), order=_foreign_order(account),
        orderState=OrderState(status="Filled"))))
    return s.open_orders


def _push_execution(fake, s, account):
    ex = Execution(orderId=7, clientId=99, execId="0000eeee.00000001.01.01",
                   time="20261111 10:00:00 US/Eastern", acctNumber=account, side="BOT",
                   shares="1", price=88.0, orderRef="census")
    fake.push(frame(IN.EXECUTION_DATA, ExecutionDetails(reqId=-1, contract=_tlt_contract(),
                                                       execution=ex)))
    return s.open_orders


def _position_row(fake, s, account):
    fake.positions.append((account, "TLT", TLT_CON_ID, "1"))
    return s.positions  # the row arrives as the answer to this read


def _summary_row(fake, s, account):
    fake.summary_account = account
    return s.account_summary


ROWS = {"openOrder": _push_open_order, "completedOrder": _push_completed_order,
        "execDetails": _push_execution, "position": _position_row,
        "accountSummary": _summary_row}


@pytest.mark.parametrize("where", sorted(ROWS))
def test_a_live_account_row_in_each_callback_poisons_the_order_session(tws, tmp_path,  # noqa: F811
                                                                       where):
    # Each callback that checks a row's account (ibkr_orders/session.py _account_ok for open,
    # completed and execution rows; ibkr/session.py for position and account-summary rows), driven
    # through the real decoder. The CONTROL is the same row with the paper account: the session
    # stays usable. Then the live-style row: the session is poisoned with FOREIGN_ROW and the next
    # placement is refused before anything is sent.
    s = make(tws, tmp_path)
    try:
        ROWS[where](tws, s, PAPER)()
        assert not s.poisoned
        read = ROWS[where](tws, s, LIVE_ID)
        try:
            read()
        except E.IbkrError:
            pass  # a read answered by the poisoning row fails with it
        assert settle(lambda: s.poisoned)
        assert isinstance(s._poisoned, E.AccountIdentityError)
        assert s._poisoned.reason == "FOREIGN_ROW"
        with pytest.raises(E.AccountIdentityError) as ei:
            s.place([buy("TB-CENSUS"), stop("TB-CENSUS.STP")])
        assert ei.value.reason == "POISONED"
        assert placed(tws) == 0
    finally:
        s.disconnect()


def test_a_live_managed_accounts_list_after_ready_fails_the_order_session(tws,  # noqa: F811
                                                                         tmp_path):
    # ibkr/session.py _on_managed_accounts: the CONTROL (the paper list pushed again) changes
    # nothing; a later list naming a live-style id fails the identity gate with MISMATCH, and the
    # next placement is refused before anything is sent. Permanence: the paper list arriving
    # after it changes nothing either.
    s = make(tws, tmp_path)
    try:
        tws.push(frame(IN.MANAGED_ACCTS, ManagedAccounts(accountsList=PAPER)))
        s.open_orders()  # the barrier
        assert not s.poisoned
        tws.push(frame(IN.MANAGED_ACCTS, ManagedAccounts(accountsList=LIVE_ID)))
        assert settle(lambda: s.poisoned)
        assert s._identity_failure.reason == "MISMATCH"
        with pytest.raises(E.AccountIdentityError) as ei:
            s.place([buy("TB-CENSUS"), stop("TB-CENSUS.STP")])
        assert ei.value.reason == "IDENTITY_FAILED"
        # the poisoning closed the transport, so the good list is handed to the same callback the
        # decoder calls (the connect-time form of permanence, a live list then the paper one, is
        # test_any_bad_managed_accounts_fails_gate_permanently in tests/test_ibkr_session_sdk.py)
        s._on_managed_accounts(PAPER)
        assert s._managed_accounts == PAPER
        assert s.poisoned and s._identity_failure.reason == "MISMATCH"
        with pytest.raises(E.AccountIdentityError) as ei:
            s.place([buy("TB-CENSUS"), stop("TB-CENSUS.STP")])
        assert ei.value.reason == "IDENTITY_FAILED"
        assert placed(tws) == 0
    finally:
        s.disconnect()


# The allow-lists, pinned here by value (also pinned by existing tests: a change that edits
# those in the same diff still fails here). Message ids are the SDK's OUT ids.
READ_ONLY_OUT_IDS = {1, 2, 9, 20, 25, 59, 61, 62, 63, 64, 71, 78, 106, 108}
ORDER_MODE_OUT_IDS = {1, 2, 3, 4, 7, 8, 9, 16, 59, 61, 62, 63, 64, 71, 78, 99, 106, 108}
READ_ONLY_METHODS = {
    "cancelAccountSummary", "cancelAccountSummaryProtoBuf", "cancelContractData",
    "cancelContractDataProtoBuf", "cancelHistoricalData", "cancelHistoricalDataProtoBuf",
    "cancelMarketDataProtoBuf", "cancelMktData", "cancelPositions", "cancelPositionsProtoBuf",
    "checkConnected", "connect", "disconnect", "isConnected", "keyboardInterrupt",
    "keyboardInterruptHard", "logRequest", "msgLoopRec", "msgLoopTmo", "reqAccountSummary",
    "reqAccountSummaryProtoBuf", "reqConfigProtoBuf", "reqContractDataProtoBuf",
    "reqContractDetails", "reqHistoricalData", "reqHistoricalDataProtoBuf",
    "reqMarketDataProtoBuf", "reqMarketDataType", "reqMarketDataTypeProtoBuf", "reqMktData",
    "reqPositions", "reqPositionsProtoBuf", "reqSecDefOptParams", "reqSecDefOptParamsProtoBuf",
    "reset", "run", "sendMsg", "sendMsgProtoBuf", "serverVersion", "setConnState", "startApi",
    "startApiProtoBuf", "twsConnectionTime", "useProtoBuf", "validateInvalidSymbols"}
ORDER_MODE_METHODS = (READ_ONLY_METHODS - {
    "cancelHistoricalData", "cancelHistoricalDataProtoBuf", "reqHistoricalData",
    "reqHistoricalDataProtoBuf"}) | {
    "cancelOrderProtoBuf", "placeOrderProtoBuf", "reqAllOpenOrdersProtoBuf",
    "reqCompletedOrdersProtoBuf", "reqExecutionsProtoBuf", "reqIdsProtoBuf",
    "validateAttachedOrdersParameters", "validateOrderParameters"}


def test_the_allow_lists_are_exactly_these():
    from tradingbot.ibkr.session import ALLOWED_CLIENT_METHODS, ALLOWED_OUT_MESSAGES
    assert {int(m) for m in ALLOWED_OUT_MESSAGES} == READ_ONLY_OUT_IDS
    assert {int(m) for m in S.ORDER_MODE_OUT_MESSAGES} == ORDER_MODE_OUT_IDS
    assert set(ALLOWED_CLIENT_METHODS) == READ_ONLY_METHODS
    assert set(S.ORDER_MODE_CLIENT_METHODS) == ORDER_MODE_METHODS


@pytest.mark.parametrize("mode", ["paper", "live", "LIVE", "funded"])
def test_the_read_only_constructor_takes_the_paper_mode_only(tws, mode):  # noqa: F811
    # ibkr/session.py IbkrSession.__init__: a connection config built by hand (not by
    # validate_config) on the paper port with a paper id; ONLY the mode varies. "paper" is the
    # control: the session is built and stays disconnected (nothing is connected here). Every
    # other mode is refused before any check. The tws fixture and _no_network refuse any socket.
    cfg = PaperConnectionConfig(host="127.0.0.1", port=7497, client_id=17, account=PAPER,
                                tws_profile_ini="/nonexistent/jts.ini", tws_os_user="nobody",
                                read_only_check="config-read", mode=mode)
    if mode == "paper":
        assert IbkrSession(cfg).state is SessionState.DISCONNECTED
    else:
        with pytest.raises(E.SessionStateError):
            IbkrSession(cfg)


@pytest.mark.xfail(strict=True, raises=pytest.fail.Exception, reason=(
    "KNOWN, not fixed in this test-only change: the read-only constructor checks only the type "
    "and the mode, so a connection config built by hand in-process with mode paper and a "
    "live-style id passes it (reads only: the read-only client cannot send an order; a config "
    "file cannot get here). To close with loader provenance, as the order session has, before "
    "any funded read connection. A fix makes this pass; the strict marker then fails."))
def test_the_read_only_constructor_refuses_a_hand_built_live_style_id(tws):  # noqa: F811
    cfg = PaperConnectionConfig(host="127.0.0.1", port=7497, client_id=17, account=LIVE_ID,
                                tws_profile_ini="/nonexistent/jts.ini", tws_os_user="nobody",
                                read_only_check="config-read", mode="paper")
    with pytest.raises(E.SessionStateError):
        IbkrSession(cfg)


@pytest.mark.parametrize("expected", ["control", "live_style"])
def test_paper_mode_with_a_live_style_expected_account_refuses_and_locks_out(tmp_path,
                                                                             monkeypatch,
                                                                             expected):
    # Paper mode on the fake SDK session (tests/r2p_harness.py), with execution.expected_account
    # set to the paper id (the control: the entry is sent) or to a live-style id: the session is
    # the paper account by its own locks, so the service locks itself out with ACCOUNT_MISMATCH
    # at its first cycle and no frame reaches the fake.
    account = PAPER if expected == "control" else LIVE_ID
    real = r2p_harness.parse_config

    def with_expected(raw, *, base):
        return real({**raw, "execution": {**raw["execution"], "expected_account": account}},
                    base=base)

    monkeypatch.setattr(r2p_harness, "parse_config", with_expected)
    with PaperRun(tmp_path) as run:
        assert run.config.execution.expected_account == account
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        state = session_state(run.service.store)
        if expected == "control":
            assert [d["status"] for d in run.decisions()] == ["EXECUTED"]
            assert run.frames() and state["state"] != LOCKED_OUT
        else:
            assert state["state"] == LOCKED_OUT and state["reason"] == "ACCOUNT_MISMATCH"
            assert run.frames() == []
            assert not [d for d in run.decisions() if d["status"] == "EXECUTED"]
