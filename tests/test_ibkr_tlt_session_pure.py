"""The repeatable TLT session type, SDK-free: its caps (code constants), one session per day with
its own journal named by its date, the fixed probe menu and the plan rules, every guard rule for
the type (allowed and refused), the plan sealed into the journal, the init script. The three
staged experiments unchanged (their caps digests as on main ``c8df521``). Runs with and without
the SDK. Invented data only."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from test_ibkr_paper_orders_pure import CON, FACTS, PAPER, _load_script, order, refused, write_cfg

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import (
    CounterCorrupt,
    CounterError,
    JournalExists,
    SubmissionCounter,
    caps_digest,
    init_journal,
    journal_paths,
)
from tradingbot.ibkr_orders.guard import (
    ALLOW,
    GuardContext,
    RefusalReason,
    WorkingOrder,
    order_guard,
)

T = C.PAPER_TLT_SESSION
D = Decimal
DAY = date(2026, 11, 11)
# 2026-11-11, New York (EST, UTC-5): 12:00, 14:59:59, 15:00:00
NOON = datetime(2026, 11, 11, 17, 0, tzinfo=UTC)
LAST_SECOND = datetime(2026, 11, 11, 19, 59, 59, tzinfo=UTC)
THREE_PM = datetime(2026, 11, 11, 20, 0, tzinfo=UTC)
# main c8df521: the three staged experiments' caps digests (unchanged by this change)
MAIN_DIGESTS = {
    "paper-test-1": "c370100803105911413057cabacd85a0f708f9aeb18227a810a04b7977d7ebcb",
    "paper-test-2": "5cf770d0316385f5a04ab6c4623402ba6f2868b2e9b8d1e7e9c7a14bc721f849",
    "paper-test-3": "45debb2ef054d0e6b7d6924b728f4c86c2bbc5948eb7b5e03edf99c1776fc2d4",
}


# --- the caps -----------------------------------------------------------------------------------
def test_the_session_type_caps_are_the_owners_b2_limits():
    assert C.EXPERIMENTS["paper-tlt-session"] is T
    assert (T.symbol, T.sec_type, T.currency, T.primary_exchange) == ("TLT", "STK", "USD",
                                                                      "NASDAQ")
    assert (T.max_order_quantity, T.max_net_position) == (1, 1) and T.long_only
    assert T.max_order_notional == D(150)
    assert T.order_types == {"LMT", "STP"} and T.tifs == {"DAY"} and not T.outside_rth_allowed
    assert T.max_submissions == 12
    assert T.daily and T.latest_buy_new_york == (15, 0)
    assert T.index_condition is None and T.oca_type == 0 and T.market_quote_max_age_seconds == 0
    # the registry: additive, at the end
    assert list(C.EXPERIMENTS)[-1] == "paper-tlt-session"


@pytest.mark.parametrize("name", sorted(MAIN_DIGESTS))
def test_the_three_experiments_caps_and_digests_are_unchanged(name):
    caps = C.EXPERIMENTS[name]
    assert caps.daily is False and caps.latest_buy_new_york is None
    assert caps_digest(caps) == MAIN_DIGESTS[name]


def test_the_new_fields_enter_a_digest_only_away_from_their_default():
    p1 = C.PAPER_TEST_1
    assert caps_digest(replace(p1, daily=False, latest_buy_new_york=None)) == \
        MAIN_DIGESTS["paper-test-1"]
    assert caps_digest(replace(p1, daily=True)) != MAIN_DIGESTS["paper-test-1"]
    assert caps_digest(replace(p1, latest_buy_new_york=(15, 0))) != MAIN_DIGESTS["paper-test-1"]


def test_a_day_of_the_type_is_its_own_experiment_named_by_its_date():
    d = C.daily_caps(T, DAY)
    assert d.name == "paper-tlt-session-20261111" and d.ref_prefix == "paper-tlt-session-20261111:"
    assert d.daily is False and replace(d, name=T.name, daily=True) == T
    other = C.daily_caps(T, DAY + timedelta(days=1))
    assert other.name == "paper-tlt-session-20261112"
    assert caps_digest(d) != caps_digest(other) != caps_digest(T)
    for bad in (C.PAPER_TEST_1, d, replace(T, name="x")):  # not a daily type of the registry
        with pytest.raises(ValueError):
            C.daily_caps(bad, DAY)
    with pytest.raises(TypeError):
        C.daily_caps(T, NOON)


# --- the menu and the plan ----------------------------------------------------------------------
def test_the_menu_is_fixed_and_its_counts_are_the_brief_s():
    assert list(TP.PROBES) == [f"P{n}" for n in range(1, 10)]
    assert {k: p.worst_case for k, p in TP.PROBES.items()} == {
        "P1": 2, "P2": 1, "P3": 1, "P4": 0, "P5": 3, "P6": 0, "P7": 5, "P8": 0, "P9": 1}
    assert {k for k, p in TP.PROBES.items() if p.owner_hands} == {"P2", "P6"}
    assert {k for k, p in TP.PROBES.items() if p.order_capable} == {"P1", "P2", "P3", "P5",
                                                                    "P7", "P9"}
    assert TP.PROBES["P8"].inside == "P7"
    with pytest.raises(TypeError):
        TP.PROBES["P10"] = TP.PROBES["P1"]  # type: ignore[index]
    assert TP.STEPS == ("session-refusal", "session-lookups", *TP.PROBES)
    assert (TP.LATEST_START_NEW_YORK, TP.FLAT_BY_NEW_YORK) == ((15, 0), (15, 45))
    assert TP.MAX_HOLD_SECONDS == 300 and TP.P4_SECOND_READ_AFTER_SECONDS == 3600


@pytest.mark.parametrize("plan", [("P1", "P3", "P5", "P4"), ("P7", "P8", "P2", "P6", "P4"),
                                  ("P9",), ("P7", "P8", "P9", "P2", "P6", "P4"),
                                  ("P1", "P3", "P5", "P2", "P9", "P6", "P4")])
def test_valid_plans(plan):
    assert TP.validate_plan(plan) == plan
    assert TP.parse_probes(",".join(plan)) == plan
    assert TP.worst_case(plan) <= 12


@pytest.mark.parametrize(("plan", "needle"), [
    ((), "at least one"), (("P1", "P1"), "more than once"), (("P10",), "fixed menu"),
    (("p1",), "fixed menu"), (("P8",), "inside P7"), (("P8", "P7"), "inside P7"),
    (("P7", "P1", "P8"), "inside P7"), (("P4", "P1"), "last"),
    # 13 worst case: the full menu does not fit one session
    (("P1", "P2", "P3", "P5", "P6", "P7", "P8", "P9", "P4"), "more than the session's 12"),
    (("P7", "P8", "P5", "P1", "P2", "P3", "P9"), "more than the session's 12"),
])
def test_plans_refused(plan, needle):
    with pytest.raises(TP.PlanRefused, match=needle):
        TP.validate_plan(plan)


def test_a_plan_of_exactly_12_is_allowed_and_one_more_is_not():
    twelve = ("P7", "P8", "P5", "P1", "P2", "P9", "P6", "P4")
    assert TP.worst_case(twelve) == 12 and TP.validate_plan(twelve)
    with pytest.raises(TP.PlanRefused):
        TP.validate_plan(("P7", "P8", "P5", "P1", "P2", "P9", "P3", "P4"))  # 13


@pytest.mark.parametrize("text", ["", " ", "2026-1-11", "11/11/2026", "2026-02-30", None])
def test_a_session_date_is_a_real_iso_date(text):
    with pytest.raises(TP.PlanRefused):
        TP.parse_session_date(text)
    assert TP.parse_session_date("2026-11-11") == DAY


def test_the_plan_header_names_the_date_the_probes_and_the_worst_case():
    h = TP.plan_header(DAY, ("P1", "P3", "P5", "P4"))
    assert h == {"session_type": "paper-tlt-session", "session_date": "2026-11-11",
                 "probes": ["P1", "P3", "P5", "P4"], "worst_case_submissions": 6,
                 "max_submissions": 12}
    with pytest.raises(TP.PlanRefused):
        TP.plan_header(DAY, ("P4", "P1"))


# --- the guard for the type: every rule, allowed and refused -----------------------------------
def tctx(**over) -> GuardContext:
    base = {"caps": C.daily_caps(T, DAY), "submissions_used": 0, "contract": FACTS,
            "expected_account": PAPER, "position": D(0), "working": (), "now": NOON}
    base.update(over)
    base.setdefault("implied_position", base["position"])
    base.setdefault("broker_submissions", 0)
    return GuardContext(**base)


def test_a_conforming_buy_and_its_stop_are_allowed():
    assert order_guard(order(), tctx()) is ALLOW
    buy = order()
    stop = order(order_id=101, action="SELL", order_type="STP", limit_price=None,
                 stop_price=D("87.12"), parent_id=100)
    assert order_guard(stop, tctx(parent=buy)) is ALLOW


def test_the_12th_submission_is_allowed_and_the_13th_refused():
    assert order_guard(order(), tctx(submissions_used=11)) is ALLOW
    assert refused(order(), tctx(submissions_used=12)) == RefusalReason.EXPERIMENT_FINISHED
    assert refused(order(), tctx(submissions_used=11, still_to_send=1)) == \
        RefusalReason.SUBMISSION_CAP


@pytest.mark.parametrize(("o", "c", "reason"), [
    ({"quantity": D(2)}, {}, RefusalReason.ORDER_QUANTITY_CAP),
    ({"limit_price": D("150.01")}, {}, RefusalReason.NOTIONAL_CAP),
    ({"order_type": "MKT", "limit_price": None}, {}, RefusalReason.MARKET_ORDER),
    ({"order_type": "STP LMT"}, {}, RefusalReason.ORDER_TYPE_NOT_ALLOWED),
    ({"tif": "GTC"}, {}, RefusalReason.TIF_NOT_ALLOWED),
    ({"outside_rth": True}, {}, RefusalReason.OUTSIDE_RTH_FLAG),
    ({"symbol": "SPY"}, {}, RefusalReason.WRONG_SYMBOL),
    ({"con_id": CON + 1}, {}, RefusalReason.WRONG_CONTRACT_ID),
    ({"account": "DU9990002"}, {}, RefusalReason.WRONG_ACCOUNT),
    ({"order_type": "STP", "limit_price": None, "stop_price": D("88.12")}, {},
     RefusalReason.BUY_NOT_LIMIT),
    ({"limit_price": D("88.123")}, {}, RefusalReason.OFF_TICK_PRICE),
    ({}, {"position": D(1)}, RefusalReason.POSITION_CAP),
    ({}, {"working": (WorkingOrder(order_id=7, con_id=CON, action="BUY",
                                    remaining=D(1)),)}, RefusalReason.POSITION_CAP),
    ({"action": "SELL"}, {}, RefusalReason.SHORT_SALE),
    ({"action": "SELL", "order_type": "STP", "limit_price": None, "stop_price": D("87")}, {},
     RefusalReason.STOP_NOT_PROTECTIVE),
    ({}, {"position": D(0), "implied_position": D(1)}, RefusalReason.POSITION_DISAGREEMENT),
    ({}, {"position": D(-1)}, RefusalReason.SHORT_POSITION_PRESENT),
    ({}, {"now": datetime(2026, 11, 11, 22, 0, tzinfo=UTC)}, RefusalReason.OUTSIDE_LIQUID_HOURS),
])
def test_each_cap_of_the_type_refuses(o, c, reason):
    assert refused(order(**o), tctx(**c)) == reason


def test_a_sell_beside_a_working_stop_is_refused_and_alone_is_allowed():
    sell = order(order_id=102, action="SELL", limit_price=D("88.10"))
    stop = WorkingOrder(order_id=101, con_id=CON, action="SELL", remaining=D(1), parent_id=100)
    assert refused(sell, tctx(position=D(1), working=(stop,))) == \
        RefusalReason.SELL_EXCEEDS_POSITION
    assert order_guard(sell, tctx(position=D(1))) is ALLOW


def test_a_condition_is_refused_for_the_type():
    from tradingbot.ibkr_orders.conditions import OrderCondition
    c = OrderCondition(kind=1, con_id=416904, exchange="CBOE", is_more=False,
                       price=D("6000"), trigger_method=2)
    assert refused(order(conditions=(c,)), tctx()) == RefusalReason.CONDITION_NOT_ALLOWED


# the guard's ONE new rule: no BUY at or after 15:00 New York (the type only)
def test_no_buy_at_or_after_15_00_new_york():
    assert order_guard(order(), tctx(now=LAST_SECOND)) is ALLOW
    assert refused(order(), tctx(now=THREE_PM)) == RefusalReason.BUY_AFTER_LATEST_TIME
    # an amendment of a BUY too
    assert refused(order(limit_price=D("88.11")), tctx(now=THREE_PM, original=order())) == \
        RefusalReason.BUY_AFTER_LATEST_TIME
    # a SELL (a close, a stop) is never refused for the time
    sell = order(order_id=102, action="SELL", limit_price=D("88.10"))
    assert order_guard(sell, tctx(now=THREE_PM, position=D(1))) is ALLOW
    # in summer time (EDT, UTC-4) 15:00 New York is 19:00 UTC
    summer = date(2026, 7, 1)
    facts = replace(FACTS, liquid_hours="20260701:0930-20260701:1600")
    c = tctx(caps=C.daily_caps(T, summer), contract=facts,
             now=datetime(2026, 7, 1, 19, 0, tzinfo=UTC))
    assert refused(order(), c) == RefusalReason.BUY_AFTER_LATEST_TIME
    assert order_guard(order(), replace(c, now=datetime(2026, 7, 1, 18, 59, tzinfo=UTC))) is ALLOW


@pytest.mark.parametrize("name", ["paper-test-1", "paper-test-2"])
def test_the_experiments_have_no_time_rule_on_a_buy(name):
    from test_ibkr_paper_orders_pure import ctx
    assert order_guard(order(), ctx(caps=C.EXPERIMENTS[name],
                                    now=datetime(2026, 11, 11, 20, 30, tzinfo=UTC))) is ALLOW


# --- one journal per session, its plan sealed into the header ----------------------------------
def test_each_day_has_its_own_journal_with_its_plan_and_a_second_is_refused(tmp_path):
    d = C.daily_caps(T, DAY)
    header = TP.plan_header(DAY, ("P1", "P3"))
    path = init_journal(tmp_path, d, "DU…01", plan=header)
    assert path.name == "paper-tlt-session-20261111.submissions"
    first = json.loads(path.read_text().splitlines()[0])
    assert first["plan"] == header and first["experiment"] == d.name
    with pytest.raises(JournalExists):  # one session per trading day
        init_journal(tmp_path, d, "DU…01", plan=TP.plan_header(DAY, ("P9",)))
    c = SubmissionCounter(tmp_path, d, "DU…01")
    c.open()
    try:
        assert c.plan == header and c.used == 0 and c.max_submissions == 12
    finally:
        c.close()
    # yesterday's journal is never today's: another file, another header
    tomorrow = C.daily_caps(T, DAY + timedelta(days=1))
    with pytest.raises(CounterCorrupt):
        SubmissionCounter(tmp_path, tomorrow, "DU…01").open()


def test_a_journal_renamed_to_another_day_is_refused(tmp_path):
    d, other = C.daily_caps(T, DAY), C.daily_caps(T, DAY + timedelta(days=1))
    init_journal(tmp_path, d, "DU…01", plan=TP.plan_header(DAY, ("P1",)))
    (a, ah), (b, bh) = journal_paths(tmp_path, d.name), journal_paths(tmp_path, other.name)
    b.write_bytes(a.read_bytes())
    bh.write_bytes(ah.read_bytes())
    with pytest.raises(CounterCorrupt, match="header"):
        SubmissionCounter(tmp_path, other, "DU…01").open()


def test_an_edited_plan_breaks_the_chain(tmp_path):
    d = C.daily_caps(T, DAY)
    path = init_journal(tmp_path, d, "DU…01", plan=TP.plan_header(DAY, ("P1",)))
    lines = path.read_text().splitlines()
    rec = json.loads(lines[0])
    rec["plan"]["probes"] = ["P7"]
    path.write_text(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
    with pytest.raises(CounterCorrupt):
        SubmissionCounter(tmp_path, d, "DU…01").open()


def test_an_experiment_journal_header_is_exactly_as_before(tmp_path):
    path = init_journal(tmp_path, C.PAPER_TEST_1, "DU…01")
    head = json.loads(path.read_text().splitlines()[0])
    assert set(head) == {"seq", "type", "version", "experiment", "account_masked", "created_at",
                         "caps_digest", "prev", "hash"}
    with pytest.raises(CounterError):
        init_journal(tmp_path / "x", C.PAPER_TEST_2, "DU…01", plan={})


# --- the init script ---------------------------------------------------------------------------
@pytest.fixture
def offline(monkeypatch):
    import socket

    def no_network(*a, **k):
        raise AssertionError("the init script must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


def test_the_init_script_seals_a_session_plan_once(tmp_path, offline, capsys):
    script = _load_script("ibkr_paper_init_journal")
    cfg_path = write_cfg(tmp_path, orders="paper-tlt-session")
    today = TP.new_york_date(datetime.now(UTC))
    day = today.isoformat()
    assert script.main(["--config", str(cfg_path)]) == 2  # a session needs its plan
    assert script.main(["--config", str(cfg_path), "--session-date", day]) == 2
    assert script.main(["--config", str(cfg_path), "--session-date", day,
                        "--probes", "P1,P1"]) == 2
    yesterday = (today - timedelta(days=1)).isoformat()
    assert script.main(["--config", str(cfg_path), "--session-date", yesterday,
                        "--probes", "P1"]) == 2
    capsys.readouterr()
    assert script.main(["--config", str(cfg_path), "--session-date", day,
                        "--probes", "P1,P3,P5,P4"]) == 0
    out = capsys.readouterr().out
    assert "P1,P3,P5,P4" in out and "worst case 6 of 12" in out and PAPER not in out
    # a second session on the same date: refused, whatever its plan
    assert script.main(["--config", str(cfg_path), "--session-date", day, "--probes", "P9"]) == 1
    cfg = load_order_config(cfg_path)
    c = SubmissionCounter(cfg.state_dir, C.daily_caps(T, today), cfg.connection.masked_account())
    c.open()
    try:
        assert c.plan["probes"] == ["P1", "P3", "P5", "P4"] and c.used == 0
    finally:
        c.close()


def test_the_init_script_refuses_a_plan_for_an_experiment(tmp_path, offline):
    script = _load_script("ibkr_paper_init_journal")
    cfg_path = write_cfg(tmp_path)
    assert script.main(["--config", str(cfg_path), "--probes", "P1"]) == 2
    assert script.main(["--config", str(cfg_path), "--session-date", "2026-11-11"]) == 2
    assert script.main(["--config", str(cfg_path)]) == 0  # unchanged for an experiment
