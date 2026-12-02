"""Index-fired orders, the broker-SDK half of the seam (paper-test-3). Requires ``ibapi``.

* ``sdk_order(proposed, wire_ref)`` turns one ``guard.ProposedOrder`` (for an index exit: "SELL n
  at market when the index trades at or below / above L", built by the session from
  ``conditions.index_exit_spec``) into the SDK's ``Order`` with its ``PriceCondition``, its
  one-cancels-all group and the condition flags. ``place_request`` frames it as the protobuf
  PLACE_ORDER request with the flags' presence made explicit.
* ``read_echo(order_id, order)`` reads the broker's echo back from the SDK's decoded ``Order``
  (``EWrapper.openOrder``) into a plain ``conditions.ConditionEcho``; ``echo_presence`` lists the
  order fields the raw protobuf message carried (``EWrapper.openOrderProtoBuf``).

SDK facts used, all from the ibapi 1052.1 source in the environment:
``order_condition.PriceCondition(triggerMethod, conId, exch, isMore, price)`` (``isMore`` True is
">=", False "<=", ``OperatorCondition.__str__``); ``client_utils.createPriceConditionProto`` writes
type, conjunction, isMore, conId, exchange, price and trigger method;
``client_utils.createOrderProto`` writes ``conditionsCancelOrder`` / ``conditionsIgnoreRth`` only
when True (an absent field's meaning at TWS is not in the source: their presence is made explicit
here, False, as ``session._proto`` does for ``transmit`` and ``outsideRth``);
``conditionsIncludeOvernight`` is left absent (the SDK refuses to send it below server version 226,
``EClient.validateOrderParameters``). The decoding side is described in ``conditions.py``.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from ibapi.client_utils import createPlaceOrderRequestProto
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.order_condition import OrderCondition as SdkOrderCondition
from ibapi.order_condition import PriceCondition
from ibapi.protobuf.PlaceOrderRequest_pb2 import PlaceOrderRequest

from tradingbot.ibkr_orders.conditions import (
    PRICE,
    ConditionEcho,
    EchoedCondition,
    OrderCondition,
)
from tradingbot.ibkr_orders.guard import ProposedOrder

# The order fields whose presence in the broker's echo is recorded (evidence only).
ECHO_FIELDS = ("conditionsCancelOrder", "conditionsIgnoreRth", "conditionsIncludeOvernight",
               "ocaGroup", "ocaType", "parentId", "orderType", "lmtPrice", "auxPrice")


def price_condition(c: OrderCondition) -> PriceCondition:
    """The SDK's price condition for one wire condition. Any other kind raises: a condition is
    never dropped silently (the guard refuses it before this is reached)."""
    if c.kind != PRICE:
        raise ValueError(f"only a price condition can be built, not {c.kind!r}")
    return PriceCondition(triggerMethod=int(c.trigger_method), conId=int(c.con_id),
                          exch=c.exchange, isMore=bool(c.is_more), price=float(c.price))


def sdk_order(p: ProposedOrder, wire_ref: str) -> Order:
    """The SDK ``Order`` for ``p`` exactly as guarded: side, quantity, type, DAY, account, the
    wire reference (experiment prefix included), parent, prices, the one-cancels-all group and
    its type, every condition, and the two condition flags."""
    o = Order()
    o.action, o.totalQuantity, o.orderType, o.tif = p.action, p.quantity, p.order_type, p.tif
    o.account, o.orderRef, o.parentId = p.account, wire_ref, p.parent_id
    if p.limit_price is not None:
        o.lmtPrice = float(p.limit_price)
    if p.stop_price is not None:
        o.auxPrice = float(p.stop_price)
    if p.oca_group:
        o.ocaGroup, o.ocaType = p.oca_group, int(p.oca_type)
    o.conditions = [price_condition(c) for c in p.conditions]
    o.conditionsCancelOrder = bool(p.conditions_cancel_order)
    o.conditionsIgnoreRth = bool(p.conditions_ignore_rth)
    return o


def place_request(order_id: int, contract: Contract, order: Order, *, transmit: bool,
                  outside_rth: bool) -> PlaceOrderRequest:
    """The protobuf PLACE_ORDER request. ``transmit`` and ``outsideRth`` always carry explicit
    presence (as for every order of the session); with conditions, so do
    ``conditionsCancelOrder`` and ``conditionsIgnoreRth``."""
    req = createPlaceOrderRequestProto(order_id, contract, order)
    req.order.transmit = bool(transmit)
    req.order.outsideRth = bool(outside_rth)
    if order.conditions:
        req.order.conditionsCancelOrder = bool(order.conditionsCancelOrder)
        req.order.conditionsIgnoreRth = bool(order.conditionsIgnoreRth)
    return req


def _dec(value) -> Decimal | None:
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def read_echo(order_id: int, order: Order, present: tuple[str, ...] = ()) -> ConditionEcho:
    """The conditions and group of ``order`` (the SDK's decoding of the broker's open-order
    message) as a plain record. A condition of another type is kept with its type (and nothing
    else), so a comparison sees it; nothing is dropped."""
    echoed = []
    for c in list(getattr(order, "conditions", None) or ()):
        kind = getattr(c, "condType", None)
        if kind == SdkOrderCondition.Price:
            echoed.append(EchoedCondition(
                type=kind, con_id=c.conId, exchange=c.exchange, is_more=c.isMore,
                price=_dec(c.price), trigger_method=c.triggerMethod,
                conjunction=getattr(c, "isConjunctionConnection", None)))
        else:
            echoed.append(EchoedCondition(type=kind, con_id=None, exchange=None, is_more=None,
                                          price=None, trigger_method=None, conjunction=None))
    return ConditionEcho(
        order_id=int(order_id), order_type=str(order.orderType or ""),
        action=str(order.action or ""), quantity=str(_dec(order.totalQuantity) or ""),
        parent_id=int(order.parentId or 0), conditions=tuple(echoed),
        cancel_order=bool(order.conditionsCancelOrder),
        ignore_rth=bool(order.conditionsIgnoreRth),
        include_overnight=bool(getattr(order, "conditionsIncludeOvernight", False)),
        oca_group=str(order.ocaGroup or ""), oca_type=int(order.ocaType or 0),
        present=tuple(present))


def echo_presence(order_proto) -> tuple[str, ...]:
    """The fields of ``ECHO_FIELDS`` (and ``conditions``) that the raw protobuf order carried."""
    out = [f for f in ECHO_FIELDS if order_proto.HasField(f)]
    if len(order_proto.conditions):
        out.append(f"conditions[{len(order_proto.conditions)}]")
    return tuple(out)


def wire_conditions(order_proto) -> list[dict]:
    """Each condition of a protobuf order as the message carried it: present fields only."""
    names = ("type", "isConjunctionConnection", "isMore", "conId", "exchange", "price",
             "triggerMethod")
    return [{n: getattr(c, n) for n in names if c.HasField(n)} for c in order_proto.conditions]
