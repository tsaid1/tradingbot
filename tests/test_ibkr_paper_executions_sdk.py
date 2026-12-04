"""The read-only executions reader (``tradingbot.ibkr.executions_read``,
``scripts/ibkr_paper_executions.py``) through the REAL ibapi 1052.1 EClient/EReader/Decoder over
the fake transport. No socket is opened: every socket connect raises. Invented data only.

What is shown here: the reader's two allow-lists by value and their refusals on every send path;
the read-only adapter's sets unchanged and still refusing the executions request; the request
frame equal to the order session's (the request id apart) and the same client id; the script's
output, exit codes and paths (zero rows, a manual execution, a repeated id, a timeout, a request
error, error 326, a refused identity, a refused read-only check, a foreign row); every callback it
did not ask for ignored; a clean disconnect on every path; no price and no unmasked account in any
output; and that the script writes nothing."""
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import inspect
import os
import socket
import stat
import struct
import threading
import weakref
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest

pytest.importorskip("ibapi")

import ibapi.client
from _ibkr_fake_tws import OTHER_PAPER, error_frame, frame
from _ibkr_fake_tws_orders import PAPER, FakeOrderTws
from _ibkr_paper_testing import OfflineTestSession, stub_preflight
from ibapi import comm
from ibapi.client import EClient
from ibapi.client_utils import createExecutionRequestProto, createPlaceOrderRequestProto
from ibapi.common import PROTOBUF_MSG_ID
from ibapi.contract import Contract
from ibapi.execution import ExecutionFilter
from ibapi.message import IN, OUT
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel
from ibapi.protobuf.CommissionAndFeesReport_pb2 import CommissionAndFeesReport
from ibapi.protobuf.CompletedOrder_pb2 import CompletedOrder
from ibapi.protobuf.CompletedOrdersEnd_pb2 import CompletedOrdersEnd
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.Execution_pb2 import Execution
from ibapi.protobuf.ExecutionDetails_pb2 import ExecutionDetails
from ibapi.protobuf.ExecutionDetailsEnd_pb2 import ExecutionDetailsEnd
from ibapi.protobuf.ExecutionRequest_pb2 import ExecutionRequest
from ibapi.protobuf.OpenOrder_pb2 import OpenOrder
from ibapi.protobuf.OpenOrdersEnd_pb2 import OpenOrdersEnd
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from ibapi.protobuf.OrderBound_pb2 import OrderBound
from ibapi.protobuf.OrderState_pb2 import OrderState
from ibapi.protobuf.OrderStatus_pb2 import OrderStatus
from ibapi.wrapper import EWrapper
from test_ibkr_paper_executions_pure import ORDER_FILES, assert_network_blocked, block_network
from test_ibkr_paper_orders_pure import write_cfg
from test_ibkr_paper_orders_sdk import init_for
from test_ibkr_session_sdk import _caught, _fire_send_like, _walk

from tradingbot.ibkr import errors as E
from tradingbot.ibkr import executions_read as XR
from tradingbot.ibkr.config import PaperConnectionConfig
from tradingbot.ibkr.environment import run_preflight
from tradingbot.ibkr.errors import ReadOnlyViolation
from tradingbot.ibkr.historical import (
    DEFAULT_HISTORICAL_PACER,
    HistoricalBarsRequest,
    HistoricalContract,
)
from tradingbot.ibkr.session import (
    ALLOWED_CLIENT_METHODS,
    ALLOWED_OUT_MESSAGES,
    IbkrSession,
    SessionState,
    _GuardedConnection,
)
from tradingbot.ibkr_orders.config import load_order_config

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ibkr_paper_executions",
                                               ROOT / "scripts" / "ibkr_paper_executions.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

CLIENT_ID = 23  # invented: the order config's client id
CON_ID = 100000123  # invented contract id of a fund the campaign does not trade
SYMBOL = "ZZFUND"  # invented
PRICES = ("50.25", "50.31", "50.27")  # invented; never in any output
BOT_REF = "paper-portfolio-1:TB-0001"  # invented order reference; never in any output
FAST = {"connect_timeout": 2.0, "shutdown_timeout": 3.0}


# --- no test of this module may reach the network ---------------------------------------------------
# The owner's paper TWS may be listening on the paper port of this machine. Autouse: every test,
# including those that build the production class with the real preflight, runs with every
# socket connect, connectionless send and name lookup refused (the block of the pure module).
@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert_network_blocked()  # identity first; the calls below only run once it holds
    for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex",
                 "gethostbyaddr", "getnameinfo"):
        assert getattr(socket, name).__name__ == "_refuse_network", name
    for name in ("connect", "connect_ex", "sendto"):
        assert getattr(socket.socket, name).__name__ == "_refuse_network", name
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.create_connection(("127.0.0.1", 7497), timeout=0.01)
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.getaddrinfo("127.0.0.1", 7497)


# --- fixtures and helpers -----------------------------------------------------------------------
@pytest.fixture(params=[219, 226], ids=lambda v: f"sv{v}")
def tws(monkeypatch, request):
    block_network(monkeypatch)  # the same block as the autouse fixture, again
    server = FakeOrderTws()
    server.server_version = request.param
    server.api_settings["readOnlyApi"] = True  # the reader runs under the Read-Only API
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    return server


class OfflineReader(XR.ExecutionsReadSession):
    """TEST-ONLY: stubs the local profile/listener check (no paper TWS here); records itself.
    Everything else is the production class."""

    made: ClassVar[list] = []

    def __init__(self, config, **kw) -> None:
        super().__init__(config, **{**FAST, **kw})
        self._preflight = stub_preflight
        OfflineReader.made.append(self)


@pytest.fixture
def cfg_path(tmp_path):
    return write_cfg(tmp_path, client_id=CLIENT_ID)


@pytest.fixture
def run(monkeypatch, capsys, cfg_path):
    """Run the script's ``main`` in process over the fake; returns (code, out, err, sessions)."""
    OfflineReader.made = []
    monkeypatch.setattr(XR, "ExecutionsReadSession", OfflineReader)

    def runner(*extra: str, path=None):
        code = script.main(["--order-config", str(path or cfg_path), *extra])
        out, err = capsys.readouterr()
        return code, out, err, list(OfflineReader.made)

    return runner


def reader(cfg_path, **kw) -> OfflineReader:
    return OfflineReader(script.order_connection(cfg_path), **kw)


def assert_closed(s) -> None:
    assert s.state is SessionState.DISCONNECTED
    assert s.threads_alive() == []
    assert not s._client.isConnected()


def contract() -> ContractProto:
    return ContractProto(conId=CON_ID, symbol=SYMBOL, secType="STK", currency="USD",
                         exchange="ARCA")


def execution(exec_id: str, *, side="BOT", client_id=0, order_id=0, account=PAPER,
              shares="1", price=50.25, ref="") -> Execution:
    return Execution(orderId=order_id, clientId=client_id, execId=exec_id,
                     time="20261203 10:00:01 US/Eastern", acctNumber=account, exchange="ARCA",
                     side=side, shares=shares, price=price, permId=700001, cumQty=shares,
                     avgPrice=price, orderRef=ref)


def manual_round_trip(tws) -> None:
    """Two manual executions (bought by hand, sold by hand) and one the bot placed."""
    tws.execs += [
        (contract(), execution("0000aaaa.00000001.01.01", side="BOT", price=50.25)),
        (contract(), execution("0000aaaa.00000002.01.01", side="SLD", price=50.31)),
        (contract(), execution("0000aaaa.00000003.01.01", side="BOT", client_id=CLIENT_ID,
                               order_id=101, price=50.27, ref=BOT_REF)),
    ]


def row_line(n: int, exec_id: str, side: str, client_id: int, order_id: int) -> str:
    return (f'execution {n}: exec_id={exec_id} time="20261203 10:00:01 US/Eastern" '
            f"con_id={CON_ID} side={side} quantity=1 client_id={client_id} order_id={order_id}")


def count_line(n: int, repeated: int) -> str:
    return (f"executions: {n} today, as TWS reports them to client id {CLIENT_ID} "
            f"(repeated execution ids ignored: {repeated})")


def wire_ids(raw_frames) -> list[int]:
    ids = []
    for raw in raw_frames:
        if raw.startswith(b"API\0"):
            continue
        mid = int.from_bytes(raw[4:8], "big")
        ids.append(mid - PROTOBUF_MSG_ID if mid > PROTOBUF_MSG_ID else mid)
    return ids


def no_secret(text: str) -> None:
    assert PAPER not in text and OTHER_PAPER not in text  # the account is masked everywhere
    for price in PRICES:
        assert price not in text
    assert "price" not in text.lower() and SYMBOL not in text and BOT_REF not in text


# --- A. the two sets, by value; the read-only adapter's sets unchanged ------------------------------
def test_reader_out_set_is_exactly_the_connect_path_and_the_executions_request():
    assert {int(m) for m in XR.EXECUTIONS_READ_OUT_MESSAGES} == {71, 108, 7}
    assert XR.EXECUTIONS_READ_OUT_MESSAGES == {OUT.START_API, OUT.REQ_CONFIG, OUT.REQ_EXECUTIONS}
    assert not XR.EXECUTIONS_READ_OUT_MESSAGES & {
        OUT.PLACE_ORDER, OUT.CANCEL_ORDER, OUT.REQ_GLOBAL_CANCEL, OUT.EXERCISE_OPTIONS,
        OUT.UPDATE_CONFIG, OUT.REQ_IDS, OUT.REQ_MKT_DATA, OUT.REQ_CONTRACT_DATA,
        OUT.REQ_POSITIONS, OUT.REQ_ACCOUNT_SUMMARY, OUT.REQ_HISTORICAL_DATA}


READER_METHODS = frozenset({
    "connect", "disconnect", "isConnected", "run", "reset", "setConnState", "checkConnected",
    "validateInvalidSymbols", "useProtoBuf", "serverVersion", "twsConnectionTime", "logRequest",
    "msgLoopTmo", "msgLoopRec", "keyboardInterrupt", "keyboardInterruptHard", "sendMsg",
    "sendMsgProtoBuf", "startApi", "startApiProtoBuf", "reqConfigProtoBuf",
    "reqExecutionsProtoBuf"})


def _public_callables() -> set[str]:
    return {n for n in dir(EClient) if not n.startswith("_") and callable(getattr(EClient, n))}


def test_reader_client_methods_are_exactly_these():
    assert XR.EXECUTIONS_READ_CLIENT_METHODS == READER_METHODS
    assert READER_METHODS <= _public_callables()
    sends = {n for n in READER_METHODS if n.startswith(("req", "cancel", "place", "update"))}
    assert sends == {"reqConfigProtoBuf", "reqExecutionsProtoBuf"}
    # the lifecycle part is exactly the read-only adapter's lifecycle (twenty names)
    assert READER_METHODS - {"reqConfigProtoBuf", "reqExecutionsProtoBuf"} <= ALLOWED_CLIENT_METHODS


def test_reader_sets_are_written_out_by_value_not_derived():
    tree = ast.parse((ROOT / "src/tradingbot/ibkr/executions_read.py").read_text())
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = node.value
    for name, kind in (("EXECUTIONS_READ_OUT_MESSAGES", ast.Attribute),
                       ("EXECUTIONS_READ_CLIENT_METHODS", ast.Constant)):
        value = found[name]
        assert isinstance(value, ast.Call) and value.func.id == "frozenset"
        (literal,) = value.args
        assert isinstance(literal, ast.Set) and all(isinstance(e, kind) for e in literal.elts)
        names = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
        assert names <= {"frozenset", "OUT"}, names  # no base or order set referenced
    out = {e.attr for e in found["EXECUTIONS_READ_OUT_MESSAGES"].args[0].elts}
    assert out == {"START_API", "REQ_CONFIG", "REQ_EXECUTIONS"}


def test_read_only_adapter_sets_still_lack_the_executions_request():
    assert OUT.REQ_EXECUTIONS not in ALLOWED_OUT_MESSAGES
    assert not {"reqExecutions", "reqExecutionsProtoBuf"} & ALLOWED_CLIENT_METHODS


def test_read_only_adapter_session_still_refuses_the_executions_request(tws, cfg_path):
    s = IbkrSession(script.order_connection(cfg_path), preflight=stub_preflight,
                    connect_timeout=2.0, request_timeout=2.0, shutdown_timeout=3.0)
    s.connect()
    try:
        wire = list(tws.wire)
        flt = ExecutionFilter()
        flt.acctCode = PAPER
        proto = createExecutionRequestProto(1, flt)
        with pytest.raises(ReadOnlyViolation):  # the bound methods are denied
            s._client.reqExecutionsProtoBuf(proto)
        with pytest.raises(ReadOnlyViolation):
            s._client.reqExecutions(1, flt)
        with pytest.raises(ReadOnlyViolation):  # unbound base-class call: the primitive refuses
            EClient.reqExecutionsProtoBuf(s._client, proto)
        with pytest.raises(ReadOnlyViolation):
            EClient.sendMsgProtoBuf(s._client, OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID,
                                    proto.SerializeToString())
        with pytest.raises(ReadOnlyViolation):  # a framed message straight at the guard
            s._client.conn.sendMsg(comm.make_msg_proto(OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID,
                                                       proto.SerializeToString()))
        assert tws.wire == wire and "REQ_EXECUTIONS" not in tws.names()
    finally:
        s.disconnect()


# --- B. what the reader sends, and every refusal ---------------------------------------------------
def test_connect_and_read_send_exactly_the_pinned_ids(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    rows = s.executions()
    s.disconnect()
    assert rows == [] and tws.names() == ["START_API", "REQ_CONFIG", "REQ_EXECUTIONS"]
    assert wire_ids(tws.wire) == [OUT.START_API, OUT.REQ_CONFIG, OUT.REQ_EXECUTIONS]
    assert set(wire_ids(tws.wire)) == XR.EXECUTIONS_READ_OUT_MESSAGES
    assert_closed(s)


def test_every_other_outgoing_id_is_refused_on_every_send_path(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    try:
        wire, requests = list(tws.wire), list(tws.requests)
        out_ids = {v for k, v in vars(OUT).items() if not k.startswith("_") and isinstance(v, int)}
        refused = sorted(out_ids - XR.EXECUTIONS_READ_OUT_MESSAGES)
        assert OUT.PLACE_ORDER in refused and OUT.CANCEL_ORDER in refused
        assert OUT.REQ_MKT_DATA in refused and OUT.REQ_HISTORICAL_DATA in refused
        for mid in refused:
            with pytest.raises(ReadOnlyViolation, match="is not allowed"):  # the client
                s._client.sendMsgProtoBuf(mid + PROTOBUF_MSG_ID, b"")
            with pytest.raises(ReadOnlyViolation, match="is not allowed"):
                s._client.sendMsg(mid, "")
            for raw in (comm.make_msg_proto(mid + PROTOBUF_MSG_ID, b"\x08\x01"),
                        comm.make_msg(mid, True, "1\0")):
                with pytest.raises(ReadOnlyViolation, match="refused by the executions reader"):
                    s._client.conn.sendMsg(raw)  # the guard, on its own
        assert tws.wire == wire and tws.requests == requests
        assert s.executions() == []  # still a working reader
    finally:
        s.disconnect()


def test_every_eclient_method_outside_the_set_raises_and_sends_nothing(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    try:
        before = list(tws.requests)
        denied = sorted(_public_callables() - READER_METHODS)
        assert len(denied) > 100
        assert {"placeOrder", "cancelOrder", "placeOrderProtoBuf", "cancelOrderProtoBuf",
                "reqGlobalCancel", "reqExecutions", "reqMktData", "reqPositions",
                "reqHistoricalData", "updateConfigProtoBuf", "reqIds"} <= set(denied)
        for name in denied:
            with pytest.raises(ReadOnlyViolation):
                getattr(s._client, name)(1, 2, 3)
        assert tws.requests == before and s._client.isConnected()
    finally:
        s.disconnect()


@pytest.mark.parametrize("call", [
    lambda c: EClient.placeOrder(c, 1, Contract(), Order()),
    lambda c: EClient.cancelOrder(c, 1, OrderCancel()),
    lambda c: EClient.reqGlobalCancel(c, OrderCancel()),
    lambda c: EClient.reqIds(c, 1),
    lambda c: EClient.reqAllOpenOrders(c),
    lambda c: EClient.reqMktData(c, 1, Contract(), "", False, False, []),
], ids=["placeOrder", "cancelOrder", "reqGlobalCancel", "reqIds", "reqAllOpenOrders",
        "reqMktData"])
def test_unbound_base_class_calls_send_nothing(tws, cfg_path, call):
    s = reader(cfg_path)
    s.connect()
    try:
        wire, requests = list(tws.wire), list(tws.requests)
        try:
            call(s._client)
        except ReadOnlyViolation:
            pass
        assert tws.wire == wire and tws.requests == requests
    finally:
        s.disconnect()


def test_connection_is_always_the_readers_guard(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    try:
        conn = s._client.conn
        assert type(conn) is XR._ExecutionsGuardedConnection
        assert not hasattr(conn, "__dict__") and weakref.getweakrefs(conn) == []
        with pytest.raises(TypeError):
            weakref.ref(conn)
    finally:
        s.disconnect()
    # on a fresh client: any other value is wrapped, the read-only adapter's own guard included
    c = XR._ExecutionsReadClient(EWrapper())
    for value in (object(), _GuardedConnection(object(), c)):
        c.conn = value
        assert type(c.conn) is XR._ExecutionsGuardedConnection
    c.conn = None
    assert c.conn is None


class _RecordingRaw:
    """Stands in for the SDK Connection behind a guard: records what would reach the socket."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendMsg(self, msg: bytes) -> int:
        self.sent.append(msg)
        return len(msg)

    def isConnected(self) -> bool:
        return True


def test_the_guard_refuses_out_of_order_malformed_and_repeated_handshake_frames():
    c = XR._ExecutionsReadClient(EWrapper())
    c.serverVersion = lambda: 226  # instance attribute: what the guard reads for the framing
    raw = _RecordingRaw()
    guard = XR._ExecutionsGuardedConnection(raw, c)
    flt = ExecutionFilter()
    flt.acctCode = PAPER
    good = comm.make_msg_proto(OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID,
                               createExecutionRequestProto(1, flt).SerializeToString())
    with pytest.raises(ReadOnlyViolation, match="out-of-order"):
        guard.sendMsg(good)  # nothing before the handshake
    with pytest.raises(ReadOnlyViolation, match="must be bytes"):
        guard.sendMsg(good.decode("latin-1"))
    guard.sendMsg(b"API\0" + comm.make_initial_msg("v100..226"))
    with pytest.raises(ReadOnlyViolation, match="second API handshake"):
        guard.sendMsg(b"API\0" + comm.make_initial_msg("v100..226"))
    with pytest.raises(ReadOnlyViolation, match="malformed"):
        guard.sendMsg(good[:-1])  # the length prefix no longer matches
    with pytest.raises(ReadOnlyViolation, match="malformed"):
        guard.sendMsg(b"\x00\x00\x00\x01\x07")  # too short to carry an id
    with pytest.raises(ReadOnlyViolation, match="not exposed"):
        XR._raw_call(guard, "socket")
    assert len(raw.sent) == 1 and raw.sent[0].startswith(b"API\0")
    guard.sendMsg(good)  # the one request it exists for passes
    assert raw.sent[-1] == good


# --- the handshake: exactly what the SDK's connect sends (fix-up item 1) ------------------------
SDK_HANDSHAKE = b"API\0" + comm.make_initial_msg("v100..226")  # ibapi 1052.1, no connect options
PLACE_FRAME = comm.make_msg_proto(OUT.PLACE_ORDER + PROTOBUF_MSG_ID, createPlaceOrderRequestProto(
    1, Contract(), Order()).SerializeToString())


def test_the_sdk_sends_one_version_range_frame_as_its_handshake(tws, cfg_path):
    assert XR.HANDSHAKE_VERSION_RANGE == b"v100..226"
    assert SDK_HANDSHAKE == b"API\x00\x00\x00\x00\x09v100..226"
    s = reader(cfg_path)
    s.connect()
    try:
        assert s._client.connectOptions is None
        with pytest.raises(ReadOnlyViolation):  # options can never be added on this client
            s._client.setConnectOptions("+PACEAPI")
    finally:
        s.disconnect()
    assert tws.wire[0] == SDK_HANDSHAKE  # what the SDK's connect really sent, byte for byte
    assert [w for w in tws.wire if w.startswith(b"API\0")] == [SDK_HANDSHAKE]


def _framed(body: bytes) -> bytes:
    return b"API\0" + struct.pack("!I", len(body)) + body


HOSTILE_HANDSHAKES = {
    "version-frame-then-an-order": SDK_HANDSHAKE + PLACE_FRAME,  # the review's probe
    "an-order-inside-the-version-frame": _framed(b"v100..226" + PLACE_FRAME),
    "an-order-instead-of-the-range": b"API\0" + PLACE_FRAME,
    "connect-options": b"API\0" + comm.make_initial_msg("v100..226 +PACEAPI"),
    "another-range": b"API\0" + comm.make_initial_msg("v100..999"),
    "a-trailing-nul": b"API\0" + comm.make_initial_msg("v100..226\0"),
    "the-prefix-alone": b"API\0",
    "a-length-too-short": b"API\0" + struct.pack("!I", 8) + b"v100..226",
    "a-length-too-long": b"API\0" + struct.pack("!I", 10) + b"v100..226",
}


@pytest.mark.parametrize("name", sorted(HOSTILE_HANDSHAKES))
def test_a_handshake_that_is_not_exactly_the_sdks_is_refused(name):
    c = XR._ExecutionsReadClient(EWrapper())
    c.serverVersion = lambda: 226
    raw = _RecordingRaw()
    guard = XR._ExecutionsGuardedConnection(raw, c)
    with pytest.raises(ReadOnlyViolation, match="API handshake refused"):
        guard.sendMsg(HOSTILE_HANDSHAKES[name])
    assert raw.sent == [] and not guard._handshake_sent
    with pytest.raises(ReadOnlyViolation, match="out-of-order"):  # still nothing passes
        guard.sendMsg(PLACE_FRAME)
    guard.sendMsg(SDK_HANDSHAKE)  # the SDK's own handshake then passes, once
    with pytest.raises(ReadOnlyViolation, match="refused by the executions reader"):
        guard.sendMsg(PLACE_FRAME)
    assert raw.sent == [SDK_HANDSHAKE]


def test_the_guard_asks_the_handshake_rule_every_guard_shares(monkeypatch):
    # The reader keeps no handshake rule of its own: its guard asks the one the read-only and order
    # guards ask (tradingbot.ibkr.session._handshake_problem). By behaviour: with that rule's
    # version range changed in the session module ONLY, the reader's guard refuses the SDK's
    # handshake and admits the changed one (a copy of the rule here would do neither).
    from tradingbot.ibkr import session as RS
    changed = b"API\0" + comm.make_initial_msg("v100..227")
    monkeypatch.setattr(RS, "HANDSHAKE_VERSION_RANGE", b"v100..227")
    c = XR._ExecutionsReadClient(EWrapper())
    c.serverVersion = lambda: 226
    raw = _RecordingRaw()
    guard = XR._ExecutionsGuardedConnection(raw, c)
    with pytest.raises(ReadOnlyViolation, match="API handshake refused"):
        guard.sendMsg(SDK_HANDSHAKE)
    assert raw.sent == [] and not guard._handshake_sent
    guard.sendMsg(changed)
    assert raw.sent == [changed]


def test_object_graph_of_a_connected_reader_reaches_no_unfiltered_send(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    try:
        tws.on["REQ_EXECUTIONS"] = lambda srv, c, r: c.push(error_frame(r.reqId, 321, "refused"))
        exc = _caught(s.executions)  # also walk an exception the reader hands out
        tws.on["REQ_EXECUTIONS"] = FakeOrderTws.executions_handler
        assert isinstance(exc, E.IbkrRequestError)
        reachable = _walk(s, exc)
        assert len(reachable) > 1000
        assert not [p for p, o in reachable if isinstance(o, socket.socket)
                    or type(o).__name__ == "FakeConnection"]
        assert any(type(o) is XR._ExecutionsGuardedConnection for _, o in reachable)
        wire, requests = list(tws.wire), list(tws.requests)
        assert _fire_send_like(reachable)
        assert tws.wire == wire and tws.requests == requests
        assert s.executions() == []
    finally:
        s.disconnect()


def test_inherited_read_methods_are_refused_before_anything_is_sent(tws, cfg_path):
    s = reader(cfg_path)
    s.connect()
    try:
        wire, budget = list(tws.wire), DEFAULT_HISTORICAL_PACER.sent_in_window()
        s._hist_pacer = DEFAULT_HISTORICAL_PACER
        hist = HistoricalBarsRequest(
            contract=HistoricalContract(con_id=CON_ID, exchange="ARCA"),
            end=datetime(2026, 3, 9, 14, 15, tzinfo=UTC), duration="1800 S", bar_size="1 min",
            what_to_show="TRADES", regular_hours_only=False)
        args = {"historical_bars": (hist,)}
        for name in XR.REFUSED_METHODS:
            with pytest.raises(ReadOnlyViolation, match="not available on the executions reader"):
                getattr(s, name)(*args.get(name, (object(),)))
        assert set(XR.REFUSED_METHODS) == {
            "resolve_contract", "discover_contracts", "option_chain_params", "account_summary",
            "positions", "quote", "quote_snapshot", "quote_stream_sample", "historical_bars",
            "open_quote_stream", "quote_streams", "close_quote_stream"}
        assert tws.wire == wire and s._pending == {} and s._positions is None
        assert DEFAULT_HISTORICAL_PACER.sent_in_window() == budget
    finally:
        s.disconnect()


# --- the reader's public surface and request ids, pinned (fix-up item 6) ---------------------------
# Every public name of the reader session, classified BY VALUE. A public method the base session
# gains later fails here until it is classified: refused (REFUSED_METHODS) or allowed (here).
ALLOWED_CALLABLES = frozenset({"connect", "disconnect", "executions", "threads_alive"})
REFUSED_CALLABLES = frozenset({
    "resolve_contract", "discover_contracts", "option_chain_params", "account_summary",
    "positions", "quote", "quote_snapshot", "quote_stream_sample", "historical_bars",
    "open_quote_stream", "quote_streams", "close_quote_stream"})
NOT_CALLABLE = frozenset({"masked_account", "max_quote_streams", "poisoned", "reader_joined",
                          "sdk_version", "state"})  # properties and constants: they send nothing


def test_the_reader_sessions_public_surface_is_pinned_by_value():
    cls = XR.ExecutionsReadSession
    public = {n for n in dir(cls) if not n.startswith("_")}
    callables = {n for n in public if callable(getattr(cls, n))}
    assert callables == ALLOWED_CALLABLES | REFUSED_CALLABLES
    assert public - callables == NOT_CALLABLE
    assert set(XR.REFUSED_METHODS) == REFUSED_CALLABLES
    for name in REFUSED_CALLABLES:  # each is the reader's own refusal, not the base method
        fn = getattr(cls, name)
        assert fn.__module__ == XR.__name__ and fn.__name__ == name and fn is not getattr(
            IbkrSession, name)
    assert cls.executions.__qualname__ == "ExecutionsReadSession.executions"


def test_the_request_id_base_is_the_order_sessions(tws, cfg_path):
    from tradingbot.ibkr_orders import session as order_session_module

    assert XR.REQ_ID_BASE == order_session_module.REQ_ID_BASE == 1_900_000_000
    s = reader(cfg_path)
    s.connect()
    try:
        s.executions()
    finally:
        s.disconnect()
    ids = {n: r.reqId for n, r in tws.requests if n in ("REQ_CONFIG", "REQ_EXECUTIONS")}
    assert ids == {"REQ_CONFIG": 1_900_000_001, "REQ_EXECUTIONS": 1_900_000_002}


def test_constructor_takes_only_the_config_and_timeouts_and_runs_the_real_preflight(cfg_path):
    assert_network_blocked()  # the production class below has the real preflight
    params = list(inspect.signature(XR.ExecutionsReadSession.__init__).parameters)
    assert params == ["self", "config", "connect_timeout", "request_timeout", "shutdown_timeout"]
    s = XR.ExecutionsReadSession(script.order_connection(cfg_path))
    assert s._preflight is run_preflight
    with pytest.raises(E.SessionStateError):
        XR.ExecutionsReadSession(object())  # only a validated paper connection config


# --- the constructor validates the config again (fix-up item 2) ------------------------------------
LIVE_ID = "U9990002"  # invented, live-style: not of the paper form


def test_the_reader_constructor_refuses_a_hand_built_live_style_id():
    # The passing counterpart, for the reader, of the census's known expected failure
    # tests/test_funded_lock_census_sdk.py::test_the_read_only_constructor_refuses_a_hand_built_
    # live_style_id (IbkrSession, strict xfail): the same hand-built config, refused here. The
    # census now carries this row too, beside that expected failure:
    # test_the_executions_reader_constructor_refuses_a_hand_built_live_style_id.
    cfg = PaperConnectionConfig(host="127.0.0.1", port=7497, client_id=17, account=LIVE_ID,
                                tws_profile_ini="/nonexistent/jts.ini", tws_os_user="nobody",
                                read_only_check="config-read", mode="paper")
    with pytest.raises(E.SessionStateError) as ei:
        XR.ExecutionsReadSession(cfg)
    assert "NonPaperAccount" in str(ei.value) and LIVE_ID not in str(ei.value)


HAND_BUILT = {  # a field changed after validation, the way only in-process code can
    "a-live-style-account": ({"account": LIVE_ID}, "NonPaperAccount"),
    "the-live-tws-port": ({"port": 7496}, "PortNotAllowed"),
    "the-live-gateway-port": ({"port": 4001}, "PortNotAllowed"),
    "a-non-loopback-host": ({"host": "10.0.0.5"}, "NonLoopbackHost"),
    "a-host-name": ({"host": "localhost"}, "NonLoopbackHost"),
    "a-mode-other-than-paper": ({"mode": "live"}, "ModeNotPaper"),
    "client-id-0": ({"client_id": 0}, "ConfigInvalid"),
    "a-malformed-account": ({"account": "not-an-account"}, "ConfigInvalid"),
    "another-read-only-check": ({"read_only_check": "none"}, "ConfigInvalid"),
    "a-relative-profile-path": ({"tws_profile_ini": "Jts/jts.ini"}, "ConfigInvalid"),
}


@pytest.mark.parametrize("name", sorted(HAND_BUILT))
def test_a_hand_built_config_is_refused_before_anything_else(cfg_path, monkeypatch, name):
    over, error = HAND_BUILT[name]
    cfg = dataclasses.replace(script.order_connection(cfg_path), **over)  # no validation runs

    def reached(*args, **kwargs):
        raise AssertionError("the base constructor was reached")

    monkeypatch.setattr(IbkrSession, "__init__", reached)  # nothing else may run first
    with pytest.raises(E.SessionStateError, match=error):
        XR.ExecutionsReadSession(cfg)


def test_only_what_the_validation_issues_is_accepted(cfg_path):
    issued = script.order_connection(cfg_path)

    @dataclasses.dataclass(frozen=True)
    class Lookalike(PaperConnectionConfig):  # the same fields, another class
        pass

    fake = Lookalike(**{f.name: getattr(issued, f.name) for f in dataclasses.fields(issued)})
    for value in (fake, object(), dataclasses.asdict(issued), None):
        with pytest.raises(E.SessionStateError):
            XR.ExecutionsReadSession(value)
    # the control: a validated config, and a copy equal to it, are accepted (values, not origin)
    for good in (issued, dataclasses.replace(issued)):
        s = XR.ExecutionsReadSession(good)
        assert s._cfg is good and s.state is SessionState.DISCONNECTED


def test_wrapper_callback_signatures_match_installed_sdk():
    overridden = [n for n, v in vars(XR._ExecutionsReadWrapper).items()
                  if callable(v) and not n.startswith("_")]
    assert len(overridden) == 18
    # every order, execution and commission callback of the SDK is overridden here
    traffic = {n for n in dir(EWrapper) if not n.startswith("_")
               and any(k in n.lower() for k in ("order", "exec", "commission"))}
    assert traffic == set(overridden)
    for name in overridden:
        ours = list(inspect.signature(getattr(XR._ExecutionsReadWrapper, name)).parameters)
        sdk = list(inspect.signature(getattr(EWrapper, name)).parameters)
        assert ours == sdk, name


# --- C. the same request and the same client id as the order session -----------------------------
def _execution_frames(raw_frames) -> list[tuple[int, ExecutionRequest]]:
    out = []
    for raw in raw_frames:
        if raw.startswith(b"API\0"):
            continue
        mid = int.from_bytes(raw[4:8], "big")
        if mid == OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID:
            out.append((mid, ExecutionRequest.FromString(raw[8:])))
    return out


def test_the_request_frame_and_client_id_equal_the_order_sessions(tws, cfg_path):
    order_cfg = load_order_config(cfg_path)
    init_for(order_cfg)
    tws.api_settings["readOnlyApi"] = False  # the order session's own setting
    o = OfflineTestSession(order_cfg)
    o.connect()
    try:
        o.executions()
    finally:
        o.disconnect()
    n_wire, n_req = len(tws.wire), len(tws.requests)
    tws.api_settings["readOnlyApi"] = True  # the reader's
    s = reader(cfg_path)
    s.connect()
    s.executions()
    s.disconnect()
    order_frames = _execution_frames(tws.wire[:n_wire])
    reader_frames = _execution_frames(tws.wire[n_wire:])
    assert order_frames and len(reader_frames) == 1
    (mid_a, a), (mid_b, b) = order_frames[-1], reader_frames[0]
    assert mid_a == mid_b == OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID  # both protobuf-framed
    # field by field, the request id apart
    assert [f.name for f, _ in a.ListFields()] == [f.name for f, _ in b.ListFields()] \
        == ["reqId", "executionFilter"]
    assert a.reqId != b.reqId
    assert [(f.name, v) for f, v in a.executionFilter.ListFields()] \
        == [(f.name, v) for f, v in b.executionFilter.ListFields()] \
        == [("clientId", 0), ("acctCode", PAPER)]
    a.ClearField("reqId")
    b.ClearField("reqId")
    assert a.SerializeToString() == b.SerializeToString()
    # the same client id: what each session sent in START_API
    starts = [r.clientId for n, r in tws.requests if n == "START_API"]
    assert starts == [CLIENT_ID, CLIENT_ID] == [order_cfg.connection.client_id] * 2
    assert [n for n, _ in tws.requests[n_req:]] == ["START_API", "REQ_CONFIG", "REQ_EXECUTIONS"]


def test_the_portfolio_service_and_the_reader_select_the_same_connection_and_request(tmp_path):
    # The PORTFOLIO campaign's order session exactly as its service assembles it: runtime mode
    # "paper", runtime.app.build_service -> runtime.paper.build_broker -> PortfolioPaperBroker over
    # PaperOrderSession, through the portfolio's own harness (tests/pf_harness.py: its two seams
    # are the test session over the fake TWS and a passing build-record check). Then, the service
    # stopped (the usage rule), the reader on the SAME order file the service loaded.
    import pf_harness as H

    from tradingbot.ibkr_orders.portfolio_binding import PortfolioPaperBroker

    assert_network_blocked()  # the autouse block holds before the harness adds its own
    with H.PortfolioRun(tmp_path / "run") as run:
        assert isinstance(run.broker, PortfolioPaperBroker)
        session, fake = run.session, run.tws
        order_config = run.config.paper.order_config  # the file the service loaded
        loaded = load_order_config(order_config)
        assert loaded.experiment.name == "paper-portfolio-1"
        assert session._cfg == loaded.connection  # what the service's session connected with
        session.executions()  # the order session's own executions request
        run.service.close()
        run.service = None
        n_wire = len(fake.wire)
        fake.api_settings["readOnlyApi"] = True  # the reader's gate: Read-Only API ON for the read
        s = reader(order_config)
        assert s._cfg == loaded.connection == session._cfg  # the same connection, field by field
        s.connect()
        try:
            s.executions()
        finally:
            s.disconnect()
        assert_closed(s)
    (mid_a, a), (mid_b, b) = _execution_frames(fake.wire[:n_wire])[-1], \
        _execution_frames(fake.wire[n_wire:])[0]
    assert mid_a == mid_b == OUT.REQ_EXECUTIONS + PROTOBUF_MSG_ID
    assert [(f.name, v) for f, v in a.executionFilter.ListFields()] \
        == [(f.name, v) for f, v in b.executionFilter.ListFields()] \
        == [("clientId", 0), ("acctCode", PAPER)]
    assert a.reqId != b.reqId
    a.ClearField("reqId")
    b.ClearField("reqId")
    assert a.SerializeToString() == b.SerializeToString()  # the same request, the id apart
    starts = [r.clientId for n, r in fake.requests if n == "START_API"]
    assert starts == [loaded.connection.client_id] * 2  # the service's session, then the reader


@pytest.mark.parametrize("name", sorted(ORDER_FILES))
def test_start_api_carries_the_order_loaders_client_id_over_several_files(tws, tmp_path, name):
    values = ORDER_FILES[name]
    path = write_cfg(tmp_path, **values)
    loaded = load_order_config(path)
    tws.managed_accounts = values["account"]  # the fake answers as that file's paper login
    tws.api_settings["socketPort"] = values["port"]
    s = reader(path)
    # what each session's handshake will use: the reader's, the loader's, the order session's
    assert s._cfg == loaded.connection == OfflineTestSession(loaded)._cfg
    s.connect()
    try:
        assert s.executions() == []
    finally:
        s.disconnect()
    assert [r.clientId for n, r in tws.requests if n == "START_API"] \
        == [loaded.connection.client_id] == [values["client_id"]]
    assert_closed(s)


def test_the_readers_connection_is_the_order_loaders_connection(cfg_path):
    assert script.order_connection(cfg_path) == load_order_config(cfg_path).connection
    assert script.order_connection(cfg_path).client_id == CLIENT_ID


# --- D. the script, over the fake ----------------------------------------------------------------
def test_read_prints_every_execution_complete_and_nothing_else(tws, run):
    manual_round_trip(tws)
    code, out, err, (s,) = run()
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0] == (f"executions reader: account DU…01, client id {CLIENT_ID} (the order "
                        "config's: the order session's client id)")
    assert lines[1:] == [
        row_line(1, "0000aaaa.00000001.01.01", "BOT", 0, 0),
        row_line(2, "0000aaaa.00000002.01.01", "SLD", 0, 0),
        row_line(3, "0000aaaa.00000003.01.01", "BOT", CLIENT_ID, 101),
        count_line(3, 0)]
    assert err == ""
    no_secret(out + err)
    assert tws.client_id == CLIENT_ID and len(tws.connections) == 1
    assert_closed(s)


def test_zero_executions_is_a_completed_read(tws, run):
    code, out, err, (s,) = run()
    assert code == 0 and err == ""
    assert out.splitlines()[-1] == (f"executions: 0 today, as TWS reports them to client id "
                                    f"{CLIENT_ID} (repeated execution ids ignored: 0)")
    no_secret(out)
    assert_closed(s)


def test_a_repeated_execution_id_is_reported_once(tws, run):
    row = (contract(), execution("0000aaaa.00000001.01.01"))
    tws.execs += [row, row]
    code, out, err, (s,) = run()
    assert code == 0, err
    assert out.count("0000aaaa.00000001.01.01") == 1
    assert out.splitlines()[-1].startswith("executions: 1 today")
    assert out.splitlines()[-1].endswith("(repeated execution ids ignored: 1)")
    assert_closed(s)


def test_a_request_that_times_out_exits_1(tws, run):
    tws.on["REQ_EXECUTIONS"] = lambda srv, c, r: None  # no answer at all
    code, out, err, (s,) = run("--timeout", "0.3")
    assert code == 1
    assert "IbkrTimeout" in err and "executions: " not in out
    no_secret(out + err)
    assert_closed(s)


def test_a_request_error_exits_1(tws, run):
    tws.on["REQ_EXECUTIONS"] = lambda srv, c, r: c.push(error_frame(
        r.reqId, 321, f"Error validating request for account {PAPER}"))
    code, out, err, (s,) = run()
    assert code == 1 and "IbkrRequestError" in err and "321" in err
    no_secret(out + err)
    assert_closed(s)


def _in_use(drop_after: float | None):
    def handler(srv, conn, req):
        srv.client_id = req.clientId
        conn.push(error_frame(-1, 326, "Unable to connect as the client id is already in use. "
                                       "Retry with a unique client id."))
        if drop_after is not None:  # TWS then closes the socket
            threading.Timer(drop_after, srv.drop).start()
    return handler


@pytest.mark.parametrize("drop_after", [None, 0.3], ids=["held", "then-closed"])
def test_client_id_in_use_exits_1_with_the_words_and_never_connects_again(tws, run, drop_after):
    tws.on["START_API"] = _in_use(drop_after)
    code, out, err, sessions = run()
    assert code == 1
    assert (f"client id {CLIENT_ID} is already in use (TWS error 326): "
            "the service is running: stop it") in err
    assert len(sessions) == 1 and len(tws.connections) == 1  # no second connect, with any id
    assert tws.names() == ["START_API"]
    assert [r.clientId for n, r in tws.requests if n == "START_API"] == [CLIENT_ID]
    no_secret(out + err)
    assert_closed(sessions[0])


def test_a_refused_identity_exits_1_and_requests_nothing(tws, run):
    tws.managed_accounts = OTHER_PAPER
    code, out, err, (s,) = run()
    assert code == 1 and "AccountIdentityError" in err
    assert tws.names() == ["START_API"]  # no config read, no executions request
    no_secret(out + err)
    assert_closed(s)


def test_a_refused_read_only_check_exits_1_and_requests_no_executions(tws, run):
    tws.api_settings["readOnlyApi"] = False
    code, out, err, (s,) = run()
    assert code == 1 and "ReadOnlySettingRefused" in err
    assert tws.names() == ["START_API", "REQ_CONFIG"]
    no_secret(out + err)
    assert_closed(s)


def test_a_foreign_account_row_in_the_answer_poisons_and_exits_1(tws, run):
    def foreign(srv, c, r):
        c.push(frame(IN.EXECUTION_DATA, ExecutionDetails(
            reqId=r.reqId, contract=contract(),
            execution=execution("0000bbbb.00000001.01.01", account=OTHER_PAPER))))
        c.push(frame(IN.EXECUTION_DATA_END, ExecutionDetailsEnd(reqId=r.reqId)))

    tws.on["REQ_EXECUTIONS"] = foreign
    code, out, err, (s,) = run()
    assert code == 1 and "AccountIdentityError" in err and "foreign account" in err
    assert "0000bbbb" not in out
    no_secret(out + err)
    assert_closed(s)


def _unasked_frames(tag: str) -> list[bytes]:
    """Other clients' order and execution traffic, as a master client receives it live."""
    c = contract()
    other = OrderProto(orderId=5, clientId=99, permId=5005, account=PAPER, action="BUY",
                       totalQuantity="1", orderType="LMT", lmtPrice=50.0, tif="DAY",
                       orderRef=f"{tag}-other-client")
    foreign = OrderProto(orderId=6, clientId=98, permId=5006, account=OTHER_PAPER,
                         action="SELL", totalQuantity="2", orderType="LMT", lmtPrice=51.0,
                         tif="DAY", orderRef=f"{tag}-foreign")
    return [
        frame(IN.OPEN_ORDER, OpenOrder(orderId=5, contract=c, order=other,
                                       orderState=OrderState(status="Submitted"))),
        frame(IN.OPEN_ORDER, OpenOrder(orderId=6, contract=c, order=foreign,
                                       orderState=OrderState(status="Submitted"))),
        frame(IN.ORDER_STATUS, OrderStatus(orderId=5, status="Submitted", filled="0",
                                           remaining="1", avgFillPrice=0.0, permId=5005,
                                           parentId=0, lastFillPrice=0.0, clientId=99,
                                           whyHeld="", mktCapPrice=0.0)),
        frame(IN.OPEN_ORDER_END, OpenOrdersEnd()),
        frame(IN.COMPLETED_ORDER, CompletedOrder(contract=c, order=foreign,
                                                 orderState=OrderState(status="Filled"))),
        frame(IN.COMPLETED_ORDERS_END, CompletedOrdersEnd()),
        frame(IN.ORDER_BOUND, OrderBound(permId=5005, clientId=99, orderId=5)),
        frame(IN.EXECUTION_DATA, ExecutionDetails(reqId=-1, contract=c, execution=execution(
            f"{tag}.live.01", client_id=99, order_id=5, price=50.25))),
        frame(IN.EXECUTION_DATA, ExecutionDetails(reqId=-1, contract=c, execution=execution(
            f"{tag}.foreign.01", account=OTHER_PAPER, client_id=98, order_id=6))),
        frame(IN.EXECUTION_DATA, ExecutionDetails(reqId=77, contract=c, execution=execution(
            f"{tag}.other-request.01"))),
        frame(IN.EXECUTION_DATA_END, ExecutionDetailsEnd(reqId=77)),
        frame(IN.COMMISSION_AND_FEES_REPORT, CommissionAndFeesReport(
            execId=f"{tag}.live.01", commissionAndFees=1.0, currency="USD")),
    ]


def test_every_callback_not_asked_for_is_ignored(tws, run):
    tws.extra_after_start = _unasked_frames("unasked-at-connect")  # during the connect

    def answer(srv, c, r):
        for raw in _unasked_frames("unasked-before"):
            c.push(raw)
        c.push(frame(IN.EXECUTION_DATA, ExecutionDetails(
            reqId=r.reqId, contract=contract(), execution=execution("0000aaaa.00000001.01.01"))))
        for raw in _unasked_frames("unasked-between"):
            c.push(raw)
        c.push(frame(IN.EXECUTION_DATA_END, ExecutionDetailsEnd(reqId=r.reqId)))
        for raw in _unasked_frames("unasked-after"):
            c.push(raw)

    tws.on["REQ_EXECUTIONS"] = answer
    code, out, err, (s,) = run()
    assert code == 0, err
    assert err == "" and "unasked" not in out
    assert [ln for ln in out.splitlines() if ln.startswith("execution ")] == [
        row_line(1, "0000aaaa.00000001.01.01", "BOT", 0, 0)]
    assert out.splitlines()[-1] == count_line(1, 0)
    assert not s.poisoned and s.internal_errors == [] and s.unrouted_errors == []
    assert s.duplicate_reports == 0 and s._pending == {}
    # nothing of the unasked traffic is held anywhere the session reaches
    held = [p for p, o in _walk(s) if isinstance(o, str) and "unasked" in o
            or isinstance(o, (bytes, bytearray)) and b"unasked" in o]
    assert held == []
    no_secret(out + err)
    assert_closed(s)


@pytest.mark.parametrize("path", ["success", "zero", "timeout", "identity", "read-only",
                                  "request-error", "in-use"])
def test_the_session_is_disconnected_on_every_path(tws, run, path):
    if path == "success":
        manual_round_trip(tws)
    elif path == "timeout":
        tws.on["REQ_EXECUTIONS"] = lambda srv, c, r: None
    elif path == "identity":
        tws.managed_accounts = OTHER_PAPER
    elif path == "read-only":
        tws.api_settings["readOnlyApi"] = False
    elif path == "request-error":
        tws.on["REQ_EXECUTIONS"] = lambda srv, c, r: c.push(error_frame(r.reqId, 162, "x"))
    elif path == "in-use":
        tws.on["START_API"] = _in_use(None)
    code, out, err, (s,) = run("--timeout", "0.3")
    assert code == (0 if path in ("success", "zero") else 1)
    assert_closed(s)
    assert all(not c.isConnected() for c in tws.connections)
    no_secret(out + err)


def _snapshot(*roots: Path) -> dict:
    snap = {}
    for root in roots:
        for p in [root, *sorted(root.rglob("*"))]:
            st = p.lstat()
            snap[str(p)] = (stat.S_IFMT(st.st_mode), st.st_mtime_ns, st.st_size,
                            p.read_bytes() if p.is_file() else sorted(os.listdir(p)))
    return snap


def test_the_script_writes_nothing(tws, run, tmp_path, monkeypatch):
    work, conf = tmp_path / "work", tmp_path / "conf"
    work.mkdir()
    conf.mkdir(mode=0o700)
    (work / "keep.txt").write_text("invented\n")
    path = write_cfg(conf, client_id=CLIENT_ID)
    manual_round_trip(tws)
    dirs = [work, conf, conf / "state"]
    before = _snapshot(work, conf)
    monkeypatch.chdir(work)
    for d in dirs:
        os.chmod(d, 0o500)  # read-only: a write would raise
    try:
        code, out, err, (s,) = run(path=path)
    finally:
        for d in dirs:
            os.chmod(d, 0o700)
    assert code == 0, err
    assert out.splitlines()[-1].startswith("executions: 3 today")
    assert _snapshot(work, conf) == before  # every file's bytes and mtime, every listing
    assert_closed(s)
