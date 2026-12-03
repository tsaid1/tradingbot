"""paper-portfolio-1 (DECIDED 80), SDK-free: the three removed caps are gone in this mode ONLY and
still bind in every other experiment; every rule that replaces them refuses; the sizing rule at its
bounds; the campaign journal; the runaway stop; the four existing experiments' caps digests. Runs with
and without the SDK. Invented data only."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import portfolio as PF
from tradingbot.ibkr_orders.counter import (
    CounterCorrupt,
    JournalExists,
    caps_digest,
    init_journal,
    journal_paths,
)
from tradingbot.ibkr_orders.guard import (
    ALLOW,
    ContractFacts,
    GuardContext,
    PortfolioFacts,
    ProposedOrder,
    RefusalReason,
    WorkingOrder,
    order_guard,
)

PAPER = "DU9990001"  # synthetic
MASKED = "DU****001"
CON = 15547841
NOW = datetime(2026, 11, 11, 15, 0, tzinfo=UTC)  # 10:00 New York
HOURS = "20261111:0930-20261111:1600"
FACTS = ContractFacts(con_id=CON, symbol="TLT", sec_type="STK", currency="USD",
                      min_tick=Decimal("0.01"), time_zone_id="US/Eastern", liquid_hours=HOURS)
PF1 = C.PAPER_PORTFOLIO_1
RULES = PF1.portfolio
MILLION = Decimal(1000000)
GOOD = PortfolioFacts(balance=MILLION, campaign_balance=MILLION, confirmed_con_ids=frozenset({CON}),
                      other_notional=Decimal(0))
STAGED = [C.PAPER_TEST_1, C.PAPER_TEST_2, C.PAPER_TEST_3, C.PAPER_RUNTIME_1]
# the four existing experiments' digests, as every earlier hand-back recorded them
DIGESTS = {"paper-test-1": "c370100803105911413057cabacd85a0f708f9aeb18227a810a04b7977d7ebcb",
           "paper-test-2": "5cf770d0316385f5a04ab6c4623402ba6f2868b2e9b8d1e7e9c7a14bc721f849",
           "paper-test-3": "45debb2ef054d0e6b7d6924b728f4c86c2bbc5948eb7b5e03edf99c1776fc2d4",
           "paper-runtime-1": "0a5cf26885fee2033e139749f3306829ef030f8ed94d33da2020259a4c7fc8de"}


def buy(qty=600, limit="88.12", tif="DAY", oid=10, **kw) -> ProposedOrder:
    return ProposedOrder(order_id=oid, order_ref="TB-x", account=PAPER, con_id=CON, symbol="TLT",
                         sec_type="STK", currency="USD", action="BUY", quantity=Decimal(qty),
                         order_type="LMT", limit_price=Decimal(limit), stop_price=None, tif=tif,
                         outside_rth=False, **kw)


def stop(qty=600, price="86.00", tif="GTC", oid=11, parent=10, **kw) -> ProposedOrder:
    return ProposedOrder(order_id=oid, order_ref="TB-x.STP", account=PAPER, con_id=CON,
                         symbol="TLT", sec_type="STK", currency="USD", action="SELL",
                         quantity=Decimal(qty), order_type="STP", limit_price=None,
                         stop_price=Decimal(price), tif=tif, outside_rth=False, parent_id=parent,
                         **kw)


def sell(qty=600, limit="88.10", tif="DAY", oid=12) -> ProposedOrder:
    return ProposedOrder(order_id=oid, order_ref="TB-y", account=PAPER, con_id=CON, symbol="TLT",
                         sec_type="STK", currency="USD", action="SELL", quantity=Decimal(qty),
                         order_type="LMT", limit_price=Decimal(limit), stop_price=None, tif=tif,
                         outside_rth=False)


def ctx(caps=PF1, *, used=0, position=Decimal(0), working=(), portfolio=GOOD, **kw) -> GuardContext:
    return GuardContext(caps=caps, submissions_used=used, contract=FACTS, expected_account=PAPER,
                        position=position, working=tuple(working), now=NOW,
                        implied_position=position, broker_submissions=0,
                        portfolio=portfolio if caps.portfolio is not None else None, **kw)


# --- point 1: one new experiment; the four others unchanged ----------------------------------------
def test_the_portfolio_experiment_is_registered_and_the_four_others_keep_their_digests():
    assert C.EXPERIMENTS["paper-portfolio-1"] is PF1
    assert PF1.portfolio is not None and all(c.portfolio is None for c in STAGED)
    assert {c.name: caps_digest(c) for c in STAGED} == DIGESTS
    assert caps_digest(PF1) not in DIGESTS.values()


def test_the_rules_are_the_stated_numbers():
    r = RULES
    assert r.routes == ("TLT",)
    assert (r.risk_fraction, r.idea_notional_fraction, r.family_notional_fraction,
            r.gross_fraction, r.balance_tolerance) == (Decimal("0.0025"), Decimal("0.10"),
                                                        Decimal("0.20"), Decimal(1),
                                                        Decimal("0.10"))
    assert (r.size_lot, r.runaway_per_minute, r.runaway_per_day) == (12, 20, 200)
    assert (r.balance_tag, r.balance_currency, r.entry_tif, r.protective_tif) == (
        "NetLiquidation", "USD", "DAY", "GTC")
    assert PF1.long_only and not PF1.outside_rth_allowed and "MKT" not in PF1.order_types


# --- point 2: the three caps are gone in this mode, and still bind everywhere else -----------------
def test_the_one_share_limits_are_gone_in_this_mode_only():
    assert order_guard(buy(qty=600), ctx()) is ALLOW  # per order
    held = ctx(position=Decimal(900), working=[WorkingOrder(order_id=5, con_id=CON, action="BUY",
                                                             remaining=Decimal(100))])
    assert order_guard(buy(qty=600), held) is ALLOW  # net, working buys included
    for caps in (C.PAPER_TEST_1, C.PAPER_TEST_2):
        assert order_guard(buy(qty=2, limit="50"), ctx(caps)).reason == \
            RefusalReason.ORDER_QUANTITY_CAP
        assert order_guard(buy(qty=1, limit="88.12"), ctx(caps, position=Decimal(1))).reason \
            == RefusalReason.POSITION_CAP


def test_the_count_of_submissions_is_gone_in_this_mode_only():
    assert order_guard(buy(), ctx(used=10_000)) is ALLOW
    for caps in STAGED:
        refusal = order_guard(buy(qty=1, limit="1"), ctx(caps, used=caps.max_submissions))
        assert refusal.reason == RefusalReason.EXPERIMENT_FINISHED, caps.name


def test_the_count_unknown_and_the_broker_mismatch_still_refuse_in_this_mode():
    assert order_guard(buy(), ctx(used=None)).reason == RefusalReason.SUBMISSION_COUNT_UNKNOWN
    c = replace(ctx(used=1), broker_submissions=2)
    assert order_guard(buy(), c).reason == RefusalReason.SUBMISSION_COUNT_MISMATCH


def test_the_portfolio_journal_has_no_cap_and_the_others_keep_theirs(tmp_path):
    PF.init_portfolio_journal(tmp_path, PF1, MASKED, MILLION)
    j = PF.PortfolioJournal(tmp_path, PF1, MASKED)
    j.open()
    for n in range(1, 30):
        assert j.record(order_id=n, order_ref=f"paper-portfolio-1:TB-{n}", kind="SINGLE",
                        action="BUY", quantity=Decimal(500), order_type="LMT",
                        limit_price=Decimal("88.12"), stop_price=None, parent_id=0) == n
    j.close()


# --- point 2: every rule that replaces them refuses -------------------------------------------------
def test_an_unconfirmed_contract_is_refused():
    c = ctx(portfolio=replace(GOOD, confirmed_con_ids=frozenset()))
    assert order_guard(buy(), c).reason == RefusalReason.CONTRACT_NOT_CONFIRMED
    assert order_guard(sell(), replace(c, position=Decimal(600), implied_position=Decimal(600))
                       ).reason == RefusalReason.CONTRACT_NOT_CONFIRMED
    no_facts = replace(ctx(), portfolio=None)
    assert order_guard(buy(), no_facts).reason == RefusalReason.CONTRACT_NOT_CONFIRMED


@pytest.mark.parametrize("balance", [None, Decimal(0), Decimal(-5), Decimal("NaN")])
def test_an_opening_without_a_usable_balance_is_refused(balance):
    c = ctx(portfolio=replace(GOOD, balance=balance))
    assert order_guard(buy(), c).reason == RefusalReason.BALANCE_UNKNOWN
    # a sale needs no balance (it only reduces what is held)
    held = replace(c, position=Decimal(600), implied_position=Decimal(600))
    assert order_guard(sell(), held) is ALLOW


def test_an_opening_without_the_campaign_balance_is_refused():
    c = ctx(portfolio=replace(GOOD, campaign_balance=None))
    assert order_guard(buy(), c).reason == RefusalReason.BALANCE_UNKNOWN


def test_the_balance_tolerance_at_its_bounds():
    inside = [Decimal(900000), Decimal(1100000)]
    outside = [Decimal("899999.99"), Decimal("1100000.01")]
    for b in inside:
        assert order_guard(buy(qty=12), ctx(portfolio=replace(GOOD, balance=b))) is ALLOW
    for b in outside:
        assert order_guard(buy(qty=12), ctx(portfolio=replace(GOOD, balance=b))).reason == \
            RefusalReason.BALANCE_OUT_OF_TOLERANCE


def test_a_buy_s_notional_at_its_bound():
    # a tenth of one million at 100.00: 1000 units pass, 1001 do not
    assert order_guard(buy(qty=1000, limit="100"), ctx()) is ALLOW
    assert order_guard(buy(qty=1001, limit="100"), ctx()).reason == RefusalReason.NOTIONAL_CAP


def test_a_sale_has_no_notional_cap_in_this_mode():
    held = ctx(position=Decimal(2000), working=())
    held = replace(held, implied_position=Decimal(2000))
    assert order_guard(sell(qty=2000, limit="100"), held) is ALLOW


def test_the_contract_s_notional_at_its_bound():
    # a fifth of one million at 100.00: 1500 held + 500 = 2000 pass; 1501 held + 500 do not
    held = ctx(position=Decimal(1500))
    assert order_guard(buy(qty=500, limit="100"), held) is ALLOW
    over = ctx(position=Decimal(1501))
    assert order_guard(buy(qty=500, limit="100"), over).reason == \
        RefusalReason.FAMILY_NOTIONAL_CAP
    working = ctx(position=Decimal(1500), working=[WorkingOrder(order_id=7, con_id=CON,
                                                                action="BUY", remaining=Decimal(1))])
    assert order_guard(buy(qty=500, limit="100"), working).reason == \
        RefusalReason.FAMILY_NOTIONAL_CAP


def test_everything_held_at_its_bound():
    # one million in all: 800,000 elsewhere + 2000 x 100.00 pass; one cent more does not
    c = ctx(position=Decimal(1500), portfolio=replace(GOOD, other_notional=Decimal(800000)))
    assert order_guard(buy(qty=500, limit="100"), c) is ALLOW
    c = ctx(position=Decimal(1500), portfolio=replace(GOOD, other_notional=Decimal("800000.01")))
    assert order_guard(buy(qty=500, limit="100"), c).reason == RefusalReason.GROSS_EXPOSURE_CAP
    c = ctx(portfolio=replace(GOOD, other_notional=None))
    assert order_guard(buy(), c).reason == RefusalReason.GROSS_EXPOSURE_CAP


def test_a_bracket_s_risk_at_its_bound():
    # a quarter of one percent of one million: 2500. 1000 x (100.00 - 97.50) passes; 97.49 not
    entry, child = buy(qty=1000, limit="100"), stop(qty=1000, price="97.50")
    assert order_guard(entry, ctx(bracket=(entry, child), still_to_send=1)) is ALLOW
    child = stop(qty=1000, price="97.49")
    assert order_guard(entry, ctx(bracket=(entry, child), still_to_send=1)).reason == \
        RefusalReason.RISK_CAP


def test_an_entry_is_a_day_order_and_gtc_is_only_for_protection():
    assert order_guard(buy(tif="GTC"), ctx()).reason == RefusalReason.ENTRY_NOT_DAY
    held = replace(ctx(position=Decimal(600)), implied_position=Decimal(600))
    assert order_guard(sell(tif="GTC"), held).reason == RefusalReason.TIF_NOT_ALLOWED
    assert order_guard(stop(tif="GTC", parent=0), held) is ALLOW  # a protective stop
    entry = buy()
    assert order_guard(stop(tif="GTC"), ctx(parent=entry, bracket=(entry,))) is ALLOW
    assert order_guard(buy(tif="IOC"), ctx()).reason == RefusalReason.TIF_NOT_ALLOWED
    for caps in STAGED:  # GTC stays refused everywhere else
        c = replace(ctx(caps, position=Decimal(1)), implied_position=Decimal(1),
                    contract=replace(FACTS, symbol=caps.symbol))
        assert order_guard(replace(sell(qty=1, tif="GTC"), symbol=caps.symbol), c).reason == \
            RefusalReason.TIF_NOT_ALLOWED, caps.name


def test_every_other_rule_still_binds_in_this_mode():
    assert order_guard(replace(buy(), account="DU9990002"), ctx()).reason == \
        RefusalReason.WRONG_ACCOUNT
    assert order_guard(replace(buy(), symbol="SPY"), ctx()).reason == RefusalReason.WRONG_SYMBOL
    assert order_guard(replace(buy(), con_id=1), ctx()).reason == RefusalReason.WRONG_CONTRACT_ID
    assert order_guard(replace(buy(), outside_rth=True), ctx()).reason == \
        RefusalReason.OUTSIDE_RTH_FLAG
    assert order_guard(replace(buy(), order_type="MKT", limit_price=None), ctx()).reason == \
        RefusalReason.MARKET_ORDER
    assert order_guard(sell(), ctx()).reason == RefusalReason.SHORT_SALE  # long only, never short
    disagree = replace(ctx(position=Decimal(600)), implied_position=Decimal(0))
    assert order_guard(sell(), disagree).reason == RefusalReason.POSITION_DISAGREEMENT
    late = replace(ctx(), now=NOW + timedelta(hours=7))
    assert order_guard(buy(), late).reason == RefusalReason.OUTSIDE_LIQUID_HOURS


# --- the sizing rule, the balance rule and the runaway stop --------------------------------------------
def test_the_sizing_rule_at_each_bound():
    def size(**kw):
        return PF.size_idea(RULES, **{"balance": MILLION, "entry": Decimal(100),
                                      "stop": Decimal(95), **kw})
    # risk: 2500 / 5.00 = 500 -> 492 (a multiple of 12, rounded down)
    units, bounds = size()
    assert units == 492 and bounds["risk"] == 492
    # notional: 100,000 / 100.00 = 1000 -> 996 when the risk allows it
    units, bounds = size(stop=Decimal("99.50"))
    assert units == 996 and min(bounds, key=bounds.get) == "idea_notional"
    # the contract: 200,000 - 150,000 held = 50,000 -> 492 at 100.00 (500 -> 492)
    units, _ = size(stop=Decimal("99.50"), contract_notional=Decimal(150000))
    assert units == 492
    # everything held: 1,000,000 - 999,000 -> 10 -> 0: refused
    units, _ = size(stop=Decimal("99.50"), gross_notional=Decimal(999000))
    assert units == 0
    # an addition: the idea's own risk and notional already used count
    units, bounds = size(stop=Decimal(99), idea_held=1000, idea_avg=Decimal(98))
    assert bounds["idea_notional"] == 0 and units == 0
    with pytest.raises(ValueError, match=PF.RISK_UNDEFINED):
        size(stop=Decimal(100))


def test_the_balance_rule():
    assert PF.balance_problem(RULES, MILLION, MILLION) is None
    assert PF.balance_problem(RULES, None, MILLION).startswith(PF.BALANCE_UNKNOWN)
    assert PF.balance_problem(RULES, MILLION, None).startswith(PF.BALANCE_UNKNOWN)
    assert PF.balance_problem(RULES, Decimal(1100001), MILLION).startswith(
        PF.BALANCE_OUT_OF_TOLERANCE)


def test_the_runaway_stop_at_its_bounds():
    now = NOW
    minute = [(now - timedelta(seconds=s)).isoformat() for s in range(19)]  # 19 in the minute
    assert PF.runaway_problem(RULES, minute, now) is None  # the 20th passes
    assert PF.runaway_problem(RULES, [*minute, now.isoformat()], now).startswith(PF.RUNAWAY)
    old = [(now - timedelta(seconds=61 + s)).isoformat() for s in range(199)]
    assert PF.runaway_problem(RULES, old, now) is None  # the 200th of the day passes
    assert PF.runaway_problem(RULES, [*old, (now - timedelta(hours=2)).isoformat()],
                              now).startswith(PF.RUNAWAY)
    day_old = [(now - timedelta(days=1, seconds=1)).isoformat() for _ in range(500)]
    assert PF.runaway_problem(RULES, day_old, now) is None
    assert PF.runaway_problem(RULES, ["not a time"] * 20, now).startswith(PF.RUNAWAY)


# --- point 4: the campaign journal ------------------------------------------------------------------
def _journal(tmp_path):
    PF.init_portfolio_journal(tmp_path, PF1, MASKED, MILLION)
    j = PF.PortfolioJournal(tmp_path, PF1, MASKED)
    j.open()
    return j


def test_the_campaign_journal_survives_restarts_with_every_record(tmp_path):
    j = _journal(tmp_path)
    assert j.confirm_contract(symbol="TLT", sec_type="STK", currency="USD",
                              primary_exchange="NASDAQ", con_id=CON,
                              min_tick=Decimal("0.01")) == "RECORDED"
    j.record(order_id=101, order_ref="paper-portfolio-1:TB-1", kind="PARENT", action="BUY",
             quantity=Decimal(948), order_type="LMT", limit_price=Decimal("88.12"),
             stop_price=None, parent_id=0)
    assert j.record_fill(exec_id="e1", order_id=101, con_id=CON, side="BUY",
                         shares=Decimal(948), time="20261111 10:00:01 US/Eastern")
    assert not j.record_fill(exec_id="e1", order_id=101, con_id=CON, side="BUY",
                             shares=Decimal(948), time="")  # once per execution
    j.record_start(positions={CON: Decimal(948)}, implied={CON: Decimal(948)},
                   balance_result="WITHIN_TOLERANCE")
    j.close()
    again = PF.PortfolioJournal(tmp_path, PF1, MASKED)  # the next day's session
    again.open()
    assert again.used == 1 and again.campaign_balance == MILLION
    assert again.confirmed_con_ids() == {CON} and len(again.fills) == 1
    assert len(again.starts) == 1 and again.max_order_id == 101
    assert again.confirm_contract(symbol="TLT", sec_type="STK", currency="USD",
                                  primary_exchange="NASDAQ", con_id=CON,
                                  min_tick=Decimal("0.01")) == "CONFIRMED"
    with pytest.raises(PF.ContractChanged):
        again.confirm_contract(symbol="TLT", sec_type="STK", currency="USD",
                               primary_exchange="NASDAQ", con_id=CON + 1,
                               min_tick=Decimal("0.01"))
    again.close()


@pytest.mark.parametrize("damage", ["edit_fill", "drop_last", "second_contract", "repeat_fill"])
def test_the_campaign_journal_s_integrity_is_checked_at_each_start(tmp_path, damage):
    j = _journal(tmp_path)
    j.confirm_contract(symbol="TLT", sec_type="STK", currency="USD", primary_exchange="NASDAQ",
                       con_id=CON, min_tick=Decimal("0.01"))
    j.record_fill(exec_id="e1", order_id=1, con_id=CON, side="BUY", shares=Decimal(12), time="")
    if damage in ("second_contract", "repeat_fill"):  # a well-chained line that breaks a rule
        body = ({"type": "contract", "symbol": "TLT", "sec_type": "STK", "currency": "USD",
                 "primary_exchange": "NASDAQ", "con_id": CON + 1, "min_tick": "0.01",
                 "at": "x"} if damage == "second_contract" else
                {"type": "fill", "exec_id": "e1", "order_id": 1, "con_id": CON, "side": "BUY",
                 "shares": "12", "time": "", "at": "x"})
        j._append(body)
    j.close()
    path, _ = journal_paths(tmp_path, PF1.name)
    lines = path.read_text().splitlines()
    if damage == "edit_fill":
        rec = json.loads(lines[2])
        rec["shares"] = "1200"
        lines[2] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        path.write_text("\n".join(lines) + "\n")
    elif damage == "drop_last":
        path.write_text("\n".join(lines[:-1]) + "\n")
    again = PF.PortfolioJournal(tmp_path, PF1, MASKED)
    with pytest.raises(CounterCorrupt):
        again.open()


def test_the_campaign_journal_needs_its_header_s_balance(tmp_path):
    with pytest.raises(PF.CounterError):
        PF.init_portfolio_journal(tmp_path, PF1, MASKED, Decimal(0))
    with pytest.raises(PF.CounterError):
        PF.init_portfolio_journal(tmp_path, C.PAPER_RUNTIME_1, MASKED, MILLION)
    init_journal(tmp_path, PF1, MASKED)  # a plain header (no campaign balance)
    with pytest.raises(CounterCorrupt):
        PF.PortfolioJournal(tmp_path, PF1, MASKED).open()


@pytest.mark.parametrize("balance", ["0", "-1", "NaN", "one million"])
def test_a_header_without_a_positive_campaign_balance_is_refused(tmp_path, balance):
    from tradingbot.ibkr_orders.counter import GENESIS, _canonical, _seal, _write_head
    path, head = journal_paths(tmp_path, PF1.name)
    path.parent.mkdir(mode=0o700)
    header = _seal({"seq": 0, "type": "header", "version": 2, "experiment": PF1.name,
                    "account_masked": MASKED, "created_at": "2026-12-02T00:00:00+00:00",
                    "caps_digest": caps_digest(PF1), "campaign_balance": balance,
                    "balance_currency": "USD", "prev": GENESIS})
    path.write_bytes(_canonical(header) + b"\n")
    _write_head(head, 0, header["hash"])
    with pytest.raises(CounterCorrupt, match="campaign balance"):
        PF.PortfolioJournal(tmp_path, PF1, MASKED).open()


def test_a_campaign_journal_is_created_once(tmp_path):
    PF.init_portfolio_journal(tmp_path, PF1, MASKED, MILLION)
    with pytest.raises(JournalExists):
        PF.init_portfolio_journal(tmp_path, PF1, MASKED, MILLION)
