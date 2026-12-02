"""Index-fired orders, the SDK-free half of the seam (paper-test-3; docs/IBKR_PAPER_ORDERS.md).

What a caller asks for, what the guard and the wire see, and what the broker echoes back, as plain
records; the SDK half (``index_orders.py``) turns them into the broker SDK's objects and back.

* ``IndexTrigger``: "when the index trades at or ABOVE / at or BELOW ``level``" (the words of the
  execution core's ``ConditionDirection``). ``index_exit_spec`` makes the one order paper-test-3
  allows with it: SELL ``quantity`` at market when the index crosses the level.
* ``OrderCondition``: one condition exactly as it goes on the wire (``ProposedOrder.conditions``).
  The session builds it from an ``IndexTrigger`` and its own resolved index; the guard refuses
  anything but ONE price condition on that index (``order_guard``), never dropping one silently.
* ``ConditionEcho`` / ``EchoedCondition``: the condition and the one-cancels-all group as the
  broker's own open-order message carries them, as the SDK decodes it (``index_orders.read_echo``).
  ``echo_differences`` compares it with what was sent.

How the echo arrives (ibapi 1052.1 source, ``decoder.py`` ``processOpenOrderMsgProtoBuf``): TWS
sends an OPEN_ORDER protobuf message; the SDK first hands the raw message to
``EWrapper.openOrderProtoBuf`` (field presence intact), then decodes it with
``decoder_utils.decodeOrder`` (``decodeConditions``: one ``PriceCondition`` per condition of type
1, each attribute set ONLY if the field is present, else the constructor's ``None``; the order's
``conditionsCancelOrder`` / ``conditionsIgnoreRth`` / ``ocaType`` set only if present, else the
``Order()`` defaults False / False / 0) and calls ``EWrapper.openOrder(orderId, contract, order,
orderState)``. The echo compared here is that decoded order, the SDK's own reading; whether each
field was present in the message is recorded beside it (``present``), never inferred.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from tradingbot.ibkr_orders.caps import PRICE_CONDITION_TYPE

if TYPE_CHECKING:  # pragma: no cover - typing only (guard and records import this module's users)
    from tradingbot.ibkr_orders.guard import ProposedOrder
    from tradingbot.ibkr_orders.records import OrderSpec

ABOVE = "ABOVE"  # released when the index trades at or above the level (SDK: isMore=True, ">=")
BELOW = "BELOW"  # released when the index trades at or below the level (SDK: isMore=False, "<=")
DIRECTIONS = (ABOVE, BELOW)
PRICE = "PRICE"  # the only condition kind any experiment allows


@dataclass(frozen=True)
class IndexTrigger:
    """What a caller asks for: release the order when the experiment's index trades at or
    ``direction`` ``level``. The session fills in the index contract and the trigger method."""

    direction: str  # ABOVE | BELOW
    level: Decimal


@dataclass(frozen=True)
class OrderCondition:
    """One condition exactly as the session will put it on the wire. ``kind`` other than
    ``PRICE``, a second condition, another contract or trigger method: refused by the guard."""

    kind: str
    con_id: int  # the index's contract id as the session resolved it (0: not resolved)
    exchange: str
    is_more: bool  # True: at or ABOVE price; False: at or BELOW price
    price: Decimal
    trigger_method: int


def index_exit_spec(order_ref: str, quantity: int, *, direction: str, level: Decimal) -> OrderSpec:
    """'SELL ``quantity`` at market when the index trades at or ``direction`` ``level``', as the
    order session places it (``PaperOrderSession.place``; as a bracket child, give the entry as
    ``specs[0]``). Nothing is checked here: the guard and the wire check decide."""
    from tradingbot.ibkr_orders.records import OrderSpec  # records imports the guard, which
    # imports this module: imported here, not at the top
    return OrderSpec(order_ref=order_ref, action="SELL", quantity=quantity, order_type="MKT",
                     index_triggers=(IndexTrigger(direction=direction, level=level),))


def condition_from_trigger(trigger: IndexTrigger, *, con_id: int, exchange: str,
                           trigger_method: int) -> OrderCondition:
    """The wire condition for ``trigger`` on the session's resolved index. An unknown direction
    yields a condition of another kind, which the guard refuses (never guessed, never dropped)."""
    direction = getattr(trigger, "direction", None)
    kind = PRICE if direction in DIRECTIONS else f"UNKNOWN_DIRECTION:{direction!r}"
    return OrderCondition(kind=kind, con_id=int(con_id or 0), exchange=exchange or "",
                          is_more=direction == ABOVE, price=getattr(trigger, "level", None),
                          trigger_method=trigger_method)


@dataclass(frozen=True)
class EchoedCondition:
    """One condition as the SDK decoded it from the broker's open-order message (``None``: the
    field was absent, the SDK left its constructor default)."""

    type: int | None
    con_id: int | None
    exchange: str | None
    is_more: bool | None
    price: Decimal | None
    trigger_method: int | None
    conjunction: bool | None  # isConjunctionConnection (meaningless for one condition: recorded)


@dataclass(frozen=True)
class ConditionEcho:
    """The conditions and the one-cancels-all group of one order as the broker echoed them."""

    order_id: int
    order_type: str
    action: str
    quantity: str
    parent_id: int
    conditions: tuple[EchoedCondition, ...]
    cancel_order: bool  # conditionsCancelOrder as decoded (absent: the SDK's False)
    ignore_rth: bool  # conditionsIgnoreRth as decoded (absent: the SDK's False)
    include_overnight: bool  # conditionsIncludeOvernight as decoded (absent: the SDK's False)
    oca_group: str
    oca_type: int  # as decoded (absent: the SDK's 0)
    present: tuple[str, ...] = ()  # the order fields the broker's message carried (presence)

    def as_dict(self) -> dict:
        return {"order_id": self.order_id, "order_type": self.order_type, "action": self.action,
                "quantity": self.quantity, "parent_id": self.parent_id,
                "conditions": [{"type": c.type, "con_id": c.con_id, "exchange": c.exchange,
                                "is_more": c.is_more,
                                "price": None if c.price is None else str(c.price),
                                "trigger_method": c.trigger_method,
                                "conjunction": c.conjunction} for c in self.conditions],
                "conditions_cancel_order": self.cancel_order,
                "conditions_ignore_rth": self.ignore_rth,
                "conditions_include_overnight": self.include_overnight,
                "oca_group": self.oca_group, "oca_type": self.oca_type,
                "present": list(self.present)}


def sent_as_dict(sent: ProposedOrder) -> dict:
    """What was sent, in the same shape as ``ConditionEcho.as_dict`` (evidence: both sides)."""
    return {"order_id": sent.order_id, "order_type": sent.order_type, "action": sent.action,
            "quantity": str(sent.quantity), "parent_id": sent.parent_id,
            "conditions": [{"type": PRICE_CONDITION_TYPE if c.kind == PRICE else c.kind,
                            "con_id": c.con_id, "exchange": c.exchange, "is_more": c.is_more,
                            "price": str(c.price), "trigger_method": c.trigger_method}
                           for c in sent.conditions],
            "conditions_cancel_order": sent.conditions_cancel_order,
            "conditions_ignore_rth": sent.conditions_ignore_rth,
            "oca_group": sent.oca_group, "oca_type": sent.oca_type}


def _same_price(sent: Decimal, echoed: Decimal | None) -> bool:
    try:
        return echoed is not None and Decimal(echoed) == Decimal(sent)
    except (InvalidOperation, TypeError, ValueError):
        return False


def _same_quantity(sent: Decimal, echoed: str) -> bool:
    try:
        return Decimal(echoed) == Decimal(sent)
    except (InvalidOperation, TypeError, ValueError):
        return False


def echo_differences(sent: ProposedOrder, echo: ConditionEcho | None) -> tuple[str, ...]:
    """Every way the broker's echo differs from what was sent: the order's side, type, quantity
    and parent; the number of conditions, each condition's type, index contract and exchange,
    level, direction and trigger method; the cancel-order and outside-hours flags and the
    overnight flag (never sent: the SDK's False); the one-cancels-all group and its type. Empty:
    the echo shows exactly what was sent. ``None`` (no open-order message): one difference."""
    if echo is None:
        return ("no open-order message from the broker for this order",)
    out: list[str] = []
    for name, a, b in (("action", sent.action, echo.action),
                       ("order type", sent.order_type, echo.order_type),
                       ("parent", sent.parent_id, echo.parent_id)):
        if a != b:
            out.append(f"{name}: sent {a!r}, echoed {b!r}")
    if not _same_quantity(sent.quantity, echo.quantity):
        out.append(f"quantity: sent {sent.quantity}, echoed {echo.quantity!r}")
    if len(echo.conditions) != len(sent.conditions):
        out.append(f"conditions: sent {len(sent.conditions)}, echoed {len(echo.conditions)}")
    for i, (c, e) in enumerate(zip(sent.conditions, echo.conditions)):
        want_type = PRICE_CONDITION_TYPE if c.kind == PRICE else None
        for name, a, b in (("type", want_type, e.type), ("index contract id", c.con_id, e.con_id),
                           ("exchange", c.exchange, e.exchange),
                           ("direction (isMore)", c.is_more, e.is_more),
                           ("trigger method", c.trigger_method, e.trigger_method)):
            if a != b:
                out.append(f"condition {i} {name}: sent {a!r}, echoed {b!r}")
        if not _same_price(c.price, e.price):
            out.append(f"condition {i} level: sent {c.price}, echoed {e.price}")
    if echo.cancel_order != sent.conditions_cancel_order:
        out.append(f"conditionsCancelOrder: sent {sent.conditions_cancel_order}, echoed "
                   f"{echo.cancel_order}")
    if echo.ignore_rth != sent.conditions_ignore_rth:
        out.append(f"conditionsIgnoreRth: sent {sent.conditions_ignore_rth}, echoed "
                   f"{echo.ignore_rth}")
    if echo.include_overnight is not False:  # never sent (left absent): the SDK's False
        out.append(f"conditionsIncludeOvernight: sent absent (False), echoed "
                   f"{echo.include_overnight}")
    if echo.oca_group != sent.oca_group:
        out.append(f"ocaGroup: sent {sent.oca_group!r}, echoed {echo.oca_group!r}")
    if sent.oca_group and echo.oca_type != sent.oca_type:
        out.append(f"ocaType: sent {sent.oca_type}, echoed {echo.oca_type}")
    return tuple(out)
