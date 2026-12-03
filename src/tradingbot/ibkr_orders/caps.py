"""Experiment caps for the paper order mode (SDK-free).

The caps are code constants on purpose: changing any of them is a code change that goes through
review. The private config can only NAME an experiment (``orders = "paper-test-1"``,
``"paper-test-2"`` or ``"paper-test-3"``); it cannot
define or widen one. An experiment name that is not a key of ``EXPERIMENTS`` refuses order mode.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType

# --- broker SDK constants, written out here because this module is SDK-free. Each value is taken
# from the ibapi 1052.1 source and asserted against it in tests/test_ibkr_paper_test_3_sdk.py:
PRICE_CONDITION_TYPE = 1  # ibapi/order_condition.py: OrderCondition.Price = 1
TRIGGER_METHOD_LAST = 2  # ibapi/order_condition.py: PriceCondition.TriggerMethodEnum "Last" = 2
# ibapi/order.py, Order.ocaType: "1 = CANCEL_WITH_BLOCK, 2 = REDUCE_WITH_BLOCK, 3 = REDUCE_NON_BLOCK"
OCA_CANCEL_WITH_BLOCK = 1


@dataclass(frozen=True)
class IndexConditionCap:
    """The ONE condition an experiment may attach to an order (paper-test-3): a price condition
    on this index, fired by its last price. The index's contract id is the one the session itself
    resolves (exactly one match, else the stage refuses); it is never written here."""

    symbol: str
    sec_type: str
    exchange: str
    currency: str
    trigger_method: int  # TRIGGER_METHOD_LAST
    max_per_order: int = 1  # at most one condition per order: no conjunction of conditions


@dataclass(frozen=True)
class PortfolioRules:
    """paper-portfolio-1 (DECIDED 80; NOT authorized): what replaces the three removed caps (the
    one-share limits, one opening per journal, the count of submissions) in that mode ONLY. Every
    number is the owner's to accept or change at merge; each is a code constant on purpose.

    * size from the broker's OWN reported balance (``balance_tag`` in ``balance_currency``), read at
      start and before every opening, never a number in a config: an idea's entry-to-stop risk at
      most ``risk_fraction`` of it, its notional at most ``idea_notional_fraction`` (every BUY order
      too), a family's (here: the contract's) long notional at most
      ``family_notional_fraction``, every position together at most ``gross_fraction`` (no
      leverage); whole units rounded DOWN to a multiple of ``size_lot``; zero: refused;
    * the balance read must be within ``balance_tolerance`` of the campaign's balance, which the
      owner records once in the journal's header (``init_portfolio_journal``);
    * a runaway stop, NOT a submission cap: more than ``runaway_per_minute`` submissions in any
      60 seconds or ``runaway_per_day`` in any 24 hours HALTS the session (the owner asked for no
      submission-count cap and may remove this);
    * entries are ``entry_tif`` (DAY); protective orders ``protective_tif`` (GTC, held overnight
      at the broker); nothing outside regular hours;
    * ``routes``: the families with a working route (phase 1: TLT shares with a stop at the
      broker); an order for anything else is refused."""

    routes: tuple[str, ...]
    risk_fraction: Decimal
    idea_notional_fraction: Decimal
    family_notional_fraction: Decimal
    gross_fraction: Decimal
    balance_tolerance: Decimal
    size_lot: int
    runaway_per_minute: int
    runaway_per_day: int
    balance_tag: str = "NetLiquidation"
    balance_currency: str = "USD"
    entry_tif: str = "DAY"
    protective_tif: str = "GTC"


@dataclass(frozen=True)
class ExperimentCaps:
    name: str
    symbol: str  # the only symbol; its contract ID is the one the session itself resolves
    sec_type: str
    currency: str
    max_order_quantity: int  # per order
    max_net_position: int  # long, in shares, counting working buys
    max_order_notional: Decimal  # quantity x limit (LMT) or stop (STP) price, in `currency`
    max_submissions: int  # every placeOrder: entries, bracket children and amendments
    order_types: frozenset[str]  # IBKR orderType strings
    tifs: frozenset[str]
    long_only: bool = True
    outside_rth_allowed: bool = False
    primary_exchange: str = ""  # used only to resolve the one contract (SMART routing)
    # --- added for paper-test-3. At their defaults (every other experiment) they change nothing,
    # and they are left out of the caps digest (``counter.caps_digest``), so the digest and the
    # journal header of paper-test-1 and paper-test-2 are byte-for-byte what they were.
    # The one condition an order may carry; None: no condition of any kind.
    index_condition: IndexConditionCap | None = None
    # The one-cancels-all type the two exits of one entry must carry (OCA_CANCEL_WITH_BLOCK);
    # 0: this experiment has no one-cancels-all rule beyond the earlier behaviour.
    oca_type: int = 0
    # A conditional market SELL (the only market order "MKT" in order_types allows) has no price:
    # its value is judged at a LIVE two-sided bid whose two sides are each at most this many
    # seconds old, read for that submission (else at a fallback, guard.market_sell_value).
    # 0: no market order.
    market_quote_max_age_seconds: int = 0
    # --- added for paper-portfolio-1 (DECIDED 80). None (every other experiment): nothing changes,
    # and the field is left out of the caps digest (``counter.caps_digest``) like the three above.
    # Set: ``max_order_quantity``, ``max_net_position`` and ``max_submissions`` do not exist in that
    # mode (the guard, the session and the journal read this first) and these rules bind instead.
    portfolio: PortfolioRules | None = None

    @property
    def ref_prefix(self) -> str:
        """Every order of the experiment carries this before the execution core's own reference
        in ``orderRef``, so the broker's own history can be counted for the experiment."""
        return f"{self.name}:"


PAPER_TEST_1 = ExperimentCaps(
    name="paper-test-1",
    symbol="TLT",
    sec_type="STK",
    currency="USD",
    max_order_quantity=1,
    max_net_position=1,
    max_order_notional=Decimal(150),
    # 2 (stage 2) + 7 (stage 3 at worst: entry, stop, one amendment, and two close attempts of a
    # closing limit plus the stop placed again after it was cancelled unfilled); see experiment.py
    max_submissions=9,
    order_types=frozenset({"LMT", "STP"}),
    tifs=frozenset({"DAY"}),
    long_only=True,
    outside_rth_allowed=False,
    primary_exchange="NASDAQ",
)

# paper-test-2 (YOUR CALL 17; NOT authorized): every rule of paper-test-1 except the cap:
# 1 (stage 2, one unfillable order) + 2 (stage 3, the unfillable bracket) + 7 (stage 4) = 10.
# Its own journal and evidence (both are named after the experiment). See experiment.py.
PAPER_TEST_2 = replace(PAPER_TEST_1, name="paper-test-2", max_submissions=10)

# paper-test-3 (DECIDED 71 / 72; NOT authorized): one share of SPY with broker-held protection that
# the S&P 500 index fires. THREE CAPS ARE NEW and are the owner's to accept at merge:
#   * order value 1,000 USD per order (a limit: quantity x limit; the conditional market SELL:
#     quantity x the live bid read for that submission, else, never refused for want of a quote,
#     x its BUY parent's limit (a bracket child) or the entry's fill price (an exit of a held
#     share): guard.market_sell_value);
#   * order types: LMT, and MKT ONLY as a SELL carrying the one allowed condition that is either a
#     protective child no larger than its BUY parent or reduces a held long (a BUY is a limit);
#   * 13 submissions: 1 (stage 2) + 3 (stage 3) + 9 (stage 4 at worst); see experiment.py.
# Conditions: at most one per order, only a price condition on the SPX index (IND, CBOE, USD) the
# session resolves, fired by its last price, never cancelling the order, regular hours only.
# One-cancels-all: only the two exits of one entry, type CANCEL_WITH_BLOCK. No STP.
PAPER_TEST_3 = ExperimentCaps(
    name="paper-test-3",
    symbol="SPY",
    sec_type="STK",
    currency="USD",
    max_order_quantity=1,
    max_net_position=1,
    max_order_notional=Decimal(1000),
    max_submissions=13,
    order_types=frozenset({"LMT", "MKT"}),
    tifs=frozenset({"DAY"}),
    long_only=True,
    outside_rth_allowed=False,
    primary_exchange="ARCA",
    index_condition=IndexConditionCap(symbol="SPX", sec_type="IND", exchange="CBOE",
                                      currency="USD", trigger_method=TRIGGER_METHOD_LAST),
    oca_type=OCA_CANCEL_WITH_BLOCK,
    market_quote_max_age_seconds=3,
)

# paper-runtime-1 (DECIDED 72; NOT authorized): the RUNTIME's one paper experiment, every rule of
# paper-test-3 (one share of SPY, LMT entry, the index-fired exits as the conditional market SELLs
# of one one-cancels-all group, DAY, regular hours, 1,000 USD per order) with its own name, journal,
# order-reference prefix and submission cap. It has no stage plan (the stage scripts refuse it):
# only the runtime service in mode "paper" places its orders, from an instruction the gateway
# approved (tradingbot.runtime.paper). The cap is the owner's to accept: the end-to-end test's
# worst case is 5 = 3 (the entry and its two exits) + 1 (a stop amendment) + 1 (the publisher's
# closing limit; the bounded exit mode places no protection again after an unfilled close when the
# idea has a target, it reports the position unprotected), plus ONE spare for a second amendment or
# a second close: 6. The cap alone does NOT keep the journal to one sequence: after an index-fired
# exit or an unfilled entry (3 used) a second bracket of 3 would fit. One sequence per journal is
# the runtime binding's own rule (runtime_binding.ONE_OPENING): a second opening is refused,
# whatever the count. Cancels are never counted.
PAPER_RUNTIME_1 = replace(PAPER_TEST_3, name="paper-runtime-1", max_submissions=6)

# paper-portfolio-1 (DECIDED 80; NOT authorized): ONE reusable multi-asset paper portfolio session,
# run by the runtime in mode "paper" INSTEAD of paper-runtime-1 when the private order config names
# it. Phase 1 has one route: TLT shares, a LMT entry (DAY) with a protective STP (and a LMT target
# when the idea states one) held at the broker overnight (GTC), long only, regular hours only. The
# one-share limits, one opening per journal and the count of submissions do not exist here (0 below
# means "not in this mode": ``portfolio`` decides); the rules of ``PortfolioRules`` bind instead.
# Every number is the owner's to accept or change at merge:
#   risk per idea 0.25 % of the balance; an idea's notional (and every BUY) 10 %; the contract's
#   long notional 20 %; everything held 100 % (no leverage); the balance within 10 % of the
#   campaign's; whole shares rounded down to a multiple of 12 (so a half, a third or a quarter of
#   an opening is whole); the runaway stop at 20 submissions in 60 s or 200 in 24 h.
PAPER_PORTFOLIO_1 = ExperimentCaps(
    name="paper-portfolio-1",
    symbol="TLT",
    sec_type="STK",
    currency="USD",
    max_order_quantity=0,
    max_net_position=0,
    max_order_notional=Decimal(0),
    max_submissions=0,
    order_types=frozenset({"LMT", "STP"}),
    tifs=frozenset({"DAY", "GTC"}),
    long_only=True,
    outside_rth_allowed=False,
    primary_exchange="NASDAQ",
    # The one-cancels-all type of an entry's stop and target (the independent review's B3): cancel
    # with block, so the two can never both fill. Sent on the pair's frames, checked at the wire
    # (``session._portfolio_oca_wire_problems``), and the guard nets the pair once only when the
    # broker's listing echoes their common group with this type (``session._fresh_state``).
    # paper-test-3's placement rule for its groups (``guard._oca_refusal``) is not this mode's.
    oca_type=OCA_CANCEL_WITH_BLOCK,
    portfolio=PortfolioRules(
        routes=("TLT",), risk_fraction=Decimal("0.0025"), idea_notional_fraction=Decimal("0.10"),
        family_notional_fraction=Decimal("0.20"), gross_fraction=Decimal(1),
        balance_tolerance=Decimal("0.10"), size_lot=12, runaway_per_minute=20,
        runaway_per_day=200),
)

# Hard ceiling of the owner's OPTIONAL stage-3 entry allowance (``stage3_entry_allowance_ticks``
# in the private order config): stage 3 states its entry as the ask plus at most this many min
# ticks. A code constant on purpose; the config can choose 0..this, never more.
MAX_STAGE3_ENTRY_ALLOWANCE_TICKS = 5

# Read-only mapping: the registry cannot be extended at run time through this name.
EXPERIMENTS = MappingProxyType({PAPER_TEST_1.name: PAPER_TEST_1, PAPER_TEST_2.name: PAPER_TEST_2,
                                PAPER_TEST_3.name: PAPER_TEST_3,
                                PAPER_RUNTIME_1.name: PAPER_RUNTIME_1,
                                PAPER_PORTFOLIO_1.name: PAPER_PORTFOLIO_1})
