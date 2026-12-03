"""THE ACCEPTED LIMITS of paper-portfolio-1, pinned in the owner's own numbers (DECIDED 89, point 3:
"Accept the phase-one TLT limits. Size openings and additions from broker-reported USD net
liquidation. At a $1 million balance, the limits are $2,500 modelled entry-to-stop risk per idea,
$100,000 notional per idea, $200,000 across TLT ideas and $1 million gross. Accept the +-10%
campaign-balance check, the TLT rounding rule of 12 shares, and the runaway halt above 20
submissions in 60 seconds or 200 in 24 hours.").

Every test states its dollar figure at a broker-reported net liquidation of $1,000,000 and checks it
where the code enforces it: the sizer (``portfolio.size_idea``, before the gateway), the guard
(``guard.order_guard``, at every frame), the balance rule (``portfolio.balance_problem``) and the
runaway stop (``portfolio.runaway_problem``, before every frame). Each bound is checked at the
figure and one step past it. "Above 20" and "above 200" mean what they say: the 20th submission in
60 seconds and the 200th in 24 hours are sent; the 21st and the 201st are refused and halt the
session before they leave. The last test runs the runtime's own sizer on the fake SDK session: an
opening and an addition, each sized from the net liquidation the broker reports in USD.

The commodity-specific limits of the earlier decisions are not this route's and are not touched.
Invented data only; no socket."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import portfolio as PF
from tradingbot.ibkr_orders.guard import (
    ALLOW,
    ContractFacts,
    GuardContext,
    PortfolioFacts,
    ProposedOrder,
    RefusalReason,
    order_guard,
)

PAPER = "DU9990001"  # synthetic
CON = 15547841
NOW = datetime(2026, 11, 11, 15, 0, tzinfo=UTC)  # 10:00 New York
FACTS = ContractFacts(con_id=CON, symbol="TLT", sec_type="STK", currency="USD",
                      min_tick=Decimal("0.01"), time_zone_id="US/Eastern",
                      liquid_hours="20261111:0930-20261111:1600")
RULES = C.PAPER_PORTFOLIO_1.portfolio
NET_LIQUIDATION = Decimal(1_000_000)  # the broker-reported balance, USD
CAMPAIGN = PortfolioFacts(balance=NET_LIQUIDATION, campaign_balance=NET_LIQUIDATION,
                          confirmed_con_ids=frozenset({CON}), other_notional=Decimal(0))

# The owner's words, in dollars at that balance (DECIDED 89, point 3).
OWNER = {
    "modelled entry-to-stop risk per idea": Decimal(2_500),
    "notional per idea": Decimal(100_000),
    "notional across the route's ideas": Decimal(200_000),
    "gross": Decimal(1_000_000),
}


def buy(qty, limit, oid=10) -> ProposedOrder:
    return ProposedOrder(order_id=oid, order_ref="TB-x", account=PAPER, con_id=CON, symbol="TLT",
                         sec_type="STK", currency="USD", action="BUY", quantity=Decimal(qty),
                         order_type="LMT", limit_price=Decimal(limit), stop_price=None, tif="DAY",
                         outside_rth=False)


def stop(qty, price, oid=11, parent=10) -> ProposedOrder:
    return ProposedOrder(order_id=oid, order_ref="TB-x.STP", account=PAPER, con_id=CON,
                         symbol="TLT", sec_type="STK", currency="USD", action="SELL",
                         quantity=Decimal(qty), order_type="STP", limit_price=None,
                         stop_price=Decimal(price), tif="GTC", outside_rth=False, parent_id=parent)


def ctx(*, position=Decimal(0), portfolio=CAMPAIGN, **kw) -> GuardContext:
    return GuardContext(caps=C.PAPER_PORTFOLIO_1, submissions_used=0, contract=FACTS,
                        expected_account=PAPER, position=position, working=(), now=NOW,
                        implied_position=position, broker_submissions=0, portfolio=portfolio,
                        **kw)


def size(**kw):
    return PF.size_idea(RULES, **{"balance": NET_LIQUIDATION, **kw})


def test_every_constant_is_the_owner_s_number_at_one_million():
    """No constant differs from the owner's words (checked first, as the brief asks)."""
    b = NET_LIQUIDATION
    assert {"modelled entry-to-stop risk per idea": RULES.risk_fraction * b,
            "notional per idea": RULES.idea_notional_fraction * b,
            "notional across the route's ideas": RULES.family_notional_fraction * b,
            "gross": RULES.gross_fraction * b} == OWNER
    assert RULES.balance_tolerance * b == Decimal(100_000)  # plus or minus 10%
    assert RULES.size_lot == 12
    assert (RULES.runaway_per_minute, RULES.runaway_per_day) == (20, 200)
    # sized from the broker-reported USD net liquidation, never a number in a config
    assert (RULES.balance_tag, RULES.balance_currency) == ("NetLiquidation", "USD")
    assert RULES.routes == ("TLT",)


def test_the_risk_per_idea_is_2500_dollars():
    # the sizer: entry 88.12, stop 85.50: 2.62 a share; 954 shares fit, 948 is the lot below
    units, bounds = size(entry=Decimal("88.12"), stop=Decimal("85.50"))
    assert units == bounds["risk"] == 948
    assert units * Decimal("2.62") <= OWNER["modelled entry-to-stop risk per idea"]
    assert (units + 12) * Decimal("2.62") > OWNER["modelled entry-to-stop risk per idea"]
    # an addition counts the idea's risk already held (at its cost, to the stop it carries)
    units, bounds = size(entry=Decimal("88.12"), stop=Decimal("86.40"), idea_held=948,
                         idea_avg=Decimal("88.12"))
    assert bounds["risk"] == 504
    assert (948 + 504) * Decimal("1.72") <= OWNER["modelled entry-to-stop risk per idea"]
    assert (948 + 516) * Decimal("1.72") > OWNER["modelled entry-to-stop risk per idea"]
    # the guard, at every frame of a bracket: exactly $2,500 passes, a cent more does not
    entry = buy(1000, "100")
    at = stop(1000, "97.50")  # 1000 x 2.50 = 2,500
    assert order_guard(entry, ctx(bracket=(entry, at), still_to_send=1)) is ALLOW
    past = stop(1000, "97.49")  # 1000 x 2.51 = 2,510
    assert order_guard(entry, ctx(bracket=(entry, past), still_to_send=1)).reason == \
        RefusalReason.RISK_CAP


def test_the_notional_per_idea_is_100000_dollars():
    # the sizer, an opening whose risk allows more: 1134 shares fit at 88.12, 1128 is the lot below
    units, bounds = size(entry=Decimal("88.12"), stop=Decimal("88.00"))
    assert units == bounds["idea_notional"] == 1128
    assert units * Decimal("88.12") <= OWNER["notional per idea"]
    assert (units + 12) * Decimal("88.12") > OWNER["notional per idea"]
    # an addition: the idea's own notional already held counts (the opening's 948 shares)
    units, bounds = size(entry=Decimal("88.12"), stop=Decimal("86.40"), idea_held=948,
                         idea_avg=Decimal("88.12"))
    assert units == bounds["idea_notional"] == 180
    assert (948 + units) * Decimal("88.12") <= OWNER["notional per idea"]
    assert (948 + units + 12) * Decimal("88.12") > OWNER["notional per idea"]
    # the guard, at every BUY frame: exactly $100,000 passes, one share more does not
    assert order_guard(buy(1000, "100"), ctx()) is ALLOW
    assert order_guard(buy(1001, "100"), ctx()).reason == RefusalReason.NOTIONAL_CAP


def test_the_route_s_ideas_together_are_200000_dollars():
    # the sizer: $150,000 already held in the contract by other ideas leaves $50,000
    units, bounds = size(entry=Decimal(100), stop=Decimal("99.90"),
                         contract_notional=Decimal(150_000))
    assert units == bounds["family_notional"] == 492  # 500 fit, 492 is the lot below
    assert Decimal(150_000) + units * 100 <= OWNER["notional across the route's ideas"]
    # the guard: held and this BUY together at exactly $200,000 pass; one share more does not
    assert order_guard(buy(500, "100"), ctx(position=Decimal(1500))) is ALLOW
    assert order_guard(buy(500, "100"), ctx(position=Decimal(1501))).reason == \
        RefusalReason.FAMILY_NOTIONAL_CAP


def test_everything_held_is_1000000_dollars():
    # the sizer: $990,000 held in all leaves $10,000: 100 shares fit, 96 is the lot below
    units, bounds = size(entry=Decimal(100), stop=Decimal("99.90"),
                         gross_notional=Decimal(990_000))
    assert units == bounds["gross"] == 96
    # the guard: $800,000 elsewhere and $200,000 here is exactly $1,000,000: passes; a cent more
    # elsewhere does not
    at = replace(CAMPAIGN, other_notional=Decimal(800_000))
    assert order_guard(buy(500, "100"), ctx(position=Decimal(1500), portfolio=at)) is ALLOW
    past = replace(CAMPAIGN, other_notional=Decimal("800000.01"))
    assert order_guard(buy(500, "100"), ctx(position=Decimal(1500), portfolio=past)).reason == \
        RefusalReason.GROSS_EXPOSURE_CAP


@pytest.mark.parametrize(("read", "passes"), [
    (Decimal(900_000), True), (Decimal(1_100_000), True),  # exactly 10% away: within
    (Decimal("899999.99"), False), (Decimal("1100000.01"), False),  # a cent past: refused
])
def test_the_campaign_balance_check_is_plus_or_minus_10_percent(read, passes):
    problem = PF.balance_problem(RULES, read, NET_LIQUIDATION)
    verdict = order_guard(buy(12, "88.12"), ctx(portfolio=replace(CAMPAIGN, balance=read)))
    if passes:
        assert problem is None and verdict is ALLOW
    else:
        assert problem.startswith(PF.BALANCE_OUT_OF_TOLERANCE)
        assert verdict.reason == RefusalReason.BALANCE_OUT_OF_TOLERANCE


def test_every_size_is_a_multiple_of_12_shares_rounded_down():
    for entry, stop_at in (("88.12", "85.50"), ("88.12", "88.00"), ("91.37", "90.01"),
                           ("87.05", "79.90")):
        units, bounds = size(entry=Decimal(entry), stop=Decimal(stop_at))
        assert units > 0 and units % 12 == 0 and all(v % 12 == 0 for v in bounds.values())
    # eleven shares' worth of room is no lot: nothing is sized (the action is held)
    units, _ = size(entry=Decimal(100), stop=Decimal("99.90"), gross_notional=Decimal(998_900))
    assert units == 0


def _times(at: datetime, ages: list[float]) -> list[str]:
    return [(at - timedelta(seconds=a)).isoformat() for a in ages]


def test_the_runaway_halt_is_above_20_in_60_seconds():
    # 19 already sent in the last minute: the 20th passes (exactly 20 is not "above 20")
    assert PF.runaway_problem(RULES, _times(NOW, [s * 3 for s in range(19)]), NOW) is None
    # 20 already sent: the 21st would be above 20: refused, and the binding halts before it leaves
    problem = PF.runaway_problem(RULES, _times(NOW, [s * 2.9 for s in range(20)]), NOW)
    assert problem.startswith(PF.RUNAWAY) and "21 submissions in 60 seconds" in problem
    # a submission exactly 60 seconds old has left the minute
    assert PF.runaway_problem(RULES, _times(NOW, [60.0] * 20), NOW) is None


def test_the_runaway_halt_is_above_200_in_24_hours():
    day = [61.0 + s * 400 for s in range(199)]  # 199 in the day, none in the last minute
    assert PF.runaway_problem(RULES, _times(NOW, day), NOW) is None  # the 200th passes
    problem = PF.runaway_problem(RULES, _times(NOW, [*day, 70000.0]), NOW)
    assert problem.startswith(PF.RUNAWAY) and "201 submissions in 24 hours" in problem
    assert PF.runaway_problem(RULES, _times(NOW, [86400.0] * 200), NOW) is None  # a day old


def test_openings_and_additions_are_sized_from_the_broker_reported_usd_net_liquidation(tmp_path):
    """The runtime's own sizer on the fake SDK session: the opening, then (the stop raised) an
    addition, each sized from the net liquidation the broker reports in USD for that post. At
    $1,000,000 the opening is bound by its risk and the addition by the idea's notional; at a
    reported $950,000 (inside the campaign's 10%) the same opening is smaller."""
    pytest.importorskip("ibapi")
    import pf_harness as H
    from test_pf_route_sdk import _balance

    def sized(run) -> list[tuple[str, int, str]]:
        return [(e["detail"]["action"], e["detail"]["units"], e["detail"]["binding"])
                for e in run.service.store.events() if e["event"] == "PAPER_PORTFOLIO_SIZED"]

    with H.PortfolioRun(tmp_path / "million") as run:
        for text in (H.OPEN_A, H.RAISE_A, H.ADD_A):
            run.post(text)
            run.cycles(2)
            assert run.last_decision()["status"] == "EXECUTED", run.last_decision()
        assert sized(run) == [("OPEN", 948, "risk"), ("ADD", 180, "idea_notional")]
        assert run.broker_position() == 948 + 180
        assert run.broker_position() * Decimal("88.12") <= OWNER["notional per idea"]
    with H.PortfolioRun(tmp_path / "lower") as run:
        _balance(run, "950000.00")
        run.post(H.OPEN_A)
        run.cycles(2)
        assert run.last_decision()["status"] == "EXECUTED", run.last_decision()
        assert sized(run) == [("OPEN", 900, "risk")]  # 2,375 / 2.62 = 906 -> 900
        _balance(run, "950000.00", currency="EUR")  # not USD: no balance to size on
        run.post(H.RAISE_A)
        run.cycles(2)
        run.post(H.ADD_A)
        run.cycles(2)
        d = run.last_decision()
        assert d["status"] == "HOLD" and "PORTFOLIO_BALANCE_UNKNOWN" in d["reasons"], d
