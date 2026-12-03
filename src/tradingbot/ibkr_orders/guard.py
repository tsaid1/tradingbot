"""The pre-trade guard: a pure function, called immediately before EVERY ``placeOrder`` (SDK-free).

``order_guard(order, ctx)`` returns ``ALLOW`` or a ``Refusal`` with a typed reason. It reads
nothing and writes nothing: everything it decides on is passed in (the proposed order, the
experiment caps, the durable submission count, the session-resolved contract, the current position
and working orders, the clock and the contract's liquid hours). The order session refuses to send
on anything but ``ALLOW``. The guard, not its caller, is the last line of defence: it re-checks
things the caller also checks (account, contract, side rules), because a caller bug must not be
enough to send an order outside the caps.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tradingbot.ibkr_orders.caps import ExperimentCaps
from tradingbot.ibkr_orders.conditions import PRICE, OrderCondition


class RefusalReason(str, Enum):
    EXPERIMENT_FINISHED = "EXPERIMENT_FINISHED"  # the submission cap is already used up
    SUBMISSION_CAP = "SUBMISSION_CAP"  # this order (or the rest of its bracket) would exceed it
    SUBMISSION_COUNT_UNKNOWN = "SUBMISSION_COUNT_UNKNOWN"
    SUBMISSION_COUNT_MISMATCH = "SUBMISSION_COUNT_MISMATCH"  # the broker shows more than the journal
    WRONG_ACCOUNT = "WRONG_ACCOUNT"
    WRONG_SYMBOL = "WRONG_SYMBOL"
    WRONG_SEC_TYPE = "WRONG_SEC_TYPE"
    WRONG_CURRENCY = "WRONG_CURRENCY"
    WRONG_CONTRACT_ID = "WRONG_CONTRACT_ID"
    MARKET_ORDER = "MARKET_ORDER"
    ORDER_TYPE_NOT_ALLOWED = "ORDER_TYPE_NOT_ALLOWED"
    TIF_NOT_ALLOWED = "TIF_NOT_ALLOWED"
    OUTSIDE_RTH_FLAG = "OUTSIDE_RTH_FLAG"
    OUTSIDE_LIQUID_HOURS = "OUTSIDE_LIQUID_HOURS"
    LIQUID_HOURS_UNKNOWN = "LIQUID_HOURS_UNKNOWN"
    CLOCK_NOT_AWARE = "CLOCK_NOT_AWARE"
    BAD_SIDE = "BAD_SIDE"
    QUANTITY_INVALID = "QUANTITY_INVALID"
    ORDER_QUANTITY_CAP = "ORDER_QUANTITY_CAP"
    POSITION_CAP = "POSITION_CAP"
    NOTIONAL_CAP = "NOTIONAL_CAP"
    PRICE_INVALID = "PRICE_INVALID"
    OFF_TICK_PRICE = "OFF_TICK_PRICE"
    TICK_UNKNOWN = "TICK_UNKNOWN"
    POSITION_UNKNOWN = "POSITION_UNKNOWN"
    # the broker's position read and the position implied by this session's own fills differ
    POSITION_DISAGREEMENT = "POSITION_DISAGREEMENT"
    SHORT_POSITION_PRESENT = "SHORT_POSITION_PRESENT"
    SHORT_SALE = "SHORT_SALE"  # a sell with nothing long to sell, and not a protective child
    SELL_EXCEEDS_POSITION = "SELL_EXCEEDS_POSITION"  # net of other working sells
    CHILD_INVALID = "CHILD_INVALID"  # a child that is not a SELL protecting a BUY parent
    ORDER_REF_MISSING = "ORDER_REF_MISSING"
    MODIFICATION_INVALID = "MODIFICATION_INVALID"  # changes side/type/contract/parent/TIF/account
    BUY_NOT_LIMIT = "BUY_NOT_LIMIT"  # a BUY STP becomes a market order when triggered
    STOP_NOT_PROTECTIVE = "STOP_NOT_PROTECTIVE"  # a SELL STP that neither protects nor reduces
    # --- paper-test-3: conditions, the conditional market SELL, one-cancels-all ---
    CONDITION_NOT_ALLOWED = "CONDITION_NOT_ALLOWED"  # the caps allow no condition at all
    CONDITION_COUNT = "CONDITION_COUNT"  # more conditions than the caps allow (one)
    # not a price condition fired by the caps' trigger method, or cancel-order / outside-RTH set
    CONDITION_KIND = "CONDITION_KIND"
    CONDITION_CONTRACT = "CONDITION_CONTRACT"  # not on the index the session itself resolved
    CONDITION_LEVEL_INVALID = "CONDITION_LEVEL_INVALID"  # not a positive level on the index tick
    MARKET_WITHOUT_CONDITION = "MARKET_WITHOUT_CONDITION"  # a market SELL with no condition
    # a conditional market SELL that neither protects a BUY parent nor reduces a held long
    MARKET_NOT_PROTECTIVE = "MARKET_NOT_PROTECTIVE"
    # no LIVE two-sided quote, each side at most the caps' age, to judge a market SELL's value
    MARKET_PRICE_UNKNOWN = "MARKET_PRICE_UNKNOWN"
    OCA_INVALID = "OCA_INVALID"  # a one-cancels-all group that is not the two exits of one entry
    # an amendment of a conditional order that changes anything but the condition's level
    CONDITIONAL_MODIFICATION_INVALID = "CONDITIONAL_MODIFICATION_INVALID"
    # --- paper-portfolio-1 (caps.portfolio): what replaces the three removed caps ---
    # the contract is not one the campaign journal recorded as confirmed at the broker
    CONTRACT_NOT_CONFIRMED = "CONTRACT_NOT_CONFIRMED"
    BALANCE_UNKNOWN = "BALANCE_UNKNOWN"  # an opening with no usable balance read for it
    # the balance read differs from the campaign's (the journal header) beyond the tolerance
    BALANCE_OUT_OF_TOLERANCE = "BALANCE_OUT_OF_TOLERANCE"
    FAMILY_NOTIONAL_CAP = "FAMILY_NOTIONAL_CAP"  # the contract's long notional after this BUY
    GROSS_EXPOSURE_CAP = "GROSS_EXPOSURE_CAP"  # everything held after this BUY, beyond the balance
    RISK_CAP = "RISK_CAP"  # a bracket's entry-to-stop risk beyond its share of the balance
    ENTRY_NOT_DAY = "ENTRY_NOT_DAY"  # a BUY that is not a DAY order (protection may be GTC)


@dataclass(frozen=True)
class Allow:
    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return "ALLOW"


ALLOW = Allow()


@dataclass(frozen=True)
class Refusal:
    reason: RefusalReason
    detail: str = ""

    def __bool__(self) -> bool:  # a refusal is never truthy
        return False


@dataclass(frozen=True)
class ProposedOrder:
    """Exactly the fields that will go on the wire (the session builds the protobuf from this)."""

    order_id: int
    order_ref: str
    account: str
    con_id: int
    symbol: str
    sec_type: str
    currency: str
    action: str  # "BUY" | "SELL"
    quantity: Decimal
    order_type: str  # IBKR orderType: "LMT", "STP", ...
    limit_price: Decimal | None
    stop_price: Decimal | None
    tif: str
    outside_rth: bool
    parent_id: int = 0  # 0 = no parent
    transmit: bool = True
    oca_group: str = ""
    # --- paper-test-3 (defaults: an order exactly as before) ---
    conditions: tuple[OrderCondition, ...] = ()  # every condition that will go on the wire
    conditions_cancel_order: bool = False  # Order.conditionsCancelOrder (must stay False)
    conditions_ignore_rth: bool = False  # Order.conditionsIgnoreRth (must stay False)
    oca_type: int = 0  # Order.ocaType of a paper-test-3 or paper-portfolio-1 group (earlier
    # experiments: see _proto)


@dataclass(frozen=True)
class WorkingOrder:
    """A non-terminal order on the account, as the broker (or this session) last reported it."""

    order_id: int
    con_id: int
    action: str
    remaining: Decimal
    parent_id: int = 0
    parent_working: bool = False  # the parent is itself still working (child not yet active)
    # its one-cancels-all group, the later of this session's send and the broker's echo; "" =
    # none or unknown (an order of another client or of an earlier session's journal);
    # paper-portfolio-1: only a group the broker's listing echoed with the caps' type
    oca_group: str = ""


@dataclass(frozen=True)
class ContractFacts:
    con_id: int
    symbol: str
    sec_type: str
    currency: str
    min_tick: Decimal | None
    time_zone_id: str
    liquid_hours: str


@dataclass(frozen=True)
class IndexFacts:
    """The index the session itself resolved for the caps' one allowed condition (paper-test-3)."""

    con_id: int
    symbol: str
    sec_type: str
    currency: str
    min_tick: Decimal | None


@dataclass(frozen=True)
class MarketQuote:
    """The experiment contract's quote a conditional market SELL's value is judged at
    (paper-test-3), read for that submission. ``bid_at`` / ``ask_at``: each side's own time as the
    read-only adapter dated it; ``live``: labelled LIVE with market-data type 1 delivered."""

    bid: Decimal | None
    ask: Decimal | None
    bid_at: datetime | None
    ask_at: datetime | None
    live: bool


@dataclass(frozen=True)
class PortfolioIdea:
    """paper-portfolio-1: the idea an ADDITION adds to, as the runtime's sizer found it in the
    execution core's ledger (the review's D1: the guard's own idea-level bounds, so that they do
    not rest on the sizer and the gateway alone): what it holds, its average price, its stop."""

    held: Decimal
    avg_price: Decimal | None
    stop_price: Decimal | None


@dataclass(frozen=True)
class PortfolioFacts:
    """paper-portfolio-1: what the session read for this evaluation. ``balance``: the broker's own
    reported balance (``PortfolioRules.balance_tag`` in its currency) read for this order, None when
    it could not be read or none was read (a SELL needs none); ``campaign_balance``: the journal
    header's; ``confirmed_con_ids``: the contracts the campaign journal confirmed at the broker;
    ``other_notional``: what the account holds in every OTHER contract (quantity x average cost,
    absolute), None when unknown."""

    balance: Decimal | None
    campaign_balance: Decimal | None
    confirmed_con_ids: frozenset[int]
    other_notional: Decimal | None = None
    idea: PortfolioIdea | None = None  # an addition's idea (None: an opening, or not an addition)


@dataclass(frozen=True)
class GuardContext:
    caps: ExperimentCaps
    submissions_used: int | None  # from the durable counter; None = unknown
    contract: ContractFacts  # what the session resolved for caps.symbol
    expected_account: str
    position: Decimal | None  # the broker's position read in contract.con_id; None = unknown
    working: Sequence[WorkingOrder]
    now: datetime
    # the position implied by the session's baseline read plus every fill it has received since
    # (executions and order statuses, the larger per order); None = unknown
    implied_position: Decimal | None
    # distinct orders of this experiment (orderRef prefix) the broker itself shows in open orders,
    # executions and completed orders, counted once per session before its first submission
    broker_submissions: int | None
    still_to_send: int = 0  # further placeOrder calls of the same bracket after this one
    parent: ProposedOrder | None = None  # set for a child of a bracket being placed now
    original: ProposedOrder | None = None  # set for a modification: the order as it stands
    # --- paper-test-3 (None / empty for every other experiment) ---
    index: IndexFacts | None = None  # the index the session resolved
    market_quote: MarketQuote | None = None  # read for this submission (a market SELL)
    bracket: tuple[ProposedOrder, ...] = ()  # every order of the bracket being placed now
    # a market SELL's value without a usable quote (``market_sell_value``): for an amendment of a
    # bracket child, its BUY parent's limit as the session sent it; for an exit of a held long,
    # the price this experiment's own BUY filled at (its executions)
    parent_limit: Decimal | None = None
    entry_fill_price: Decimal | None = None
    # --- paper-portfolio-1 (None for every other experiment) ---
    portfolio: PortfolioFacts | None = None


def _refuse(reason: RefusalReason, detail: str = "") -> Refusal:
    return Refusal(reason, detail)


def _on_tick(price: Decimal, tick: Decimal) -> bool:
    try:
        return (price / tick) == (price / tick).to_integral_value()
    except (InvalidOperation, ZeroDivisionError):
        return False


_SEGMENT = re.compile(r"^(\d{8}):(.*)$")
_RANGE = re.compile(r"^(?:(\d{8}):)?(\d{4})-(?:(\d{8}):)?(\d{4})$")


def parse_hours(text: str, time_zone_id: str) -> list[tuple[datetime, datetime]] | None:
    """IBKR ``liquidHours``/``tradingHours``. Both formats are accepted:
    ``20261111:0930-20261111:1600;20261112:CLOSED`` (current) and
    ``20261111:0930-1600,1700-1800;20261112:CLOSED`` (older). Returns aware intervals, or None when
    the text or the time zone cannot be understood (the guard then refuses). Only a REGION zone
    (``US/Eastern``, ``America/New_York``) is accepted: a fixed-offset or abbreviation zone
    (``EST``, ``EST5EDT``, ``UTC``, ``Etc/GMT+5``) would misplace the hours across daylight
    saving, so it is refused."""
    if (not isinstance(time_zone_id, str) or "/" not in time_zone_id
            or time_zone_id.split("/", 1)[0] in ("Etc", "SystemV")):
        return None
    try:
        tz = ZoneInfo(time_zone_id)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None
    out: list[tuple[datetime, datetime]] = []
    if not text or not isinstance(text, str):
        return None
    for seg in text.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        m = _SEGMENT.match(seg)
        if m is None:
            return None
        day, rest = m.groups()
        if rest == "CLOSED":
            continue
        for part in rest.split(","):
            r = _RANGE.match(part.strip())  # "0930-20261111:1600" or "0930-1600"
            if r is None:
                return None
            d1, t1, d2, t2 = r.groups()
            try:
                start = datetime.strptime((d1 or day) + t1, "%Y%m%d%H%M").replace(tzinfo=tz)
                end = datetime.strptime((d2 or d1 or day) + t2, "%Y%m%d%H%M").replace(tzinfo=tz)
            except ValueError:
                return None
            if end <= start:  # older format can roll past midnight
                end += timedelta(days=1)
            out.append((start, end))
    return out


def _in_hours(now: datetime, facts: ContractFacts) -> Refusal | None:
    intervals = parse_hours(facts.liquid_hours, facts.time_zone_id)
    if intervals is None:
        return _refuse(RefusalReason.LIQUID_HOURS_UNKNOWN,
                       f"cannot parse liquid hours {facts.liquid_hours!r} in "
                       f"{facts.time_zone_id!r}")
    if not any(start <= now < end for start, end in intervals):
        return _refuse(RefusalReason.OUTSIDE_LIQUID_HOURS, f"{now.isoformat()} is outside the "
                       "contract's liquid hours as reported by the broker")
    return None


def _other_working_sells(ctx: GuardContext, order: ProposedOrder) -> Decimal:
    """Working sells in the contract other than this order. One-cancels-other siblings count
    once, at the larger remaining; this order's own siblings do not count against it (they are
    the same protection). Siblings are children of the same parent; where the caps define a
    one-cancels-all type (``caps.oca_type``: paper-test-3) they must ALSO be in the same
    non-empty group (the independent review: only a confirmed one-cancels-all group justifies
    netting), else each counts on its own. paper-portfolio-1 pins the type too (its review's B3):
    the session reports a working order's group only when the broker's listing echoed it with the
    caps' type, so its stop and target net once only on that confirmed group. The earlier
    experiments' caps define none: the same parent, exactly as before."""
    grouped = bool(ctx.caps.oca_type)
    mine = order.oca_group
    if ctx.caps.portfolio is not None:
        # paper-portfolio-1 (the review's round 2): this order's own group only as the broker's
        # listing confirmed it (an amendment's group otherwise comes from its track, unfiltered)
        own = next((w for w in ctx.working if w.order_id == order.order_id), None)
        mine = own.oca_group if own is not None else order.oca_group
    groups: dict[object, Decimal] = {}
    for w in ctx.working:
        if w.order_id == order.order_id or w.action != "SELL" or w.con_id != order.con_id:
            continue
        if order.parent_id and w.parent_id == order.parent_id and (
                not grouped or (mine and w.oca_group == mine)):
            continue  # an OCA sibling of this order
        if w.parent_id and (not grouped or w.oca_group):
            key = ("p", w.parent_id, w.oca_group if grouped else "")
        else:
            key = ("o", w.order_id)
        groups[key] = max(groups.get(key, Decimal(0)), w.remaining)
    return sum(groups.values(), Decimal(0))


def _working_buys(ctx: GuardContext, order: ProposedOrder) -> Decimal:
    return sum((w.remaining for w in ctx.working
                if w.order_id != order.order_id and w.action == "BUY"
                and w.con_id == order.con_id), Decimal(0))


def _conditions_refusal(order: ProposedOrder, ctx: GuardContext) -> Refusal | None:
    """paper-test-3: at most the caps' number of conditions (one), each a PRICE condition fired by
    the caps' trigger method on the index the session itself resolved, at a positive level on the
    index's tick, never cancelling the order and never outside regular hours. With no condition
    and both flags False: nothing to check (every earlier order)."""
    conds = order.conditions
    if (not conds and order.conditions_cancel_order is False
            and order.conditions_ignore_rth is False):
        return None
    cap = ctx.caps.index_condition
    if cap is None:
        return _refuse(RefusalReason.CONDITION_NOT_ALLOWED,
                       f"{ctx.caps.name} allows no condition on an order")
    if not isinstance(conds, tuple) or len(conds) > cap.max_per_order:
        return _refuse(RefusalReason.CONDITION_COUNT,
                       f"{len(conds) if isinstance(conds, tuple) else conds!r} conditions; at most "
                       f"{cap.max_per_order}, never a conjunction")
    if order.conditions_cancel_order is not False or order.conditions_ignore_rth is not False:
        return _refuse(RefusalReason.CONDITION_KIND, "conditionsCancelOrder and "
                       "conditionsIgnoreRth must both be False")
    idx = ctx.index
    for c in conds:
        if (not isinstance(c, OrderCondition) or c.kind != PRICE
                or c.trigger_method != cap.trigger_method or not isinstance(c.is_more, bool)):
            return _refuse(RefusalReason.CONDITION_KIND, "only a price condition fired by the "
                           f"index's last price (trigger method {cap.trigger_method})")
        if (idx is None or not idx.con_id
                or (idx.symbol, idx.sec_type, idx.currency)
                != (cap.symbol, cap.sec_type, cap.currency)):
            return _refuse(RefusalReason.CONDITION_CONTRACT,
                           f"the {cap.symbol} index is not resolved by this session")
        if c.con_id != idx.con_id or c.exchange != cap.exchange:
            return _refuse(RefusalReason.CONDITION_CONTRACT,
                           f"{c.con_id}@{c.exchange!r} is not the session-resolved {cap.symbol} "
                           f"{idx.con_id}@{cap.exchange!r}")
        level = c.price
        if not isinstance(level, Decimal) or not level.is_finite() or level <= 0:
            return _refuse(RefusalReason.CONDITION_LEVEL_INVALID, f"level {level!r}")
        tick = idx.min_tick
        if not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0:
            return _refuse(RefusalReason.CONDITION_LEVEL_INVALID, "the index tick is unknown")
        if not _on_tick(level, tick):
            return _refuse(RefusalReason.CONDITION_LEVEL_INVALID,
                           f"{level} is not a multiple of {tick}; refused, never rounded")
    return None


def _market_bid(ctx: GuardContext) -> Decimal | Refusal:
    """paper-test-3: the bid a conditional market SELL's value is judged at. A LIVE quote of
    market-data type 1, both sides present and positive, bid not above ask, each side at most
    ``caps.market_quote_max_age_seconds`` old at ``ctx.now`` and not from the future. Else
    ``MARKET_PRICE_UNKNOWN``: no such quote, no order."""
    q, limit, now = ctx.market_quote, ctx.caps.market_quote_max_age_seconds, ctx.now
    if now.tzinfo is None or now.utcoffset() is None:
        return _refuse(RefusalReason.CLOCK_NOT_AWARE)
    if q is None or not isinstance(limit, int) or limit <= 0:
        return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN, "no quote was read for this order")
    if q.live is not True:
        return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN, "the quote is not LIVE (type 1)")
    for side, value in (("bid", q.bid), ("ask", q.ask)):
        if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
            return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN, f"no usable {side}")
    if q.bid > q.ask:
        return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN, f"crossed {q.bid} > {q.ask}")
    for side, at in (("bid", q.bid_at), ("ask", q.ask_at)):
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN, f"the {side}'s time is unknown")
        age = (now - at).total_seconds()
        if not 0 <= age <= limit:
            return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN,
                           f"the {side} is {age:.3f} s old (limit {limit} s)")
    return q.bid


# What a conditional market SELL's value is judged at (``market_sell_value``).
VALUED_AT_BID = "the live bid"
VALUED_AT_PARENT_LIMIT = "its BUY parent's limit"
VALUED_AT_ENTRY_FILL = "this experiment's entry fill price"


def _positive(value) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def market_sell_value(order: ProposedOrder, ctx: GuardContext) -> tuple[str, Decimal] | Refusal:
    """paper-test-3: (what, price) a conditional market SELL's value is judged at; the guard
    caps quantity x price at the caps' order value. Such a SELL protects a bracketed BUY or
    reduces a held long, so it can only reduce exposure: it is NEVER refused solely for want of
    a quote (the lead's decision on the independent review's B2; the owner's to accept or
    reverse at merge). The live bid when a usable quote exists (``_market_bid``). Without one: a
    bracket child at its BUY parent's limit (the parent placed with it, ``ctx.parent``; for an
    amendment, the parent as the session sent it, ``ctx.parent_limit``); an exit of a held long
    (the position read and the experiment's own fills agree on more than 0) at this
    experiment's own entry fill price (``ctx.entry_fill_price``). Otherwise
    ``MARKET_PRICE_UNKNOWN``; a clock that is not aware stays ``CLOCK_NOT_AWARE``."""
    bid = _market_bid(ctx)
    if not isinstance(bid, Refusal):
        return VALUED_AT_BID, bid
    if bid.reason != RefusalReason.MARKET_PRICE_UNKNOWN:
        return bid
    parent = ctx.parent
    if parent is not None:  # a child placed with its bracket
        if parent.action == "BUY" and parent.order_type == "LMT" and _positive(parent.limit_price):
            return VALUED_AT_PARENT_LIMIT, parent.limit_price
        return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN,
                       f"{bid.detail}; and its parent is not a BUY limit to value it at")
    if order.parent_id and _positive(ctx.parent_limit):  # an amendment of a bracket child
        return VALUED_AT_PARENT_LIMIT, ctx.parent_limit
    pos, implied = ctx.position, ctx.implied_position
    if _positive(pos) and implied == pos:  # an exit of a held long
        if _positive(ctx.entry_fill_price):
            return VALUED_AT_ENTRY_FILL, ctx.entry_fill_price
        return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN,
                       f"{bid.detail}; and no entry fill price of this experiment is known")
    return _refuse(RefusalReason.MARKET_PRICE_UNKNOWN,
                   f"{bid.detail}; and it is neither a bracket child with a known parent limit "
                   "nor an exit of a held long")


def _conditional_amendment_refusal(order: ProposedOrder, o: ProposedOrder) -> Refusal | None:
    """An amendment of a conditional order (or of a market order) leaves it the same order:
    side, quantity, type, contract, group, parent, flags and the condition's kind, contract,
    direction and trigger, with ONLY the condition's level changed."""
    if len(order.conditions) != len(o.conditions) or len(o.conditions) != 1:
        return _refuse(RefusalReason.CONDITIONAL_MODIFICATION_INVALID,
                       "a conditional order keeps exactly its one condition")
    levels = tuple(replace(c, price=oc.price) for c, oc in zip(order.conditions, o.conditions,
                                                                strict=True))
    if replace(order, conditions=levels, transmit=o.transmit) != o:
        return _refuse(RefusalReason.CONDITIONAL_MODIFICATION_INVALID,
                       "only the condition's level may change")
    return None


def _oca_refusal(order: ProposedOrder, ctx: GuardContext) -> Refusal | None:
    """paper-test-3 (``caps.oca_type``): a one-cancels-all group holds exactly the two exits of
    one entry: both SELL, the same quantity, children of the same BUY parent placed with them in
    one bracket, the group named from the experiment's reference prefix and the entry's
    reference, of the caps' type. A bracket with two exits must group them."""
    caps, parent = ctx.caps, ctx.parent
    if not order.oca_group:
        if parent is not None and len(ctx.bracket) > 2:
            return _refuse(RefusalReason.OCA_INVALID,
                           "the two exits of one entry must share one group")
        return None
    if order.oca_type != caps.oca_type:
        return _refuse(RefusalReason.OCA_INVALID, f"ocaType {order.oca_type}, not "
                       f"{caps.oca_type}")
    if order.action != "SELL" or not order.parent_id:
        return _refuse(RefusalReason.OCA_INVALID, "only the SELL exits of one entry")
    if ctx.original is not None:
        return None  # an amendment: the group is unchanged (the modification rules)
    if parent is None:
        return _refuse(RefusalReason.OCA_INVALID, "a group is placed only with its entry")
    name = f"{caps.ref_prefix}{parent.order_ref}.OCA"
    if order.oca_group != name:
        return _refuse(RefusalReason.OCA_INVALID, f"group {order.oca_group!r}, not {name!r}")
    members = [m for m in ctx.bracket if m.oca_group == order.oca_group]
    if (len(members) != 2 or order.order_id not in {m.order_id for m in members}
            or any(m.action != "SELL" or m.quantity != order.quantity
                   or m.parent_id != parent.order_id or m.oca_type != order.oca_type
                   for m in members)):
        return _refuse(RefusalReason.OCA_INVALID, "the group must be exactly two SELL exits of "
                       "the same quantity, children of the same entry")
    return None


def _portfolio_tif_refusal(order: ProposedOrder, caps: ExperimentCaps) -> Refusal | None:
    """paper-portfolio-1: an entry (every BUY) is a DAY order; GTC only on a protective SELL (a
    stop, or a child of an entry), so protection can be held at the broker overnight."""
    rules = caps.portfolio
    if order.action == "BUY" and order.tif != rules.entry_tif:
        return _refuse(RefusalReason.ENTRY_NOT_DAY, f"a BUY is {rules.entry_tif}, not {order.tif}")
    if order.tif not in (rules.entry_tif, rules.protective_tif):
        return _refuse(RefusalReason.TIF_NOT_ALLOWED, order.tif)
    if (order.tif == rules.protective_tif and order.tif != rules.entry_tif
            and not (order.action == "SELL" and (order.order_type == "STP" or order.parent_id))):
        return _refuse(RefusalReason.TIF_NOT_ALLOWED, f"{order.tif} only on a protective SELL")
    return None


def _portfolio_balance(ctx: GuardContext) -> Decimal | Refusal:
    """paper-portfolio-1: the balance this opening is judged on (the broker's own read, for this
    order), within the tolerance of the campaign's balance; else a refusal."""
    rules, facts = ctx.caps.portfolio, ctx.portfolio
    balance = None if facts is None else facts.balance
    if not isinstance(balance, Decimal) or not balance.is_finite() or balance <= 0:
        return _refuse(RefusalReason.BALANCE_UNKNOWN, f"no {rules.balance_tag} in "
                       f"{rules.balance_currency} was read for this opening")
    campaign = facts.campaign_balance
    if not isinstance(campaign, Decimal) or not campaign.is_finite() or campaign <= 0:
        return _refuse(RefusalReason.BALANCE_UNKNOWN, "the campaign's balance is not recorded")
    if abs(balance - campaign) > rules.balance_tolerance * campaign:
        return _refuse(RefusalReason.BALANCE_OUT_OF_TOLERANCE, "the balance read differs from the "
                       f"campaign's by more than {rules.balance_tolerance * 100}% of it")
    return balance


def _portfolio_buy_refusal(order: ProposedOrder, ctx: GuardContext,
                           pos: Decimal) -> Refusal | None:
    """paper-portfolio-1, every BUY (an opening or an addition), instead of the one-share caps:
    its notional, the contract's long notional after it (held + working buys + this), everything
    held after it, and, for a bracket, its entry-to-stop risk, each within its share of the balance
    read for it (``PortfolioRules``)."""
    rules = ctx.caps.portfolio
    balance = _portfolio_balance(ctx)
    if isinstance(balance, Refusal):
        return balance
    qty, price = order.quantity, order.limit_price
    if qty * price > rules.idea_notional_fraction * balance:
        return _refuse(RefusalReason.NOTIONAL_CAP, f"{qty} x {price} > "
                       f"{rules.idea_notional_fraction} of the balance")
    idea = ctx.portfolio.idea
    if idea is not None:  # an ADDITION: the idea's own bounds, as the sizer's (the review's D1)
        avg = idea.avg_price if idea.avg_price is not None else price
        if idea.held * max(avg, price) + qty * price > rules.idea_notional_fraction * balance:
            return _refuse(RefusalReason.NOTIONAL_CAP, f"the idea's {idea.held} held at "
                           f"{max(avg, price)} and {qty} x {price} > "
                           f"{rules.idea_notional_fraction} of the balance")
        stop = idea.stop_price
        if stop is None or stop >= price:
            return _refuse(RefusalReason.RISK_CAP, "the idea's stop is unknown or not below the "
                           "addition's price: its risk is undefined")
        if idea.held * max(avg - stop, 0) + qty * (price - stop) > rules.risk_fraction * balance:
            return _refuse(RefusalReason.RISK_CAP, f"the idea's risk with this addition at its "
                           f"stop {stop} > {rules.risk_fraction} of the balance")
    projected = pos + _working_buys(ctx, order) + qty
    if projected * price > rules.family_notional_fraction * balance:
        return _refuse(RefusalReason.FAMILY_NOTIONAL_CAP, f"{projected} held, working and this x "
                       f"{price} > {rules.family_notional_fraction} of the balance")
    other = ctx.portfolio.other_notional
    if not isinstance(other, Decimal) or not other.is_finite() or other < 0:
        return _refuse(RefusalReason.GROSS_EXPOSURE_CAP, "what is held in other contracts is "
                       "unknown")
    if other + projected * price > rules.gross_fraction * balance:
        return _refuse(RefusalReason.GROSS_EXPOSURE_CAP, f"everything held after this BUY > "
                       f"{rules.gross_fraction} of the balance")
    stops = [c.stop_price for c in ctx.bracket if c.parent_id == order.order_id
             and c.action == "SELL" and c.order_type == "STP" and isinstance(c.stop_price, Decimal)]
    if stops and qty * (price - min(stops)) > rules.risk_fraction * balance:
        return _refuse(RefusalReason.RISK_CAP, f"{qty} x ({price} - {min(stops)}) > "
                       f"{rules.risk_fraction} of the balance")
    return None


def order_guard(order: ProposedOrder, ctx: GuardContext) -> Allow | Refusal:
    """ALLOW, or the first refusal found. Pure: no I/O, no clock, no globals."""
    caps, facts = ctx.caps, ctx.contract
    # --- the experiment's submission budget (every placeOrder counts) ---
    used = ctx.submissions_used
    if not isinstance(used, int) or isinstance(used, bool) or used < 0:
        return _refuse(RefusalReason.SUBMISSION_COUNT_UNKNOWN)
    broker = ctx.broker_submissions
    if not isinstance(broker, int) or isinstance(broker, bool) or broker < 0:
        return _refuse(RefusalReason.SUBMISSION_COUNT_UNKNOWN, "the broker's count is unknown")
    if broker > used:
        return _refuse(RefusalReason.SUBMISSION_COUNT_MISMATCH,
                       f"the broker shows {broker} orders of this experiment, the journal {used}")
    used = max(used, broker)
    if caps.portfolio is None:  # paper-portfolio-1 has no count of submissions (DECIDED 80)
        if used >= caps.max_submissions:
            return _refuse(RefusalReason.EXPERIMENT_FINISHED,
                           f"{used} of {caps.max_submissions} submissions used")
        if used + 1 + max(ctx.still_to_send, 0) > caps.max_submissions:
            return _refuse(RefusalReason.SUBMISSION_CAP,
                           f"{used} used + {1 + ctx.still_to_send} needed > "
                           f"{caps.max_submissions}")
    # --- identity: account and contract ---
    if order.account != ctx.expected_account or not order.account:
        return _refuse(RefusalReason.WRONG_ACCOUNT)
    if not order.order_ref:
        return _refuse(RefusalReason.ORDER_REF_MISSING)
    if order.symbol != caps.symbol or facts.symbol != caps.symbol:
        return _refuse(RefusalReason.WRONG_SYMBOL, f"{order.symbol!r} is not {caps.symbol!r}")
    if order.sec_type != caps.sec_type or facts.sec_type != caps.sec_type:
        return _refuse(RefusalReason.WRONG_SEC_TYPE)
    if order.currency != caps.currency or facts.currency != caps.currency:
        return _refuse(RefusalReason.WRONG_CURRENCY)
    if not facts.con_id or order.con_id != facts.con_id:
        return _refuse(RefusalReason.WRONG_CONTRACT_ID,
                       f"{order.con_id} is not the session-resolved {facts.con_id}")
    if caps.portfolio is not None and (ctx.portfolio is None
                                       or order.con_id not in ctx.portfolio.confirmed_con_ids):
        return _refuse(RefusalReason.CONTRACT_NOT_CONFIRMED, f"{order.con_id} is not recorded as "
                       "confirmed at the broker in the campaign journal")
    # --- order shape ---
    # A market order is refused unless the caps allow "MKT" AND a condition (paper-test-3); even
    # then only as the conditional protective SELL (below).
    market = order.order_type == "MKT" or "MKT" in order.order_type.split()
    if market and (order.order_type != "MKT" or "MKT" not in caps.order_types
                   or caps.index_condition is None):
        return _refuse(RefusalReason.MARKET_ORDER)
    if order.order_type not in caps.order_types:
        return _refuse(RefusalReason.ORDER_TYPE_NOT_ALLOWED, order.order_type)
    if order.tif not in caps.tifs:
        return _refuse(RefusalReason.TIF_NOT_ALLOWED, order.tif)
    if caps.portfolio is not None:
        refusal = _portfolio_tif_refusal(order, caps)
        if refusal is not None:
            return refusal
    if order.outside_rth is not False and not caps.outside_rth_allowed:
        return _refuse(RefusalReason.OUTSIDE_RTH_FLAG)
    if order.action not in ("BUY", "SELL"):
        return _refuse(RefusalReason.BAD_SIDE, order.action)
    qty = order.quantity
    if (not isinstance(qty, Decimal) or not qty.is_finite() or qty <= 0
            or qty != qty.to_integral_value()):
        return _refuse(RefusalReason.QUANTITY_INVALID, str(qty))
    if caps.portfolio is None and qty > caps.max_order_quantity:  # none in paper-portfolio-1
        return _refuse(RefusalReason.ORDER_QUANTITY_CAP, f"{qty} > {caps.max_order_quantity}")
    # --- conditions (paper-test-3; an order without one is unaffected) ---
    refusal = _conditions_refusal(order, ctx)
    if refusal is not None:
        return refusal
    if market:  # paper-test-3: only the conditional SELL, valued by market_sell_value
        if order.action != "SELL":
            return _refuse(RefusalReason.BUY_NOT_LIMIT, "a BUY must be a limit order, not MKT")
        if not order.conditions:
            return _refuse(RefusalReason.MARKET_WITHOUT_CONDITION,
                           "a market SELL must carry the one allowed index condition")
        if order.limit_price is not None or order.stop_price is not None:
            return _refuse(RefusalReason.PRICE_INVALID, "a market order carries no price")
        value = market_sell_value(order, ctx)
        if isinstance(value, Refusal):
            return value
        what, price = value
        if qty * price > caps.max_order_notional:
            return _refuse(RefusalReason.NOTIONAL_CAP, f"{qty} x {what} {price} > "
                           f"{caps.max_order_notional}")
    else:
        if order.order_type == "LMT":
            price, other = order.limit_price, order.stop_price
        else:  # STP
            price, other = order.stop_price, order.limit_price
        if (other is not None or not isinstance(price, Decimal) or not price.is_finite()
                or price <= 0):
            return _refuse(RefusalReason.PRICE_INVALID, f"{order.order_type} needs exactly one "
                           "positive price of its own kind")
        if facts.min_tick is None or not facts.min_tick.is_finite() or facts.min_tick <= 0:
            return _refuse(RefusalReason.TICK_UNKNOWN)
        if not _on_tick(price, facts.min_tick):
            return _refuse(RefusalReason.OFF_TICK_PRICE, f"{price} is not a multiple of "
                           f"{facts.min_tick}; refused, never rounded")
        # paper-portfolio-1: a BUY's notional is judged against the balance (below); a SELL only
        # reduces what is held and is bounded by it
        if caps.portfolio is None and qty * price > caps.max_order_notional:
            return _refuse(RefusalReason.NOTIONAL_CAP,
                           f"{qty} x {price} > {caps.max_order_notional}")
    # --- the clock and the broker-reported liquid hours ---
    if ctx.now.tzinfo is None or ctx.now.utcoffset() is None:
        return _refuse(RefusalReason.CLOCK_NOT_AWARE)
    hours = _in_hours(ctx.now, facts)
    if hours is not None:
        return hours
    # --- a modification may change price or size only (a conditional order: its level only) ---
    if ctx.original is not None:
        o = ctx.original
        if o.conditions or order.conditions or market or o.order_type == "MKT":
            refusal = _conditional_amendment_refusal(order, o)
            if refusal is not None:
                return refusal
        else:
            same = replace(order, quantity=o.quantity, limit_price=o.limit_price,
                           stop_price=o.stop_price, transmit=o.transmit)
            if same != o:
                return _refuse(RefusalReason.MODIFICATION_INVALID,
                               "a modification may change only price or quantity")
    # --- one-cancels-all (paper-test-3 only: the earlier experiments have no such rule;
    # paper-portfolio-1's pinned type is judged at the wire and in the netting instead) ---
    if caps.oca_type and caps.portfolio is None:
        refusal = _oca_refusal(order, ctx)
        if refusal is not None:
            return refusal
    # --- position rules: long only, capped, never short ---
    pos, implied = ctx.position, ctx.implied_position
    if pos is None or not isinstance(pos, Decimal) or not pos.is_finite():
        return _refuse(RefusalReason.POSITION_UNKNOWN)
    if implied is None or not isinstance(implied, Decimal) or not implied.is_finite():
        return _refuse(RefusalReason.POSITION_UNKNOWN, "the session's own fills are unknown")
    if implied != pos:  # one of the two lags: refuse until they agree again
        return _refuse(RefusalReason.POSITION_DISAGREEMENT,
                       f"position read {pos} != {implied} implied by this session's own fills")
    # the more cautious of the two (equal here; kept so the rule survives a later relaxation)
    pos = max(pos, implied) if order.action == "BUY" else min(pos, implied)
    if caps.long_only and pos < 0:
        return _refuse(RefusalReason.SHORT_POSITION_PRESENT, str(pos))
    if order.action == "BUY":
        if order.parent_id or ctx.parent is not None:
            return _refuse(RefusalReason.CHILD_INVALID, "a child must be a protective SELL")
        if order.order_type != "LMT":
            return _refuse(RefusalReason.BUY_NOT_LIMIT, f"a BUY must be a limit order, not "
                           f"{order.order_type} (a stop becomes a market order when triggered)")
        if caps.portfolio is not None:  # paper-portfolio-1: the balance, not one share
            refusal = _portfolio_buy_refusal(order, ctx, pos)  # a Refusal is falsy: test None
            return ALLOW if refusal is None else refusal
        projected = pos + _working_buys(ctx, order) + qty
        if projected > caps.max_net_position:
            return _refuse(RefusalReason.POSITION_CAP, f"{pos} held + working buys + {qty} > "
                           f"{caps.max_net_position}")
        return ALLOW
    # SELL
    parent = ctx.parent
    if ctx.parent is None and order.parent_id:
        parent_working = next((w for w in ctx.working if w.order_id == order.parent_id), None)
        if parent_working is not None and parent_working.action == "BUY":
            # an amendment of a child whose entry is still working: it may cover what is held
            # plus what its entry can still buy, net of other working sells
            capacity = max(pos, Decimal(0)) + parent_working.remaining - _other_working_sells(
                ctx, order)
            if qty > capacity:
                return _refuse(RefusalReason.SELL_EXCEEDS_POSITION,
                               f"child {qty} > held + working parent - working sells = {capacity}")
            return ALLOW
    if parent is not None:
        if (order.parent_id != parent.order_id or parent.action != "BUY"
                or parent.con_id != order.con_id or qty > parent.quantity):
            return _refuse(RefusalReason.CHILD_INVALID,
                           "a child must be a SELL no larger than its BUY parent in the contract")
        return ALLOW
    if pos <= 0:
        if order.order_type == "STP":
            return _refuse(RefusalReason.STOP_NOT_PROTECTIVE, "a stop must protect a bracketed "
                           "BUY or reduce a held long")
        if market:
            return _refuse(RefusalReason.MARKET_NOT_PROTECTIVE, "a conditional market SELL must "
                           "protect a bracketed BUY or reduce a held long (it would open a short)")
        return _refuse(RefusalReason.SHORT_SALE, "nothing long to sell")
    capacity = pos - _other_working_sells(ctx, order)
    if qty > capacity:
        return _refuse(RefusalReason.SELL_EXCEEDS_POSITION,
                       f"{qty} > {pos} held - working sells = {capacity}")
    return ALLOW
