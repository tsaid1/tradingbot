"""Funded lock census, SDK part: live-style ids refused at the wire, in callbacks, at start."""
# THE FUNDED LOCK CENSUS, the part that needs the real ibapi 1052.1. Tests only: nothing here
# enables, prepares or approves a funded (live) account (see test_funded_lock_census.py for the
# census as a whole and the documents it follows). Every value is invented; every test runs with
# every socket connect, datagram send and name lookup refused (tests/_no_network.py), and the
# session tests on the fake transport.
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
#   * the allow-lists, pinned here by value;
#   * the executions reader (scripts/ibkr_paper_executions.py): its own two allow-lists by value,
#     and its constructor refusing the hand-built live-style config that the read-only
#     constructor's expected failure records (a passing row beside it);
#   * the paper portfolio session (#111, paper-portfolio-1), as its service assembles it: the caps
#     the wire reads, pinned by value; the wire check refusing a frame for a live-style account
#     (and a permitted one never reaching the fake); the binding's paper identity (a live-style
#     session account locks the service out); a reconnect to a live login locked out; the
#     service's portfolio branch refusing a binding that does not declare PAPER;
#   * the read-only guard's one handshake is exactly the SDK's (every hostile shape refused);
#   * so is the order guard's (no hostile shape reaches the wire or consumes a permit). Both rows
#     take their content from this file, and the shared test helper is pinned to it.
from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import r2p_harness
from _ibkr_fake_tws import frame
from _ibkr_fake_tws_orders import PAPER, TLT_CON_ID
from _no_network import assert_network_blocked, block_network
from ibapi import comm
from ibapi.client_utils import createPlaceOrderRequestProto
from ibapi.common import PROTOBUF_MSG_ID
from ibapi.contract import Contract
from ibapi.message import IN, OUT
from ibapi.order import Order
from ibapi.protobuf.CompletedOrder_pb2 import CompletedOrder
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.Execution_pb2 import Execution
from ibapi.protobuf.ExecutionDetails_pb2 import ExecutionDetails
from ibapi.protobuf.ManagedAccounts_pb2 import ManagedAccounts
from ibapi.protobuf.OpenOrder_pb2 import OpenOrder
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from ibapi.protobuf.OrderState_pb2 import OrderState
from ibapi.wrapper import EWrapper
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
    # Every test of this module, whatever the product does: no socket can connect, send a
    # datagram or resolve a name (tests/_no_network.py, checked by identity below). The session
    # tests also run on the fake transport (the tws fixture installs it as the SDK's connection).
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    # the test harness, not a lock: the block above is in place, checked by identity only
    assert_network_blocked()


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


# The executions reader's own allow-lists (ibkr/executions_read.py), pinned here by value: the
# connect path's two ids and the executions request, and 22 methods (the twenty lifecycle names,
# the read-only check's config read and the protobuf executions request).
EXECUTIONS_READER_OUT_IDS = {7, 71, 108}
EXECUTIONS_READER_METHODS = {
    "checkConnected", "connect", "disconnect", "isConnected", "keyboardInterrupt",
    "keyboardInterruptHard", "logRequest", "msgLoopRec", "msgLoopTmo", "reqConfigProtoBuf",
    "reqExecutionsProtoBuf", "reset", "run", "sendMsg", "sendMsgProtoBuf", "serverVersion",
    "setConnState", "startApi", "startApiProtoBuf", "twsConnectionTime", "useProtoBuf",
    "validateInvalidSymbols"}


def test_the_executions_readers_allow_lists_are_exactly_these():
    from tradingbot.ibkr import executions_read as XR
    assert {int(m) for m in XR.EXECUTIONS_READ_OUT_MESSAGES} == EXECUTIONS_READER_OUT_IDS
    assert set(XR.EXECUTIONS_READ_CLIENT_METHODS) == EXECUTIONS_READER_METHODS
    assert len(EXECUTIONS_READER_METHODS) == 22


def test_the_allow_lists_are_exactly_these():
    from tradingbot.ibkr.session import ALLOWED_CLIENT_METHODS, ALLOWED_OUT_MESSAGES
    assert {int(m) for m in ALLOWED_OUT_MESSAGES} == READ_ONLY_OUT_IDS
    assert {int(m) for m in S.ORDER_MODE_OUT_MESSAGES} == ORDER_MODE_OUT_IDS
    assert set(ALLOWED_CLIENT_METHODS) == READ_ONLY_METHODS
    assert set(S.ORDER_MODE_CLIENT_METHODS) == ORDER_MODE_METHODS


# The handshake rows' content is written HERE, not taken from tests/_ibkr_handshakes.py (the helper
# the adapter's and the order session's own tests use): the SDK's handshake by its bytes, the
# review's probe and the nine hostile shapes by name and by bytes. The helper is pinned to these
# below, so an edit of it (a shape dropped or altered) fails this census, not only those tests.
CENSUS_SDK_HANDSHAKE = b"API\x00\x00\x00\x00\x09v100..226"  # ibapi 1052.1's connect, no options
CENSUS_PLACE_PAYLOAD = createPlaceOrderRequestProto(1, Contract(), Order()).SerializeToString()
CENSUS_PLACE_FRAME = comm.make_msg_proto(OUT.PLACE_ORDER + PROTOBUF_MSG_ID, CENSUS_PLACE_PAYLOAD)
CENSUS_PROBE = CENSUS_SDK_HANDSHAKE + CENSUS_PLACE_FRAME  # the review's probe


def _api_frame(body: bytes) -> bytes:
    return b"API\0" + len(body).to_bytes(4, "big") + body


CENSUS_HOSTILE = {  # the nine shapes, by name and by bytes
    "version-frame-then-an-order": CENSUS_PROBE,
    "an-order-inside-the-version-frame": _api_frame(b"v100..226" + CENSUS_PLACE_FRAME),
    "an-order-instead-of-the-range": b"API\0" + CENSUS_PLACE_FRAME,
    "connect-options": _api_frame(b"v100..226 +PACEAPI"),
    "another-range": _api_frame(b"v100..999"),
    "a-trailing-nul": _api_frame(b"v100..226\0"),
    "the-prefix-alone": b"API\0",
    "a-length-too-short": b"API\0" + (8).to_bytes(4, "big") + b"v100..226",
    "a-length-too-long": b"API\0" + (10).to_bytes(4, "big") + b"v100..226",
}


class _CensusRaw:
    """This census's own stand-in for the SDK Connection: records what would reach the socket."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendMsg(self, msg: bytes) -> int:
        self.sent.append(msg)
        return len(msg)

    def isConnected(self) -> bool:
        return True


def test_the_shared_handshake_helper_is_pinned_by_this_census():
    # tests/_ibkr_handshakes.py feeds the adapter's and the order session's own handshake tests:
    # every name and every byte of it must be this census's, and the SDK's handshake too.
    import _ibkr_handshakes as helper
    assert len(CENSUS_HOSTILE) == 9 and CENSUS_HOSTILE["version-frame-then-an-order"] == (
        CENSUS_SDK_HANDSHAKE + CENSUS_PLACE_FRAME)
    assert helper.SDK_HANDSHAKE == CENSUS_SDK_HANDSHAKE
    assert helper.HOSTILE_HANDSHAKES == CENSUS_HOSTILE


def test_the_read_only_guard_admits_exactly_the_sdks_handshake():
    # ibkr/session.py _GuardedConnection: its one handshake is exactly the SDK's (the four prefix
    # bytes, then one length-prefixed frame holding the SDK's version range, no connect option).
    # Every hostile shape of this census, the review's probe among them (the version frame with a
    # framed order message behind it), is refused and nothing reaches the transport; the SDK's own
    # handshake then passes.
    from tradingbot.ibkr.session import _GuardedConnection, _ReadOnlyClient
    for name, hostile in CENSUS_HOSTILE.items():
        client = _ReadOnlyClient(EWrapper())
        client.serverVersion = lambda: 226
        raw = _CensusRaw()
        guard = _GuardedConnection(raw, client)
        with pytest.raises(E.ReadOnlyViolation, match="API handshake refused"):
            guard.sendMsg(hostile)
        assert raw.sent == [], name
        guard.sendMsg(CENSUS_SDK_HANDSHAKE)
        assert raw.sent == [CENSUS_SDK_HANDSHAKE], name


def test_the_order_guard_admits_exactly_the_sdks_handshake():
    # ibkr_orders/session.py _OrderGuardedConnection: the same rule as the read-only guard. A
    # frame smuggled behind the handshake would come before the one-shot permit and the decoded
    # re-check: with a permit issued for exactly the smuggled order frame, every hostile shape of
    # this census is refused, nothing reaches the transport and the permit is not consumed; the
    # SDK's own handshake then passes.
    for name, hostile in CENSUS_HOSTILE.items():
        client = S._OrderClient(EWrapper())
        client.serverVersion = lambda: 226
        raw = _CensusRaw()
        guard = S._OrderGuardedConnection(raw, client)
        S._issue_permit(guard, OUT.PLACE_ORDER, CENSUS_PLACE_PAYLOAD)
        with pytest.raises(OrderModeViolation, match="API handshake refused"):
            guard.sendMsg(hostile)
        assert raw.sent == [], name
        assert S._PERMITS[guard._token] == [(OUT.PLACE_ORDER, CENSUS_PLACE_PAYLOAD)], name
        guard.sendMsg(CENSUS_SDK_HANDSHAKE)
        assert raw.sent == [CENSUS_SDK_HANDSHAKE], name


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


def test_the_executions_reader_constructor_refuses_a_hand_built_live_style_id(tws):  # noqa: F811
    # ibkr/executions_read.py ExecutionsReadSession.__init__: the PASSING counterpart, for the
    # executions reader, of the expected failure just above. The same hand-built config is refused
    # before anything else: the constructor validates the config again over its own fields. The
    # control: the same fields with the paper account are accepted (and nothing is connected).
    from tradingbot.ibkr.executions_read import ExecutionsReadSession

    fields = {"host": "127.0.0.1", "port": 7497, "client_id": 17,
              "tws_profile_ini": "/nonexistent/jts.ini", "tws_os_user": "nobody",
              "read_only_check": "config-read", "mode": "paper"}
    assert ExecutionsReadSession(PaperConnectionConfig(account=PAPER, **fields)).state is \
        SessionState.DISCONNECTED
    with pytest.raises(E.SessionStateError, match="NonPaperAccount"):
        ExecutionsReadSession(PaperConnectionConfig(account=LIVE_ID, **fields))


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


# ---- the paper portfolio session's routes (#111, paper-portfolio-1), the part that needs the
# broker SDK: the wire account check under that experiment's caps, the binding's paper identity,
# its reconnect refusal, and the service's portfolio branch. Each drives the portfolio's session as
# its service assembles it (tests/pf_harness.py: runtime.app.build_service -> runtime.paper.
# build_broker -> PortfolioPaperBroker over PaperOrderSession, on the fake TWS).
PORTFOLIO_POLICY = (PAPER, TLT_CON_ID, C.PAPER_PORTFOLIO_1)


def _portfolio_entry(account: str | None):
    # A portfolio opening as the session builds it: a LMT DAY BUY of whole shares, transmitted,
    # regular hours only, its reference under the experiment's prefix (invented values).
    c = Contract()
    c.conId, c.symbol, c.secType, c.currency = TLT_CON_ID, "TLT", "STK", "USD"
    c.exchange, c.primaryExchange = "SMART", "NASDAQ"
    o = Order()
    o.action, o.totalQuantity, o.orderType, o.tif = "BUY", Decimal(12), "LMT", "DAY"
    o.orderRef, o.parentId, o.lmtPrice = "paper-portfolio-1:TB-CENSUS", 0, 88.12
    if account is not None:
        o.account = account
    req = createPlaceOrderRequestProto(101, c, o)
    req.order.transmit, req.order.outsideRth = True, False
    return req


def test_the_portfolio_caps_the_wire_reads_are_these():
    # ibkr_orders/caps.py PAPER_PORTFOLIO_1, pinned by value where the wire check reads it.
    caps = C.PAPER_PORTFOLIO_1
    assert (caps.name, caps.symbol, caps.sec_type, caps.currency, caps.ref_prefix) == (
        "paper-portfolio-1", "TLT", "STK", "USD", "paper-portfolio-1:")
    assert caps.order_types == {"LMT", "STP"} and caps.tifs == {"DAY", "GTC"}
    assert caps.outside_rth_allowed is False and caps.long_only is True
    assert caps.oca_type == 1 and caps.index_condition is None
    assert caps.portfolio.entry_tif == "DAY" and caps.portfolio.routes == ("TLT",)


def test_the_wire_check_refuses_a_portfolio_frame_for_a_live_account():
    # ibkr_orders/session.py _wire_check under paper-portfolio-1's caps: the control passes; a
    # live-style account, or none at all, is the problem "account" and nothing else.
    assert S._wire_check(_portfolio_entry(PAPER), PORTFOLIO_POLICY) == []
    assert S._wire_check(_portfolio_entry(LIVE_ID), PORTFOLIO_POLICY) == ["account"]
    assert S._wire_check(_portfolio_entry(None), PORTFOLIO_POLICY) == ["account"]


def test_a_permitted_portfolio_frame_for_a_live_account_never_reaches_the_wire(tmp_path):
    # On the portfolio's session as its service assembled it: the wire policy is the paper
    # account, the contract and the portfolio's caps; a frame permitted after a builder bug wrote
    # a live-style account into it is refused at the wire, naming the account, and the fake TWS
    # receives no PLACE_ORDER.
    import pf_harness as H
    from ibapi import comm
    from ibapi.common import PROTOBUF_MSG_ID
    from ibapi.message import OUT

    with H.PortfolioRun(tmp_path / "run") as run:
        conn = run.session._client.conn
        assert S._POLICY[conn._token][:3] == PORTFOLIO_POLICY
        placed_before = len(run.tws.placed())
        body = _portfolio_entry(LIVE_ID).SerializeToString()
        S._issue_permit(conn, OUT.PLACE_ORDER, body)
        with pytest.raises(OrderModeViolation) as ei:
            conn.sendMsg(comm.make_msg_proto(OUT.PLACE_ORDER + PROTOBUF_MSG_ID, body))
        assert ei.value.args == ("PLACE_ORDER refused at the wire: ['account']",)
        assert len(run.tws.placed()) == placed_before


def _lockouts(run) -> list[dict]:
    return [e["detail"] for e in run.service.store.events()
            if e["event"] == "BROKER_IDENTITY_LOCKOUT"]


def test_the_portfolio_binding_s_identity_is_its_paper_session(tmp_path):
    # ibkr_orders/portfolio_binding.py PortfolioPaperBroker: it declares PAPER and reports its
    # session's own account; the service compares that with the configured account every cycle.
    # The control: the entry is sent. A session reporting a live-style account: the service locks
    # itself out with ACCOUNT_MISMATCH and no frame reaches the fake.
    import pf_harness as H

    from tradingbot.execution.broker import BrokerEnvironment, broker_environment

    with H.PortfolioRun(tmp_path / "control") as run:
        assert broker_environment(run.broker) is BrokerEnvironment.PAPER
        assert run.broker.session_identity() == {"account": PAPER, "environment": "PAPER"}
        run.post(H.OPEN_A)
        run.cycles(2)
        assert session_state(run.service.store)["state"] != LOCKED_OUT
        assert run.tws.placed() and _lockouts(run) == []
    with H.PortfolioRun(tmp_path / "live") as run:
        real = run.broker.session_identity
        run.broker.session_identity = lambda: {**real(), "account": LIVE_ID}
        run.post(H.OPEN_A)
        run.cycles(2)
        state = session_state(run.service.store)
        assert state["state"] == LOCKED_OUT and state["reason"] == "ACCOUNT_MISMATCH"
        assert [lock["reason"] for lock in _lockouts(run)] == ["ACCOUNT_MISMATCH"]
        assert run.tws.placed() == []


def test_a_portfolio_reconnect_to_a_live_login_locks_the_service_out(tmp_path):
    # PortfolioPaperBroker.reconnect: a lost session is replaced by a new one of the same order
    # config through every check again. The control reconnects. When the login behind the port
    # now reports a live-style account, the new session's identity gate refuses it, the binding
    # raises BrokerIdentityError, the service locks itself out (IDENTITY_CHECK_FAILED) and makes no
    # further broker call and no retry.
    import pf_harness as H

    with H.PortfolioRun(tmp_path / "control") as run:
        run.cycles(1)
        run.drop()
        run.cycles(2)
        assert run.broker.reconnects == 1 and _lockouts(run) == []
        assert session_state(run.service.store)["state"] != LOCKED_OUT
    with H.PortfolioRun(tmp_path / "live") as run:
        run.cycles(1)
        run.tws.managed_accounts = LIVE_ID
        run.drop()
        run.cycles(2)
        (lock,) = _lockouts(run)
        assert lock["reason"] == "IDENTITY_CHECK_FAILED" and LIVE_ID not in str(lock)
        assert run.broker.reconnects == 0
        calls = len(run.tws.requests)
        run.cycles(3)
        assert len(run.tws.requests) == calls and len(_lockouts(run)) == 1


def test_paper_mode_runs_the_portfolio_binding_only_while_it_declares_paper(tmp_path):
    # runtime/paper.py service_problem, the portfolio branch: paper mode runs the portfolio's
    # binding only while it is the portfolio experiment's and declares PAPER. The control passes;
    # a binding declaring LIVE, nothing, or an unknown environment is refused by the binding rule.
    # service_problem returns a sentence, no code: the row asserts A REFUSAL that is none of the
    # service's other three (all held off by the control's inputs), not the sentence's wording,
    # so a fix of that wording (it names paper-runtime-1 to an operator) needs no census edit.
    import pf_harness as H

    from tradingbot.execution.broker import BrokerEnvironment
    from tradingbot.runtime import paper as P

    with H.PortfolioRun(tmp_path / "run") as run:
        broker, source = run.broker, run.service.source

        def problem():
            return P.service_problem(broker=broker, source=source, allow_what_if_mapping=False,
                                     allow_candidate_lexicon=False)

        assert problem() is None
        others = ("what-if", "candidate", "replay file")  # the service's other refusals
        for declared in (BrokerEnvironment.LIVE, None, "FUNDED"):
            broker.environment = lambda d=declared: d
            refused = problem()
            assert refused is not None and not any(w in refused for w in others), declared
        del broker.environment
        assert problem() is None
