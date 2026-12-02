"""Experiment caps for the paper order mode (SDK-free).

The caps are code constants on purpose: changing any of them is a code change that goes through
review. The private config can only NAME an experiment (``orders = "paper-test-1"``,
``"paper-test-2"`` or ``"paper-test-3"``, or the repeatable session type
``"paper-tlt-session"``); it cannot
define or widen one. An experiment name that is not a key of ``EXPERIMENTS`` refuses order mode.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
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
    # --- added for the repeatable TLT session type (``PAPER_TLT_SESSION``). At their defaults
    # (every experiment above) they change nothing and are left out of the caps digest.
    # True: a SESSION TYPE, not an experiment. The private config can only name it; each New
    # York trading day it runs as its own experiment, ``daily_caps(type, day)``, named
    # "<type>-<YYYYMMDD>", with its own journal, evidence and order-reference prefix, derived by
    # the order session itself from its own clock (``PaperOrderSession``).
    daily: bool = False
    # (hour, minute) New York: no BUY (an entry, or an amendment of one) at or after it
    # (``guard.RefusalReason.BUY_AFTER_LATEST_TIME``). None: no such rule.
    latest_buy_new_york: tuple[int, int] | None = None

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

# Hard ceiling of the owner's OPTIONAL stage-3 entry allowance (``stage3_entry_allowance_ticks``
# in the private order config): stage 3 states its entry as the ask plus at most this many min
# ticks. A code constant on purpose; the config can choose 0..this, never more.
MAX_STAGE3_ENTRY_ALLOWANCE_TICKS = 5

# The repeatable one-share TLT paper session type (DECIDED 71 / 72 / 73 / 75; NOT authorized):
# the owner's B2 limits as code constants. TLT only, STK, USD, the conId the session resolves;
# long only; 1 share per order and net; 150 USD per order; LMT and STP only (a BUY always a
# limit); DAY; regular hours; AT MOST 12 SUBMISSIONS PER SESSION; at most one session per New
# York trading day (``daily``: its own journal, evidence and reference prefix, named by its
# date); no BUY at or after 15:00 New York. The fixed probe menu, its counts and the time limits
# of a session are in ``tlt_plan.py``; the probes in ``tlt_session.py``.
PAPER_TLT_SESSION = ExperimentCaps(
    name="paper-tlt-session",
    symbol="TLT",
    sec_type="STK",
    currency="USD",
    max_order_quantity=1,
    max_net_position=1,
    max_order_notional=Decimal(150),
    max_submissions=12,
    order_types=frozenset({"LMT", "STP"}),
    tifs=frozenset({"DAY"}),
    long_only=True,
    outside_rth_allowed=False,
    primary_exchange="NASDAQ",
    daily=True,
    latest_buy_new_york=(15, 0),
)
# The day a daily session belongs to is its date in this zone (the session's own clock).
SESSION_DAY_ZONE = "America/New_York"


def daily_caps(caps: ExperimentCaps, day: date) -> ExperimentCaps:
    """One day's session of a daily session type: the same caps, named "<type>-<YYYYMMDD>" (so
    its journal, its evidence and its orders' reference prefix are that day's alone), no longer
    a type itself. Refuses anything but a daily type of the registry."""
    if not caps.daily or EXPERIMENTS.get(caps.name) is not caps:
        raise ValueError(f"{caps.name!r} is not a daily session type of the registry")
    if not isinstance(day, date) or isinstance(day, datetime):
        raise TypeError(f"a session day is a date, not {day!r}")
    return replace(caps, name=f"{caps.name}-{day:%Y%m%d}", daily=False)


# Read-only mapping: the registry cannot be extended at run time through this name.
EXPERIMENTS = MappingProxyType({PAPER_TEST_1.name: PAPER_TEST_1, PAPER_TEST_2.name: PAPER_TEST_2,
                                PAPER_TEST_3.name: PAPER_TEST_3,
                                PAPER_TLT_SESSION.name: PAPER_TLT_SESSION})
