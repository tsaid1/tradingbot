"""paper-portfolio-1 (DECIDED 80), SDK-free: the portfolio binding's own rules on a stub session (no
SDK, no socket): the runaway stop HALTS and nothing more is sent; one opening per journal is gone in
this mode only; an opening carries exactly the size the sizer decided; an own order the broker did
not list protects nothing; the binding serves its one experiment; every other mode refuses it.
Invented data only."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tradingbot.execution.broker import (
    BrokerError,
    ContractRef,
    OrderIntent,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.guard import ProposedOrder
from tradingbot.ibkr_orders.portfolio_binding import (
    NOT_LISTED,
    SIZE_NOT_DECIDED,
    PortfolioPaperBroker,
)
from tradingbot.ibkr_orders.records import OrderSnapshot
from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
from tradingbot.models import AssetClass
from tradingbot.runtime import paper as P

CON = 15547841


class _Contract:
    con_id, symbol, sec_type, currency, exchange = CON, "TLT", "STK", "USD", "SMART"
    primary_exchange, min_tick, local_symbol = "NASDAQ", 0.01, "TLT"


class StubSession:
    """Only what the binding reads; it can place nothing (``place`` records and refuses)."""

    def __init__(self, caps=C.PAPER_PORTFOLIO_1, entries=()):
        self.caps = caps
        self.index = None
        self.contract = _Contract()
        self.account_id = "DU9990001"
        self.entries = list(entries)
        self.placed: list = []
        self.pre_send_check = None
        self.submissions_used = len(self.entries)
        self.connection_problem = None

    def order_ids(self):
        return {}

    def sent_and_echo(self, order_id):
        return None, None, False

    def exit_state(self, order_id):
        return None, Decimal(0), None

    def journal_entries(self):
        return tuple(self.entries)

    def journal_fills(self):
        return 0

    def campaign(self):
        return {"campaign_balance": Decimal(1000000)}

    def place(self, specs):
        self.placed.append(specs)
        raise AssertionError("the stub never places")


def _broker(tmp_path, session=None) -> PortfolioPaperBroker:
    return PortfolioPaperBroker(session or StubSession(), sent_record=tmp_path / "sent.json",
                                halt_file=tmp_path / "PAPER_HALT")


def _proposed(action="BUY", kind="PARENT") -> ProposedOrder:
    return ProposedOrder(order_id=200, order_ref="TB-z", account="DU9990001", con_id=CON,
                         symbol="TLT", sec_type="STK", currency="USD", action=action,
                         quantity=Decimal(12), order_type="LMT", limit_price=Decimal("88.12"),
                         stop_price=None, tif="DAY", outside_rth=False)


def test_the_binding_serves_the_portfolio_experiment_only(tmp_path):
    with pytest.raises(BrokerError, match="paper-portfolio-1"):
        _broker(tmp_path, StubSession(caps=C.PAPER_RUNTIME_1))
    b = _broker(tmp_path)
    assert b.experiment is C.PAPER_PORTFOLIO_1 and b.portfolio_rules is C.PAPER_PORTFOLIO_1.portfolio
    assert not b.supports_price_conditions() and b.environment().value == "PAPER"


def test_one_opening_per_journal_is_gone_in_this_mode_only(tmp_path):
    opening = {"order_id": 100, "order_ref": "paper-portfolio-1:TB-a", "action": "BUY",
               "kind": "PARENT", "at": (datetime.now(UTC) - timedelta(hours=3)).isoformat()}
    b = _broker(tmp_path, StubSession(entries=[opening]))
    assert b._opening() is None
    assert b._pre_send(_proposed(), "PARENT") is None  # a second opening may leave
    # paper-runtime-1 keeps the rule (its own tests: tests/test_r2p_one_opening.py)
    assert IndexExitPaperBroker._opening is not PortfolioPaperBroker._opening


def test_the_runaway_stop_halts_and_nothing_more_is_sent(tmp_path):
    now = datetime.now(UTC)
    recent = [{"order_id": n, "action": "SELL", "kind": "MODIFY",
               "at": (now - timedelta(seconds=1)).isoformat()} for n in range(20)]
    b = _broker(tmp_path, StubSession(entries=recent))
    text = b._pre_send(_proposed("SELL", "MODIFY"), "MODIFY")
    assert text.startswith("PAPER_HALT: PORTFOLIO_RUNAWAY_HALT")
    assert b.halted() is not None and (tmp_path / "PAPER_HALT").exists()
    # from now on every frame is refused, and every placement, amendment and cancel
    assert b._pre_send(_proposed(), "PARENT").startswith("PAPER_HALT")
    with pytest.raises(BrokerError, match="PAPER_HALT"):
        b.cancel("TB-a.STP")
    # a new process stays halted (the marker)
    again = _broker(tmp_path, StubSession())
    assert again.halted() is not None


def test_below_the_runaway_rate_nothing_is_halted(tmp_path):
    now = datetime.now(UTC)
    recent = [{"order_id": n, "action": "SELL", "kind": "MODIFY",
               "at": (now - timedelta(seconds=1)).isoformat()} for n in range(19)]
    b = _broker(tmp_path, StubSession(entries=recent))
    assert b._pre_send(_proposed("SELL", "MODIFY"), "MODIFY") is None
    assert b.halted() is None


def _intent(ref="TB-new", qty=948) -> OrderIntent:
    tlt = ContractRef(symbol="TLT", asset_class=AssetClass.ETF, sec_type="STK", exchange="SMART",
                      currency="USD", con_id=CON)
    return OrderIntent(order_ref=ref, contract=tlt, side=OrderSide.BUY, quantity=qty,
                       order_type=OrderType.LMT, limit_price=Decimal("88.12"),
                       tif=TimeInForce.DAY)


def test_an_opening_whose_size_the_sizer_did_not_decide_is_refused(tmp_path):
    s = StubSession()
    b = _broker(tmp_path, s)
    with pytest.raises(BrokerError, match=SIZE_NOT_DECIDED):
        b.submit(_intent())
    b.record_size("TB-new", 936, {})
    with pytest.raises(BrokerError, match=SIZE_NOT_DECIDED):
        b.submit(_intent(qty=948))  # another size than decided
    assert s.placed == []  # nothing reached the session


def test_while_protection_is_unconfirmed_no_opening_and_no_addition_leaves(tmp_path):
    """THE HALT OF NEW EXPOSURE (DECIDED 89, point 4) at the binding: the runtime's check is asked
    afresh before every BUY, and every BUY frame that is not an amendment is refused while it is
    set; a sale (an exit, a protective order) and an amendment still pass. It lifts with the
    check."""
    s = StubSession()
    b = _broker(tmp_path, s)
    answers = ["PORTFOLIO_PROTECTION_UNCONFIRMED: idea A holds 948: missing its stop"]
    b.exposure_check = lambda: answers[-1]
    b.record_size("TB-new", 948, {})
    with pytest.raises(BrokerError, match="PORTFOLIO_PROTECTION_UNCONFIRMED.*nothing was sent"):
        b.submit(_intent())
    assert s.placed == [] and b.exposure_halt == answers[-1]
    assert b._pre_send(_proposed(), "PARENT") == answers[-1]  # an opening's frame
    assert b._pre_send(_proposed(), "SINGLE") == answers[-1]  # an addition's frame
    assert b._pre_send(_proposed("SELL", "SINGLE"), "SINGLE") is None  # an exit
    assert b._pre_send(_proposed("SELL", "CHILD"), "CHILD") is None  # a protective order
    assert b._pre_send(_proposed("SELL", "MODIFY"), "MODIFY") is None  # a stop's amendment
    answers.append(None)  # the broker lists the protection again
    with pytest.raises(BrokerError, match="ENTRY_SEND_DEADLINE"):
        b.submit(_intent())  # asked afresh: past the halt, on to the parent's own rules
    assert b.exposure_halt is None and b._pre_send(_proposed(), "PARENT") is None
    assert s.placed == []


def _snap(reason: str, status=OrderStatus.SUBMITTED) -> OrderSnapshot:
    return OrderSnapshot(order_id=101, client_id=7, perm_id=1, order_ref="TB-a.STP",
                         experiment=True, parent_id=100, parent_ref="TB-a", con_id=CON,
                         symbol="TLT", sec_type="STK", currency="USD", action="SELL",
                         total_quantity=Decimal(948), order_type="STP", limit_price=None,
                         stop_price=Decimal("86.40"), tif="GTC", status=status, raw_status="",
                         filled=Decimal(0), remaining=Decimal(948), avg_fill_price=None,
                         reason=reason, updated_at=datetime.now(UTC), own=True)


@pytest.mark.parametrize("reason", sorted(NOT_LISTED))
def test_an_own_order_the_broker_did_not_list_protects_nothing(tmp_path, reason):
    b = _broker(tmp_path)
    shown = b._order(_snap(reason))
    assert shown.status == OrderStatus.UNKNOWN and not shown.working
    assert b._order(_snap("")).status == OrderStatus.SUBMITTED  # listed: as the broker says


def test_every_other_mode_refuses_the_portfolio_binding(tmp_path):
    b = _broker(tmp_path)
    for mode in ("mock", "shadow"):
        assert P.order_capable_problem(mode, b)
    assert P.order_capable_problem("paper", b) is None


def test_the_runtime_picks_the_mapping_and_the_exit_mode_by_the_binding_s_experiment(tmp_path):
    b = _broker(tmp_path)
    m = P.load_mapping(P.PORTFOLIO_MAPPING_FILE, b)
    assert m.paper_experiment == "paper-portfolio-1" and list(m.entries) == ["TLT"]
    with pytest.raises(Exception, match="not the committed paper mapping of paper-portfolio-1"):
        P.load_mapping(P.MAPPING_FILE, b)
    assert P.execution_overrides(b)["protective_tif"] == TimeInForce.GTC
    assert P.EXECUTION_OVERRIDES["protective_tif"] == TimeInForce.DAY  # paper-runtime-1 as is
    assert P.anchor_limits(m) == {"signal": 90.0, "quote": 3.0}


def test_the_binding_resolves_its_routes_only(tmp_path):
    from tradingbot.models import Instrument
    b = _broker(tmp_path)
    tlt = b.resolve(Instrument(asset_class=AssetClass.ETF, symbol="TLT", exchange="SMART"))
    assert tlt.con_id == CON and tlt.symbol == "TLT"
    for symbol, kind in (("SPY", AssetClass.ETF), ("SPX", AssetClass.INDEX)):
        with pytest.raises(BrokerError, match="no route"):
            b.resolve(Instrument(asset_class=kind, symbol=symbol, exchange="SMART"))
    with pytest.raises(BrokerError):
        b.reference_quote(tlt)
    with pytest.raises(BrokerError):
        b.modify_condition("TB-a.STP", trigger_price=Decimal(1))


def test_the_build_record_of_the_portfolio_lives_in_its_own_evidence_directory():
    from pathlib import Path
    from types import SimpleNamespace
    cfg = SimpleNamespace(state_dir=Path("/state"), experiment=C.PAPER_PORTFOLIO_1)
    assert P.build_record_path(cfg, "abc") == Path(
        "/state/ibkr_paper_orders/paper-portfolio-1.evidence/build-abc.json")
    cfg = SimpleNamespace(state_dir=Path("/state"), experiment=C.PAPER_TEST_3)  # never serves
    assert P.build_record_path(cfg, "abc").parent.name == "paper-runtime-1.evidence"


def test_every_lock_of_paper_mode_still_binds_the_portfolio_binding(tmp_path):
    from tradingbot.runtime.sources import ReplayFileSource
    b = _broker(tmp_path)
    replay = object.__new__(ReplayFileSource)  # the type is what is checked
    assert P.service_problem(broker=b, source=replay, allow_what_if_mapping=False,
                             allow_candidate_lexicon=False) is None
    assert "what-if" in P.service_problem(broker=b, source=replay, allow_what_if_mapping=True,
                                          allow_candidate_lexicon=False)
    assert "candidate" in P.service_problem(broker=b, source=replay, allow_what_if_mapping=False,
                                            allow_candidate_lexicon=True)
    assert "replay file" in P.service_problem(broker=b, source=object(),
                                              allow_what_if_mapping=False,
                                              allow_candidate_lexicon=False)
    b.environment = lambda: "LIVE"  # a binding that would not declare PAPER
    assert "paper binding only" in P.service_problem(broker=b, source=replay,
                                                     allow_what_if_mapping=False,
                                                     allow_candidate_lexicon=False)
