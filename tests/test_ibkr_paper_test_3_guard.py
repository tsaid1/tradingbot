"""paper-test-3's caps and guard rules (pure: no SDK, runs with TRADINGBOT_BLOCK_IBAPI=1).

Every new rule allowed and refused, each with its own code; the two earlier experiments refused
exactly as before (a market order stays MARKET_ORDER, a condition is refused, their digests are
the digests on main). Invented data only."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.conditions import (
    ABOVE,
    BELOW,
    PRICE,
    ConditionEcho,
    EchoedCondition,
    IndexTrigger,
    OrderCondition,
    condition_from_trigger,
    echo_differences,
    index_exit_spec,
)
from tradingbot.ibkr_orders.counter import caps_digest
from tradingbot.ibkr_orders.guard import (
    VALUED_AT_BID,
    VALUED_AT_ENTRY_FILL,
    VALUED_AT_PARENT_LIMIT,
    ContractFacts,
    GuardContext,
    IndexFacts,
    MarketQuote,
    ProposedOrder,
    RefusalReason,
    WorkingOrder,
    market_sell_value,
    order_guard,
)

R = RefusalReason
P3 = C.PAPER_TEST_3
PAPER = "DU9990001"  # synthetic
SPY, SPX = 9100001, 9100002  # invented contract ids
NOW = datetime(2026, 11, 11, 17, 0, tzinfo=UTC)  # 12:00 New York, invented
HOURS = "20261111:0930-20261111:1600"
FACTS = ContractFacts(con_id=SPY, symbol="SPY", sec_type="STK", currency="USD",
                      min_tick=Decimal("0.01"), time_zone_id="US/Eastern", liquid_hours=HOURS)
INDEX = IndexFacts(con_id=SPX, symbol="SPX", sec_type="IND", currency="USD",
                   min_tick=Decimal("0.01"))
QUOTE = MarketQuote(bid=Decimal("680.10"), ask=Decimal("680.12"),
                    bid_at=NOW - timedelta(seconds=1), ask_at=NOW - timedelta(seconds=2),
                    live=True)
D = Decimal

# The caps digests of the two earlier experiments, computed on main f190a01 (before this change).
MAIN_DIGESTS = {"paper-test-1": "c370100803105911413057cabacd85a0f708f9aeb18227a810a04b7977d7ebcb",
                "paper-test-2": "5cf770d0316385f5a04ab6c4623402ba6f2868b2e9b8d1e7e9c7a14bc721f849"}


def cond(direction=BELOW, level="6698.25", **over) -> OrderCondition:
    c = condition_from_trigger(IndexTrigger(direction, D(level)), con_id=SPX, exchange="CBOE",
                               trigger_method=C.TRIGGER_METHOD_LAST)
    return replace(c, **over)


def order(**over) -> ProposedOrder:
    base = {"order_id": 100, "order_ref": "TB-3", "account": PAPER, "con_id": SPY,
            "symbol": "SPY", "sec_type": "STK", "currency": "USD", "action": "BUY",
            "quantity": D(1), "order_type": "LMT", "limit_price": D("612.09"),
            "stop_price": None, "tif": "DAY", "outside_rth": False}
    base.update(over)
    return ProposedOrder(**base)


def entry(**over) -> ProposedOrder:
    return order(**{"transmit": False, **over})


def exit_(order_id=101, direction=BELOW, level="6698.25", **over) -> ProposedOrder:
    base = {"order_id": order_id, "order_ref": f"TB-3.{direction}", "action": "SELL",
            "order_type": "MKT", "limit_price": None, "parent_id": 100,
            "oca_group": "paper-test-3:TB-3.OCA", "oca_type": C.OCA_CANCEL_WITH_BLOCK,
            "conditions": (cond(direction, level),)}
    base.update(over)
    return order(**base)


def bracket(**over_target):
    p = entry()
    a = exit_(101, BELOW, "6698.25")
    b = exit_(102, ABOVE, "6902.25", **over_target)
    return p, a, b


def ctx(caps=P3, **over) -> GuardContext:
    base = {"caps": caps, "submissions_used": 0, "contract": FACTS, "expected_account": PAPER,
            "position": D(0), "working": (), "now": NOW, "index": INDEX, "market_quote": QUOTE}
    base.update(over)
    base.setdefault("implied_position", base["position"])
    base.setdefault("broker_submissions", 0)
    return GuardContext(**base)


def child_ctx(o, p, a, b, **over):
    return ctx(parent=p, bracket=(p, a, b), still_to_send=0 if o is b else 1, **over)


def refused(o, c) -> RefusalReason:
    d = order_guard(o, c)
    assert not d, f"expected a refusal, got {d!r}"
    return d.reason


def allowed(o, c) -> None:
    d = order_guard(o, c)
    assert d, d


# --- the caps ---------------------------------------------------------------------------------
def test_paper_test_3_caps_are_the_specified_constants():
    assert C.EXPERIMENTS["paper-test-3"] is P3
    assert (P3.symbol, P3.sec_type, P3.currency, P3.primary_exchange) == ("SPY", "STK", "USD",
                                                                          "ARCA")
    assert (P3.max_order_quantity, P3.max_net_position) == (1, 1)
    assert P3.max_order_notional == D(1000)  # NEW cap
    assert P3.order_types == {"LMT", "MKT"}  # NEW cap: MKT only as the conditional SELL
    assert P3.max_submissions == 13 == 1 + 3 + 9  # NEW cap
    assert P3.tifs == {"DAY"} and P3.long_only and not P3.outside_rth_allowed
    ic = P3.index_condition
    assert (ic.symbol, ic.sec_type, ic.exchange, ic.currency) == ("SPX", "IND", "CBOE", "USD")
    assert ic.trigger_method == C.TRIGGER_METHOD_LAST == 2 and ic.max_per_order == 1
    assert P3.oca_type == C.OCA_CANCEL_WITH_BLOCK == 1
    assert P3.market_quote_max_age_seconds == 3
    assert P3.ref_prefix == "paper-test-3:"


@pytest.mark.parametrize("name", ["paper-test-1", "paper-test-2"])
def test_the_earlier_experiments_caps_and_digests_are_unchanged(name):
    caps = C.EXPERIMENTS[name]
    assert caps.index_condition is None and caps.oca_type == 0
    assert caps.market_quote_max_age_seconds == 0 and "MKT" not in caps.order_types
    assert caps_digest(caps) == MAIN_DIGESTS[name]


def test_a_later_field_enters_the_digest_only_away_from_its_default():
    p1 = C.PAPER_TEST_1
    assert caps_digest(replace(p1, oca_type=0)) == MAIN_DIGESTS["paper-test-1"]
    assert caps_digest(replace(p1, oca_type=1)) != MAIN_DIGESTS["paper-test-1"]
    assert caps_digest(replace(p1, market_quote_max_age_seconds=3)) != caps_digest(p1)
    assert caps_digest(replace(p1, index_condition=P3.index_condition)) != caps_digest(p1)
    p3 = caps_digest(P3)
    assert caps_digest(replace(P3, index_condition=replace(P3.index_condition,
                                                           trigger_method=0))) != p3


# --- the seam's plain records ------------------------------------------------------------------
def test_an_index_exit_is_a_conditional_market_sell():
    spec = index_exit_spec("TB-3.STOP", 1, direction=BELOW, level=D("6698.25"))
    assert (spec.action, spec.quantity, spec.order_type) == ("SELL", 1, "MKT")
    assert spec.limit_price is None and spec.stop_price is None
    assert spec.index_triggers == (IndexTrigger(BELOW, D("6698.25")),)
    c = cond(ABOVE, "6902.25")
    assert (c.kind, c.con_id, c.exchange, c.is_more, c.price) == (PRICE, SPX, "CBOE", True,
                                                                  D("6902.25"))
    assert cond(BELOW).is_more is False
    weird = condition_from_trigger(IndexTrigger("SIDEWAYS", D(1)), con_id=SPX, exchange="CBOE",
                                   trigger_method=2)
    assert weird.kind != PRICE  # never guessed: the guard refuses it


# --- allowed ------------------------------------------------------------------------------------
def test_the_conditional_unfillable_buy_of_stage_2_is_allowed():
    allowed(order(conditions=(cond(ABOVE, "7480.30"),)), ctx())


def test_the_bracket_with_two_index_exits_in_one_group_is_allowed():
    p, a, b = bracket()
    allowed(p, ctx(still_to_send=2, bracket=(p, a, b)))
    allowed(a, child_ctx(a, p, a, b))
    allowed(b, child_ctx(b, p, a, b))


def test_a_conditional_market_sell_may_reduce_a_held_long():
    standalone = exit_(parent_id=0, oca_group="", oca_type=0)
    allowed(standalone, ctx(position=D(1)))
    assert refused(standalone, ctx(position=D(1), working=(
        WorkingOrder(order_id=7, con_id=SPY, action="SELL", remaining=D(1)),))) == \
        R.SELL_EXCEEDS_POSITION


# --- conditions -----------------------------------------------------------------------------------
@pytest.mark.parametrize("caps", [C.PAPER_TEST_1, C.PAPER_TEST_2], ids=lambda c: c.name)
def test_a_condition_is_refused_for_the_earlier_experiments(caps):
    tlt = {"con_id": 15547841, "symbol": "TLT", "limit_price": D("80.00")}
    facts = replace(FACTS, con_id=15547841, symbol="TLT")
    assert refused(order(conditions=(cond(),), **tlt), ctx(caps, contract=facts)) == \
        R.CONDITION_NOT_ALLOWED
    assert refused(order(conditions_cancel_order=True, **tlt), ctx(caps, contract=facts)) == \
        R.CONDITION_NOT_ALLOWED
    allowed(order(**tlt), ctx(caps, contract=facts, index=None, market_quote=None))


def test_more_than_one_condition_is_refused():
    assert refused(order(conditions=(cond(ABOVE, "7480.30"), cond(ABOVE, "7480.40"))), ctx()) \
        == R.CONDITION_COUNT
    assert refused(order(conditions=[cond(ABOVE, "7480.30")]), ctx()) == R.CONDITION_COUNT


@pytest.mark.parametrize("bad", [
    {"kind": "TIME"}, {"kind": "UNKNOWN_DIRECTION:'SIDEWAYS'"}, {"trigger_method": 0},
    {"trigger_method": 7}, {"is_more": None}], ids=str)
def test_a_condition_of_another_kind_is_refused(bad):
    assert refused(order(conditions=(cond(ABOVE, "7480.30", **bad),)), ctx()) == R.CONDITION_KIND


@pytest.mark.parametrize("flag", ["conditions_cancel_order", "conditions_ignore_rth"])
def test_the_condition_must_never_cancel_the_order_nor_work_outside_regular_hours(flag):
    assert refused(order(conditions=(cond(ABOVE, "7480.30"),), **{flag: True}), ctx()) == \
        R.CONDITION_KIND
    assert refused(order(**{flag: True}), ctx()) == R.CONDITION_KIND


@pytest.mark.parametrize("where", ["no index", "other index id", "other exchange",
                                   "index facts of another symbol", "unresolved index id"])
def test_a_condition_not_on_the_resolved_index_is_refused(where):
    o = order(conditions=(cond(ABOVE, "7480.30"),))
    c = {"no index": ctx(index=None),
         "other index id": ctx(),
         "other exchange": ctx(),
         "index facts of another symbol": ctx(index=replace(INDEX, symbol="NDX")),
         "unresolved index id": ctx(index=replace(INDEX, con_id=0))}[where]
    if where == "other index id":
        o = order(conditions=(cond(ABOVE, "7480.30", con_id=SPX + 1),))
    if where == "other exchange":
        o = order(conditions=(cond(ABOVE, "7480.30", exchange="SMART"),))
    assert refused(o, c) == R.CONDITION_CONTRACT


@pytest.mark.parametrize("level", ["0", "-1", "NaN", "7480.305"])
def test_a_condition_level_must_be_positive_and_on_the_index_tick(level):
    assert refused(order(conditions=(cond(ABOVE, "7480.30", price=D(level)),)), ctx()) == \
        R.CONDITION_LEVEL_INVALID


def test_an_unknown_index_tick_refuses_the_level():
    o = order(conditions=(cond(ABOVE, "7480.30"),))
    assert refused(o, ctx(index=replace(INDEX, min_tick=None))) == R.CONDITION_LEVEL_INVALID


# --- the market order -----------------------------------------------------------------------------
@pytest.mark.parametrize("caps", [C.PAPER_TEST_1, C.PAPER_TEST_2], ids=lambda c: c.name)
def test_a_market_order_is_still_refused_for_the_earlier_experiments(caps):
    facts = replace(FACTS, con_id=15547841, symbol="TLT")
    for o in (order(order_type="MKT", limit_price=None, con_id=15547841, symbol="TLT"),
              exit_(parent_id=0, oca_group="", oca_type=0, con_id=15547841, symbol="TLT")):
        assert refused(o, ctx(caps, contract=facts, position=D(1))) == R.MARKET_ORDER


def test_only_exactly_mkt_is_a_market_order():
    assert refused(exit_(order_type="MKT LMT"), ctx()) == R.MARKET_ORDER


def test_a_market_buy_is_refused():
    assert refused(order(order_type="MKT", limit_price=None, conditions=(cond(ABOVE, "7480.30"),)),
                   ctx()) == R.BUY_NOT_LIMIT


def test_a_market_sell_without_the_condition_is_refused():
    p, a, b = bracket()
    a = replace(a, conditions=())
    assert refused(a, child_ctx(a, p, a, b)) == R.MARKET_WITHOUT_CONDITION


def test_a_market_order_carries_no_price():
    p, a, b = bracket()
    a = replace(a, limit_price=D("600.00"))
    assert refused(a, child_ctx(a, p, a, b)) == R.PRICE_INVALID


BAD_QUOTES = {"none": None, "not live": replace(QUOTE, live=False),
              "bid 3.5 s old": replace(QUOTE, bid_at=NOW - timedelta(seconds=3.5)),
              "ask 4 s old": replace(QUOTE, ask_at=NOW - timedelta(seconds=4)),
              "bid from the future": replace(QUOTE, bid_at=NOW + timedelta(seconds=1)),
              "crossed": replace(QUOTE, bid=D("680.20")), "no bid": replace(QUOTE, bid=None),
              "bid time unknown": replace(QUOTE, bid_at=None)}
STANDALONE = {"parent_id": 0, "oca_group": "", "oca_type": 0}


@pytest.mark.parametrize("bad", [*BAD_QUOTES, "naive clock"])
def test_a_usable_quote_is_live_two_sided_and_at_most_3_s_old(bad):
    """The quote rules are unchanged: an unusable quote is never the value. Where no other value
    exists (here: a stand-alone exit of a held share with no entry fill price known), no
    order."""
    a = exit_(**STANDALONE)
    c = ctx(position=D(1), market_quote=BAD_QUOTES.get(bad, QUOTE))
    if bad == "naive clock":
        assert refused(a, replace(c, now=NOW.replace(tzinfo=None))) == R.CLOCK_NOT_AWARE
        p, b_a, b_b = bracket()  # a clock that is not aware is never valued around
        assert refused(b_a, replace(child_ctx(b_a, p, b_a, b_b),
                                    now=NOW.replace(tzinfo=None))) == R.CLOCK_NOT_AWARE
        return
    d = order_guard(a, c)
    assert not d and d.reason == R.MARKET_PRICE_UNKNOWN
    assert "no entry fill price" in d.detail
    allowed(a, ctx(position=D(1), market_quote=replace(
        QUOTE, bid_at=NOW - timedelta(seconds=3), ask_at=NOW)))  # exactly 3 s: allowed


# --- B2: a protective market SELL is never refused solely for want of a quote ------------------------
@pytest.mark.parametrize("bad", list(BAD_QUOTES))
def test_without_a_usable_quote_a_bracket_child_is_valued_at_its_buy_parents_limit(bad):
    p, a, b = bracket()
    c = child_ctx(a, p, a, b, market_quote=BAD_QUOTES[bad])
    allowed(a, c)
    assert market_sell_value(a, c) == (VALUED_AT_PARENT_LIMIT, p.limit_price)
    # its own refusals: the cap against that value; a parent that is not a BUY limit
    dear = replace(p, limit_price=D("1000.01"))
    d = order_guard(a, child_ctx(a, dear, a, b, market_quote=BAD_QUOTES[bad]))
    assert not d and d.reason == R.NOTIONAL_CAP and "its BUY parent's limit 1000.01" in d.detail
    for parent in (replace(p, limit_price=None), replace(p, order_type="STP", limit_price=None,
                                                         stop_price=D("600.00"))):
        d = order_guard(a, child_ctx(a, parent, a, b, market_quote=BAD_QUOTES[bad]))
        assert not d and d.reason == R.MARKET_PRICE_UNKNOWN, parent


def test_without_a_usable_quote_an_amended_child_is_valued_at_its_parents_limit():
    orig = exit_()
    new = replace(orig, conditions=(cond(BELOW, "6708.25"),))
    parent_working = (WorkingOrder(order_id=100, con_id=SPY, action="BUY", remaining=D(1)),)
    base = {"original": orig, "market_quote": None, "working": parent_working}
    c = ctx(parent_limit=D("612.09"), **base)
    allowed(new, c)
    assert market_sell_value(new, c) == (VALUED_AT_PARENT_LIMIT, D("612.09"))
    assert refused(new, ctx(parent_limit=D("1000.01"), **base)) == R.NOTIONAL_CAP
    d = order_guard(new, ctx(**base))  # the parent's limit unknown and nothing held
    assert not d and d.reason == R.MARKET_PRICE_UNKNOWN
    # the share held (the trigger's case): the parent's limit first, else the entry fill
    held = {"original": orig, "market_quote": None, "position": D(1)}
    assert market_sell_value(new, ctx(parent_limit=D("612.09"), entry_fill_price=D("612.05"),
                                      **held)) == (VALUED_AT_PARENT_LIMIT, D("612.09"))
    assert market_sell_value(new, ctx(entry_fill_price=D("612.05"), **held)) == (
        VALUED_AT_ENTRY_FILL, D("612.05"))
    allowed(new, ctx(entry_fill_price=D("612.05"), **held))


def test_without_a_usable_quote_an_exit_of_a_held_share_is_valued_at_the_entry_fill():
    a = exit_(**STANDALONE)
    held = {"position": D(1), "market_quote": None}
    c = ctx(entry_fill_price=D("680.12"), **held)
    allowed(a, c)
    assert market_sell_value(a, c) == (VALUED_AT_ENTRY_FILL, D("680.12"))
    d = order_guard(a, ctx(entry_fill_price=D("1000.01"), **held))
    assert not d and d.reason == R.NOTIONAL_CAP and "entry fill price 1000.01" in d.detail
    for bad in ({"entry_fill_price": None}, {"entry_fill_price": D(0)},
                {"entry_fill_price": D("NaN")},
                {"entry_fill_price": D("680.12"), "implied_position": D(0)},  # reads disagree
                {"entry_fill_price": D("680.12"), "position": D(0)}):  # nothing held
        assert refused(a, ctx(**{**held, **bad})) == R.MARKET_PRICE_UNKNOWN, bad


def test_a_usable_quote_is_always_the_value_and_every_other_refusal_stays():
    p, a, b = bracket()
    # the live bid when usable, even when the parent's limit would pass
    high = replace(QUOTE, bid=D("1000.01"), ask=D("1000.02"))
    assert refused(a, child_ctx(a, p, a, b, market_quote=high)) == R.NOTIONAL_CAP
    assert market_sell_value(a, child_ctx(a, p, a, b)) == (VALUED_AT_BID, QUOTE.bid)
    standalone = exit_(105, **STANDALONE)
    fill = {"entry_fill_price": D("680.12"), "market_quote": None}
    # more than the share: a grouped exit still working
    grouped = (WorkingOrder(order_id=101, con_id=SPY, action="SELL", remaining=D(1),
                            parent_id=100),)
    assert refused(standalone, ctx(position=D(1), working=grouped, **fill)) == \
        R.SELL_EXCEEDS_POSITION
    # the condition rules and the group rules come first
    two = replace(a, conditions=(cond(), cond(BELOW, "6698.30")))
    assert refused(two, child_ctx(two, p, two, b, market_quote=None)) == R.CONDITION_COUNT
    nogroup = replace(a, oca_group="", oca_type=0)
    assert refused(nogroup, child_ctx(nogroup, p, nogroup, b, market_quote=None)) == \
        R.OCA_INVALID
    # a market BUY is never valued
    buy = order(order_type="MKT", limit_price=None, conditions=(cond(ABOVE, "7480.30"),))
    assert refused(buy, ctx(market_quote=None)) == R.BUY_NOT_LIMIT
    # nothing held and no parent: still refused (here for want of any value)
    assert refused(standalone, ctx(**fill)) == R.MARKET_PRICE_UNKNOWN
    assert refused(standalone, ctx(entry_fill_price=D("680.12"))) == R.MARKET_NOT_PROTECTIVE


def test_the_guard_and_its_recheck_before_the_frame_agree():
    """The session evaluates every order twice: at placement and again immediately before its
    PLACE_ORDER frame, with the same quote and a later clock. A quote that ages past 3 s in
    between changes what the value is judged at (the bid, then the fallback), never the
    decision; with no quote both evaluations use the same fallback."""
    p, a, b = bracket()
    first = child_ctx(a, p, a, b)
    later = replace(first, now=NOW + timedelta(seconds=2))  # the quote's ask is 4 s old then
    assert order_guard(a, first) and order_guard(a, later)
    assert market_sell_value(a, first)[0] == VALUED_AT_BID
    assert market_sell_value(a, later) == (VALUED_AT_PARENT_LIMIT, p.limit_price)
    for c in (ctx(position=D(1), entry_fill_price=D("680.12"), market_quote=None),
              child_ctx(a, p, a, b, market_quote=None)):
        o = a if c.parent is not None else exit_(**STANDALONE)
        again = replace(c, now=NOW + timedelta(seconds=2))
        assert bool(order_guard(o, c)) and bool(order_guard(o, again))
        assert market_sell_value(o, c) == market_sell_value(o, again)


def test_a_market_sell_is_valued_at_the_live_bid_against_1000_usd():
    p, a, b = bracket()
    high = replace(QUOTE, bid=D("1000.01"), ask=D("1000.02"))
    assert refused(a, child_ctx(a, p, a, b, market_quote=high)) == R.NOTIONAL_CAP
    allowed(a, child_ctx(a, p, a, b, market_quote=replace(QUOTE, bid=D("1000.00"),
                                                         ask=D("1000.01"))))
    assert refused(order(limit_price=D("1000.01")), ctx()) == R.NOTIONAL_CAP
    allowed(order(limit_price=D("1000.00")), ctx())


def test_a_conditional_market_sell_with_no_position_and_no_buy_parent_is_refused():
    standalone = exit_(parent_id=0, oca_group="", oca_type=0)
    assert refused(standalone, ctx()) == R.MARKET_NOT_PROTECTIVE
    # an amendment of an exit whose entry is gone and nothing held: refused the same way
    orig = exit_()
    assert refused(replace(orig, conditions=(cond(BELOW, "6700.00"),)),
                   ctx(original=orig)) == R.MARKET_NOT_PROTECTIVE


def test_a_market_child_must_protect_a_buy_parent_no_larger_than_it():
    p, a, b = bracket()
    sell_parent = replace(p, action="SELL")
    assert refused(a, child_ctx(a, sell_parent, a, b)) == R.CHILD_INVALID
    two = replace(a, quantity=D(2))
    assert refused(two, child_ctx(two, p, two, b)) == R.ORDER_QUANTITY_CAP


# --- one-cancels-all ------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["type", "name", "no prefix", "three members", "one member",
                                 "quantities differ", "buy member", "other parent",
                                 "exit without group", "no entry"])
def test_the_group_must_be_exactly_the_two_exits_of_one_entry(bad):
    p, a, b = bracket()
    if bad == "type":
        a, b = replace(a, oca_type=2), replace(b, oca_type=2)
    elif bad == "name":
        a, b = replace(a, oca_group="paper-test-3:X.OCA"), replace(b, oca_group="paper-test-3:X.OCA")
    elif bad == "no prefix":
        a, b = replace(a, oca_group="TB-3.OCA"), replace(b, oca_group="TB-3.OCA")
    elif bad == "three members":
        extra = exit_(103, ABOVE, "6950.00")
        assert refused(a, ctx(parent=p, bracket=(p, a, b, extra), still_to_send=2)) == \
            R.OCA_INVALID
        return
    elif bad == "one member":
        b = replace(b, oca_group="", oca_type=0)
    elif bad == "quantities differ":
        b = replace(b, quantity=D(2))
    elif bad == "buy member":
        b = replace(b, action="BUY")
    elif bad == "other parent":
        b = replace(b, parent_id=99)
    elif bad == "exit without group":
        a, b = replace(a, oca_group="", oca_type=0), replace(b, oca_group="", oca_type=0)
    elif bad == "no entry":
        assert refused(a, ctx(position=D(1))) == R.OCA_INVALID
        return
    assert refused(a, child_ctx(a, p, a, b)) == R.OCA_INVALID


def test_the_group_rule_is_paper_test_3_only():
    """The earlier experiments keep their behaviour: a two-child bracket's group is not checked."""
    tlt = {"con_id": 15547841, "symbol": "TLT"}
    facts = replace(FACTS, con_id=15547841, symbol="TLT")
    p = entry(limit_price=D("80.00"), **tlt)
    a = order(order_id=101, order_ref="TB-3.STP", action="SELL", order_type="STP",
              limit_price=None, stop_price=D("79.00"), parent_id=100, oca_group="whatever",
              **tlt)
    for caps in (C.PAPER_TEST_1, C.PAPER_TEST_2):
        allowed(a, ctx(caps, contract=facts, parent=p, bracket=(p, a), index=None,
                       market_quote=None))


# --- amendments of a conditional order --------------------------------------------------------------
def test_an_index_exit_may_change_only_its_level():
    orig = exit_()
    held = {"position": D(1), "original": orig}
    allowed(replace(orig, conditions=(cond(BELOW, "6708.25"),)), ctx(**held))
    for change in ({"quantity": D(2)}, {"oca_group": "paper-test-3:Y.OCA"}, {"parent_id": 0},
                   {"conditions": (cond(ABOVE, "6708.25"),)}, {"conditions": ()},
                   {"conditions": (cond(BELOW, "6708.25", trigger_method=0),)},
                   {"order_type": "LMT", "limit_price": D("600.00")},
                   {"conditions": (cond(BELOW, "6708.25"), cond(BELOW, "6708.30"))}):
        got = refused(replace(orig, **change), ctx(**held))
        assert got in (R.CONDITIONAL_MODIFICATION_INVALID, R.CONDITION_KIND, R.MARKET_ORDER,
                       R.MARKET_WITHOUT_CONDITION, R.ORDER_QUANTITY_CAP, R.CONDITION_COUNT), change
    for change in ({"oca_group": "paper-test-3:Y.OCA"}, {"parent_id": 0},
                   {"conditions": (cond(ABOVE, "6708.25"),)}):
        assert refused(replace(orig, **change), ctx(**held)) == \
            R.CONDITIONAL_MODIFICATION_INVALID, change


def test_a_plain_order_cannot_gain_a_condition_by_amendment():
    orig = order(order_type="LMT")
    assert refused(replace(orig, conditions=(cond(ABOVE, "7480.30"),)),
                   ctx(original=orig)) == R.CONDITIONAL_MODIFICATION_INVALID
    allowed(replace(orig, limit_price=D("612.10")), ctx(original=orig))  # the old rule stands


# --- the echo comparison (pure) ---------------------------------------------------------------------
def echo_of(o: ProposedOrder, **over) -> ConditionEcho:
    conds = tuple(EchoedCondition(type=1, con_id=c.con_id, exchange=c.exchange,
                                  is_more=c.is_more, price=c.price,
                                  trigger_method=c.trigger_method, conjunction=True)
                  for c in o.conditions)
    base = {"order_id": o.order_id, "order_type": o.order_type, "action": o.action,
            "quantity": "1", "parent_id": o.parent_id, "conditions": conds,
            "cancel_order": False, "ignore_rth": False, "include_overnight": False,
            "oca_group": o.oca_group, "oca_type": o.oca_type}
    base.update(over)
    return ConditionEcho(**base)


def test_an_exact_echo_shows_no_difference():
    a = exit_()
    assert echo_differences(a, echo_of(a)) == ()


@pytest.mark.parametrize("what", ["missing", "no condition", "different level",
                                  "different direction", "wrong contract", "wrong exchange",
                                  "wrong trigger", "wrong group", "wrong group type",
                                  "cancel flag", "outside hours flag", "two conditions",
                                  "other condition type", "other action", "a limit order",
                                  "other quantity", "unreadable quantity", "no parent",
                                  "overnight flag"])
def test_every_echo_difference_is_named(what):
    a = exit_()
    e = echo_of(a)
    c0 = e.conditions[0]
    e = {"missing": None, "no condition": replace(e, conditions=()),
         "different level": replace(e, conditions=(replace(c0, price=D("6698.26")),)),
         "different direction": replace(e, conditions=(replace(c0, is_more=True),)),
         "wrong contract": replace(e, conditions=(replace(c0, con_id=SPY),)),
         "wrong exchange": replace(e, conditions=(replace(c0, exchange=None),)),
         "wrong trigger": replace(e, conditions=(replace(c0, trigger_method=None),)),
         "wrong group": replace(e, oca_group="paper-test-3:OTHER.OCA"),
         "wrong group type": replace(e, oca_type=0), "cancel flag": replace(e, cancel_order=True),
         "outside hours flag": replace(e, ignore_rth=True),
         "two conditions": replace(e, conditions=(c0, c0)),
         "other condition type": replace(e, conditions=(replace(c0, type=3),)),
         "other action": replace(e, action="BUY"), "a limit order": replace(e, order_type="LMT"),
         "other quantity": replace(e, quantity="2"), "unreadable quantity": replace(e, quantity=""),
         "no parent": replace(e, parent_id=0),
         "overnight flag": replace(e, include_overnight=True)}[what]
    assert echo_differences(a, e), what
    assert echo_differences(a, replace(echo_of(a), quantity="1.0")) == ()  # the same quantity


# --- what a second SELL is netted against (_other_working_sells) -----------------------------------
GROUP = "paper-test-3:TB-3.OCA"  # the group of exit_()'s bracket


def test_only_a_working_sell_of_the_same_parent_is_netted_when_a_second_sell_is_judged():
    """The review asked: position 1, a grouped exit working, a stand-alone conditional SELL placed
    -> SELL_EXCEEDS_POSITION. ``_other_working_sells`` leaves out (nets) only working SELLs that
    are children of the SAME parent as the order judged and in its same group (its one-cancels-all
    sibling; the group requirement: the next test); every other working SELL in the contract
    counts, the children of one parent in one group once at the larger."""
    grouped = (WorkingOrder(order_id=101, con_id=SPY, action="SELL", remaining=D(1),
                            parent_id=100, oca_group=GROUP),
               WorkingOrder(order_id=102, con_id=SPY, action="SELL", remaining=D(1),
                            parent_id=100, oca_group=GROUP))
    alone = exit_(105, **STANDALONE)
    assert refused(alone, ctx(position=D(1), working=grouped[:1])) == R.SELL_EXCEEDS_POSITION
    assert refused(alone, ctx(position=D(1), working=grouped)) == R.SELL_EXCEEDS_POSITION
    # the amendment of one exit: its same-parent sibling is netted, so it stands
    orig = exit_(101)
    allowed(replace(orig, conditions=(cond(BELOW, "6708.25"),)),
            ctx(position=D(1), working=grouped[1:], original=orig))
    # a working SELL child of ANOTHER parent counts against it
    other = (WorkingOrder(order_id=202, con_id=SPY, action="SELL", remaining=D(1),
                          parent_id=200, oca_group="paper-test-3:TB-OTHER.OCA"),)
    assert refused(replace(orig, conditions=(cond(BELOW, "6708.25"),)),
                   ctx(position=D(1), working=grouped[1:] + other, original=orig)) == \
        R.SELL_EXCEEDS_POSITION
    # the count itself: parent 100's two children once, parent 200's child once; for an exit of
    # parent 100 only parent 200's child counts
    from tradingbot.ibkr_orders.guard import _other_working_sells
    assert _other_working_sells(ctx(working=grouped + other), alone) == D(2)
    assert _other_working_sells(ctx(working=grouped + other), orig) == D(1)


def test_netting_needs_the_same_parent_and_the_same_non_empty_group():
    """The review's section 4, before the runtime reuses it: a working SELL is netted against a
    second SELL only when it is a child of the SAME parent AND in the SAME NON-EMPTY one-cancels-all
    group (paper-test-3's caps define a group type); and only such a pair counts once. Anything
    else counts on its own. The earlier experiments (no group type in their caps) keep "the same
    parent", exactly as before (their own test: test_oca_siblings_count_once_and_not_...)."""
    from tradingbot.ibkr_orders.guard import _other_working_sells

    def sib(order_id=102, parent_id=100, oca_group=GROUP):
        return WorkingOrder(order_id=order_id, con_id=SPY, action="SELL", remaining=D(1),
                            parent_id=parent_id, oca_group=oca_group)

    orig = exit_(101)
    amended = replace(orig, conditions=(cond(BELOW, "6708.25"),))
    allowed(amended, ctx(position=D(1), working=(sib(),), original=orig))  # the same pair
    for other in (sib(oca_group=""), sib(oca_group="paper-test-3:TB-OTHER.OCA"),
                  sib(parent_id=200)):
        assert refused(amended, ctx(position=D(1), working=(other,), original=orig)) == \
            R.SELL_EXCEEDS_POSITION, other
    # an order with no group nets nothing, not even a child of its own parent
    bare = exit_(101, oca_group="", oca_type=0)
    assert refused(replace(bare, conditions=(cond(BELOW, "6708.25"),)),
                   ctx(position=D(1), working=(sib(oca_group=""),), original=bare)) == \
        R.SELL_EXCEEDS_POSITION
    # counted once only as one group of one parent; without the group, each on its own
    alone = exit_(105, **STANDALONE)
    two = (sib(101), sib(102))
    assert _other_working_sells(ctx(working=two), alone) == D(1)
    assert _other_working_sells(ctx(working=(sib(101, oca_group=""), sib(102, oca_group=""))),
                                alone) == D(2)
    assert _other_working_sells(ctx(working=(sib(101), sib(102, oca_group="paper-test-3:X.OCA"))),
                                alone) == D(2)
    # the earlier experiments' caps: the same parent alone, exactly as before
    for caps in (C.PAPER_TEST_1, C.PAPER_TEST_2):
        bare_two = (sib(101, oca_group=""), sib(102, oca_group=""))
        assert _other_working_sells(ctx(caps=caps, working=bare_two), alone) == D(1)
        assert _other_working_sells(ctx(caps=caps, working=bare_two[1:]), bare) == D(0)
