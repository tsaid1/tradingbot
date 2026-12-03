"""``ExecutionsReadSession``: today's executions of the paper account, read under one client id,
and nothing else (the first-session package's Part B1).

A separate, narrow subclass of the read-only ``IbkrSession``. ``session.py`` is not changed: its
``ALLOWED_OUT_MESSAGES`` and ``ALLOWED_CLIENT_METHODS`` still refuse the executions request, so the
check, the bars and the discovery tools cannot send it. Every gate of the base session applies
unchanged, in its order: the local preflight (paper profile and listener owner, before any socket),
the server version, the identity gate (every ``managedAccounts`` must be exactly the configured
paper account), the read-only verification (TWS's Read-Only API ON, localhost only, the configured
port) and the bounded disconnect. What this class changes:

* ``_ExecutionsReadClient``: deny by default over its OWN set ``EXECUTIONS_READ_CLIENT_METHODS``:
  the connect, run and disconnect plumbing, the read-only check's ``reqConfigProtoBuf`` and
  ``reqExecutionsProtoBuf``. No contract, account, position, market-data or historical method; no
  order method of any kind.
* ``_ExecutionsGuardedConnection``: the wire choke point. It passes one ``API\\0`` handshake only
  if it is exactly the SDK's (one length-prefixed frame holding the SDK's version range), then
  only frames whose id is in ``EXECUTIONS_READ_OUT_MESSAGES``: what the connect path sends
  (START_API by the SDK's connect, REQ_CONFIG by the read-only check) and REQ_EXECUTIONS.
* both sets are written out BY VALUE, not derived from the base sets: a later addition to the
  read-only adapter does not reach this session (the order session keeps its read ids explicit for
  the same reason).
* ``executions()``: one executions request with the filter the order session builds (an
  ``ExecutionFilter`` with the account code and nothing else, through the SDK's
  ``createExecutionRequestProto``), until ``execDetailsEnd``. Only the rows of that request are
  kept, each reduced to the execution id, its time, the contract id, the side, the quantity and the
  execution's own client id and order id: never a price, an order reference, a symbol or the
  account. A row of that request naming another account poisons the session, as in the base.
* every other callback a master client receives is ignored: open orders, order statuses, completed
  orders, commission reports, bound orders and executions that were not asked for (live ones, or
  another request id). Nothing of them is stored, printed or raised.
* the base session's other read methods are refused before anything is sent.
* the constructor validates the connection config again over its own fields (the base checks only
  its type and mode): a config built by hand with a live-style account, a live port or a
  non-loopback host is refused before anything else.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn

from ibapi.client import EClient
from ibapi.client_utils import createExecutionRequestProto
from ibapi.common import PROTOBUF_MSG_ID
from ibapi.const import UNSET_DECIMAL
from ibapi.execution import ExecutionFilter
from ibapi.message import OUT
from ibapi.server_versions import MAX_CLIENT_VER, MIN_CLIENT_VER

from tradingbot.ibkr.config import PaperConnectionConfig, validate_config
from tradingbot.ibkr.errors import (
    AccountIdentityError,
    ConfigError,
    ReadOnlyViolation,
    SessionStateError,
)
from tradingbot.ibkr.identity import check_row_account
from tradingbot.ibkr.session import IbkrSession, _denied, _outgoing_msg_id, _Wrapper

# --- the executions reader's allow-lists, by value -------------------------------------------------
# Outgoing ids: exactly what the connect path sends (START_API from EClient.connect; REQ_CONFIG from
# the read-only check) plus the one request this session exists for. Nothing else: no contract,
# market-data, account, position or historical request, and no order message.
EXECUTIONS_READ_OUT_MESSAGES = frozenset({OUT.START_API, OUT.REQ_CONFIG, OUT.REQ_EXECUTIONS})
# Client methods: the lifecycle the SDK itself calls on connect, run, disconnect and the send path
# (the same twenty names as the read-only adapter's lifecycle), the read-only check's config read,
# and the protobuf executions request. The text-or-protobuf ``reqExecutions`` wrapper stays denied.
EXECUTIONS_READ_CLIENT_METHODS = frozenset({
    "connect", "disconnect", "isConnected", "run", "reset", "setConnState", "checkConnected",
    "validateInvalidSymbols", "useProtoBuf", "serverVersion", "twsConnectionTime", "logRequest",
    "msgLoopTmo", "msgLoopRec", "keyboardInterrupt", "keyboardInterruptHard", "sendMsg",
    "sendMsgProtoBuf", "startApi", "startApiProtoBuf",
    "reqConfigProtoBuf",
    "reqExecutionsProtoBuf",
})
# Request ids live above every order id (as in the order session), so an error a master client
# receives for some client's order can never be routed to this session's request.
REQ_ID_BASE = 1_900_000_000
# The base session's request and quote-stream methods, refused here before anything is sent. The
# reader's whole public surface is pinned by value in its tests: a public method the base gains
# later fails that test until it is classified (refused here, or allowed there).
REFUSED_METHODS = ("resolve_contract", "discover_contracts", "option_chain_params",
                   "account_summary", "positions", "quote", "quote_snapshot",
                   "quote_stream_sample", "historical_bars", "open_quote_stream",
                   "quote_streams", "close_quote_stream")


@dataclass(frozen=True)
class ExecutionRow:
    """One execution as this reader keeps it. No price, order reference, symbol or account."""

    exec_id: str
    time: str
    con_id: int
    side: str  # as TWS reports it: BOT (bought) or SLD (sold)
    quantity: Decimal | None  # None: TWS sent no quantity
    client_id: int  # the client that placed the order (0 for an order placed in TWS by hand)
    order_id: int  # that client's order id (0 for an order placed in TWS by hand)


def _quantity(value: Any) -> Decimal | None:
    if value is None or value == UNSET_DECIMAL:
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


# --- the guarded connection (a module-private registry, as in tradingbot.ibkr.session) ---------
_RAW: dict[int, Any] = {}
_TOKENS = itertools.count(1)
_RAW_METHODS = frozenset({"connect", "disconnect", "isConnected", "recvMsg", "sendMsg"})


def _raw_call(guard: _ExecutionsGuardedConnection, name: str, *args: Any) -> Any:
    """Call ``name`` on the raw connection, never binding it to a local; an exception leaves with
    its traceback, context and cause cut (see ``tradingbot.ibkr.session._raw_call``)."""
    if name not in _RAW_METHODS:
        raise ReadOnlyViolation(f"connection method {name!r} is not exposed")
    err: BaseException | None = None
    try:
        return getattr(_RAW[guard._token], name)(*args)
    except BaseException as exc:  # noqa: BLE001 - re-raised below, stripped
        err = exc
    err.__traceback__ = None
    err.__context__ = err.__cause__ = None
    raise err


# The one handshake the SDK's connect sends: ``API\0``, then ONE length-prefixed frame whose body is
# the version range ``v<MIN_CLIENT_VER>..<MAX_CLIENT_VER>`` (ibapi 1052.1: ``v100..226``). The SDK
# appends `` <connectOptions>`` only when options were set, and ``setConnectOptions`` is denied on
# this client, so it never sends one. Anything else after the four prefix bytes (a second frame,
# a framed request, options, another range, a length that does not match) is refused.
HANDSHAKE_PREFIX = b"API\0"
HANDSHAKE_VERSION_RANGE = b"v%d..%d" % (MIN_CLIENT_VER, MAX_CLIENT_VER)


def _check_handshake(msg: bytes) -> None:
    frame = msg[len(HANDSHAKE_PREFIX):]
    if len(frame) < 4 or int.from_bytes(frame[:4], "big") != len(frame) - 4:
        raise ReadOnlyViolation("API handshake refused: not exactly one length-prefixed frame")
    if frame[4:] != HANDSHAKE_VERSION_RANGE:
        raise ReadOnlyViolation("API handshake refused: the body is not the SDK's version range")


class _ExecutionsGuardedConnection:
    """Stands in for the SDK ``Connection``: allows the one ``API\\0`` handshake, exactly as the
    SDK builds it (``_check_handshake``), then only well-formed frames whose id is in
    ``EXECUTIONS_READ_OUT_MESSAGES``. Exposes exactly the five methods the SDK uses and holds no
    reference to the raw connection."""

    __slots__ = ("_client", "_handshake_sent", "_token")  # no __weakref__

    def __init__(self, raw, client: EClient) -> None:
        self._token = next(_TOKENS)
        _RAW[self._token] = raw
        self._client = client
        self._handshake_sent = False

    def __del__(self) -> None:
        _RAW.pop(getattr(self, "_token", None), None)

    def sendMsg(self, msg: bytes):
        if not isinstance(msg, (bytes, bytearray)):
            raise ReadOnlyViolation("outgoing frame must be bytes")
        msg = bytes(msg)
        if msg.startswith(HANDSHAKE_PREFIX):
            if self._handshake_sent:
                raise ReadOnlyViolation("a second API handshake frame is refused")
            _check_handshake(msg)
            self._handshake_sent = True
            return _raw_call(self, "sendMsg", msg)
        if (not self._handshake_sent or len(msg) < 8
                or int.from_bytes(msg[:4], "big") != len(msg) - 4):
            raise ReadOnlyViolation("malformed or out-of-order outgoing frame refused")
        mid = _outgoing_msg_id(msg, self._client.serverVersion())
        if mid not in EXECUTIONS_READ_OUT_MESSAGES:
            raise ReadOnlyViolation(f"outgoing message id {mid} refused by the executions reader")
        return _raw_call(self, "sendMsg", msg)

    def connect(self):
        return _raw_call(self, "connect")

    def disconnect(self):
        return _raw_call(self, "disconnect")

    def isConnected(self) -> bool:
        return bool(_raw_call(self, "isConnected"))

    def recvMsg(self) -> bytes:
        return _raw_call(self, "recvMsg")


class _ExecutionsReadClient(EClient):
    """``EClient`` with every method outside ``EXECUTIONS_READ_CLIENT_METHODS`` replaced by one
    that raises, both send primitives refusing ids outside ``EXECUTIONS_READ_OUT_MESSAGES``, and
    ``conn`` always wrapped in ``_ExecutionsGuardedConnection`` (exactly that type)."""

    @property
    def conn(self):
        return self.__dict__.get("_guarded_conn")

    @conn.setter
    def conn(self, value) -> None:
        self.__dict__["_guarded_conn"] = (
            None if value is None or type(value) is _ExecutionsGuardedConnection
            else _ExecutionsGuardedConnection(value, self))

    def sendMsg(self, msgId: int, msg: str):
        if msgId not in EXECUTIONS_READ_OUT_MESSAGES:
            raise ReadOnlyViolation(f"outgoing message id {msgId} is not allowed (executions reader)")
        return super().sendMsg(msgId, msg)

    def sendMsgProtoBuf(self, msgId: int, msg: bytes):
        if msgId - PROTOBUF_MSG_ID not in EXECUTIONS_READ_OUT_MESSAGES:
            raise ReadOnlyViolation(
                f"outgoing protobuf message id {msgId} is not allowed (executions reader)")
        return super().sendMsgProtoBuf(msgId, msg)


for _name in dir(EClient):
    if (not _name.startswith("_") and callable(getattr(EClient, _name))
            and _name not in EXECUTIONS_READ_CLIENT_METHODS):
        setattr(_ExecutionsReadClient, _name, _denied(_name))
del _name


class _ExecutionsReadWrapper(_Wrapper):
    """The base callbacks, plus the executions of this session's request. The order and execution
    traffic a master client receives live is overridden to do nothing at all (the SDK's defaults
    would only log, to a silenced logger). Signatures match ibapi 1052.1 (asserted in tests)."""

    def execDetails(self, reqId, contract, execution):
        self._call(self._s._on_exec_details, reqId, contract, execution)

    def execDetailsEnd(self, reqId):
        self._call(self._s._on_end, reqId)

    # --- ignored: never stored, never printed, never an error -----------------------------------
    def executionDetailsProtoBuf(self, executionDetailsProto):
        pass

    def executionDetailsEndProtoBuf(self, executionDetailsProto):
        pass

    def openOrder(self, orderId, contract, order, orderState):
        pass

    def openOrderProtoBuf(self, openOrderProto):
        pass

    def openOrderEnd(self):
        pass

    def openOrdersEndProtoBuf(self, openOrdersEndProto):
        pass

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId,
                    lastFillPrice, clientId, whyHeld, mktCapPrice):
        pass

    def orderStatusProtoBuf(self, orderStatusProto):
        pass

    def completedOrder(self, contract, order, orderState):
        pass

    def completedOrderProtoBuf(self, completedOrderProto):
        pass

    def completedOrdersEnd(self):
        pass

    def completedOrdersEndProtoBuf(self, completedOrdersEndProto):
        pass

    def commissionAndFeesReport(self, commissionAndFeesReport):
        pass

    def commissionAndFeesReportProtoBuf(self, commissionAndFeesReportProto):
        pass

    def orderBound(self, permId, clientId, orderId):
        pass

    def orderBoundProtoBuf(self, orderBoundProto):
        pass


def _revalidated(config: object) -> PaperConnectionConfig:
    """The connection rules again, over the config's own fields: a config built by hand in-process
    (a live-style account, a live port, a non-loopback host, any other rule) is refused with
    ``SessionStateError`` before anything else, as is anything that is not exactly what
    ``validate_config`` issues for those fields (another type, a subclass)."""
    if not isinstance(config, PaperConnectionConfig):
        raise SessionStateError("the executions reader needs a validated PaperConnectionConfig")
    try:
        checked = validate_config({f.name: getattr(config, f.name) for f in fields(config)})
    except ConfigError as exc:
        raise SessionStateError(f"the executions reader refuses this connection config: "
                                f"{type(exc).__name__}: {exc}") from None
    if checked != config:
        raise SessionStateError("the executions reader refuses this connection config: it is not "
                                "what the connection validation issues for its own fields")
    return checked


def _refused(name: str):
    def method(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise ReadOnlyViolation(f"{name} is not available on the executions reader")

    method.__name__ = name
    return method


class ExecutionsReadSession(IbkrSession):
    """Read-only paper session that can read today's executions and nothing else. Use as a
    context manager::

        with ExecutionsReadSession(config) as s:
            rows = s.executions()
    """

    def __init__(self, config: PaperConnectionConfig, *, connect_timeout: float = 15.0,
                 request_timeout: float = 10.0, shutdown_timeout: float = 5.0) -> None:
        """Only the config and timeouts: no parameter replaces or skips the local preflight, the
        identity gate or the read-only verification (structural test). The config is validated
        again first (``_revalidated``): the base constructor checks only its type and mode."""
        _revalidated(config)
        super().__init__(config, connect_timeout=connect_timeout,
                         request_timeout=request_timeout,
                         shutdown_timeout=shutdown_timeout)  # preflight: always run_preflight
        self._wrapper = _ExecutionsReadWrapper(self)
        self._client = _ExecutionsReadClient(self._wrapper)  # the read-only client is discarded
        self._next_req_id = REQ_ID_BASE
        self.duplicate_reports = 0  # rows of the request repeating an execution id already kept

    def __repr__(self) -> str:
        return (f"ExecutionsReadSession(state={self._state.value}, "
                f"account={self.masked_account!r})")

    def executions(self, *, timeout: float | None = None) -> list[ExecutionRow]:
        """One executions request filtered to the configured account (``ExecutionFilter`` with
        ``acctCode`` and nothing else, as the order session builds it), until ``execDetailsEnd``.
        TWS returns the current day's executions. A repeated execution id is kept once."""
        flt = ExecutionFilter()
        flt.acctCode = self._cfg.account
        return self._request(
            "executions", lambda rid: self._client.reqExecutionsProtoBuf(
                createExecutionRequestProto(rid, flt)), None, timeout or self._request_timeout,
            cancel_always=False, build=lambda p: list(p.rows))

    def _on_exec_details(self, req_id, contract, execution) -> None:
        with self._cond:
            p = self._pending.get(req_id)
            if p is None or p.kind != "executions" or p.done:
                return  # not asked for (a master client's live traffic): dropped unread
        try:
            check_row_account(execution.acctNumber, self._cfg.account, "execDetails")
        except AccountIdentityError as exc:
            self._poison(exc)
            return
        row = ExecutionRow(
            exec_id=str(execution.execId or ""), time=str(execution.time or ""),
            con_id=int(contract.conId or 0), side=str(execution.side or ""),
            quantity=_quantity(execution.shares), client_id=int(execution.clientId or 0),
            order_id=int(execution.orderId or 0))
        with self._cond:
            if self._pending.get(req_id) is not p or p.done:
                return
            if row.exec_id and any(r.exec_id == row.exec_id for r in p.rows):
                self.duplicate_reports += 1
                return
            p.rows.append(row)


for _name in REFUSED_METHODS:
    setattr(ExecutionsReadSession, _name, _refused(_name))
del _name

__all__ = ["EXECUTIONS_READ_CLIENT_METHODS", "EXECUTIONS_READ_OUT_MESSAGES", "REFUSED_METHODS",
           "ExecutionRow", "ExecutionsReadSession"]
