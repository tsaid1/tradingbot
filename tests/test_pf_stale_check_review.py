"""paper-portfolio-1: the stale check before a stop's cancel against the review's section 5 (PF4)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The independent review of 946074b, section 5, point by point (the others are proved in
# tests/test_pf_stale_before_stop_cancel.py, tests/test_pf_close_limit_handover.py and
# tests/test_pf_close_proofs.py; the hand-back cites each): the age is the read's own observation age
# of BOTH sides; an unreadable age refuses; never applied to securing a sibling after the other exit
# filled, to the narrow retry, or to a cancel for an idea already flat (no check of the exit keeps a
# stop working for shares already sold). Tests' timings; invented data only.
from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import close_cycle, events, held, idea_of, protective
from test_pf_stale_before_stop_cancel import _invented_ages

from tradingbot.execution.broker import BrokerQuote, ContractRef, QuoteQuality
from tradingbot.execution.shadow_quotes import map_snapshot
from tradingbot.ibkr.models import QuoteSnapshot
from tradingbot.ibkr_orders import portfolio_binding as PB
from tradingbot.ibkr_orders import runtime_binding as RB
from tradingbot.models import AssetClass
from tradingbot.runtime import portfolio as RP

TLT = ContractRef(symbol="TLT", asset_class=AssetClass.ETF, sec_type="STK", exchange="SMART",
                  currency="USD", con_id=15547841)
AT = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


def _snap(bid_age: float | None, ask_age: float | None) -> QuoteSnapshot:
    observed = 1000.0
    return QuoteSnapshot(
        con_id=TLT.con_id, symbol="TLT", bid=88.10, bid_size=None, ask=88.12, ask_size=None,
        last=None, last_size=None, market_data_type=1, market_data_type_name="REALTIME",
        requested_market_data_type=1, received_at=AT.isoformat(), last_trade_time=None,
        quality=QuoteQuality.LIVE, flags=(), route="held_stream",
        bid_at_monotonic=None if bid_age is None else observed - bid_age,
        ask_at_monotonic=None if ask_age is None else observed - ask_age,
        bid_price_change_monotonic=observed - 1, ask_price_change_monotonic=observed - 1,
        bid_tick_class="LIVE", ask_tick_class="LIVE", quality_reason="",
        observed_at_monotonic=observed)


@pytest.mark.parametrize(("bid_age", "ask_age", "stale"), [
    (0.4, 0.4, False), (6.0, 0.4, True), (0.4, 6.0, True), (4.0, 0.4, False)])
def test_the_age_is_the_older_side_s_own_observation_age(bid_age, ask_age, stale):
    # The strict quote is dated by its OLDER side's own observation age (the adapter's monotonic
    # stamps), never by the read's time: received_at = the read's anchor - that age (rounded up);
    # the check measures from it to the clock read after the quote returned (here 0.1 s later).
    q, _ = map_snapshot(_snap(bid_age, ask_age), TLT, at=AT)
    assert q.quality == QuoteQuality.LIVE
    assert q.received_at == min(q.bid_at, q.ask_at) <= AT - timedelta(seconds=max(bid_age,
                                                                                  ask_age))
    verdict = PB.quote_age_problem(q.received_at, AT + timedelta(seconds=0.1), 5.0)
    assert (verdict is not None) is stale, verdict


def test_an_unreadable_side_time_makes_the_quote_unusable():
    q, evidence = map_snapshot(_snap(None, 0.4), TLT, at=AT)
    assert q.quality == QuoteQuality.UNAVAILABLE and "SIDE_TIME_UNKNOWN" in evidence.problems


def test_an_unreadable_age_at_the_stop_s_check_keeps_the_stop(tmp_path, monkeypatch):
    # The stop's dry check reads a quote whose age cannot be read: no exit can be priced on it, so
    # the stop's cancel is refused and the stop keeps working (the same order, nothing sold).
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        real, reads = PB.PortfolioPaperBroker.quote, []

        def quote(self, contract):
            reads.append(contract)
            if len(reads) < 3:  # the close's own read and the target's dry check: as they are
                return real(self, contract)
            return BrokerQuote(contract=contract, received_at=datetime.now(UTC),
                               quality=QuoteQuality.UNAVAILABLE)

        monkeypatch.setattr(PB.PortfolioPaperBroker, "quote", quote)
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED", d
        assert len(reads) >= 3
        monkeypatch.undo()
        run.cycles(1)
        assert stop in protective(run, ref) and run.tws.orders[stop[3]].working
        assert idea_of(run, ref)[1] == "CONFIRMED"


def test_securing_a_sibling_and_the_narrow_retry_never_pass_the_check():
    # Both take the order session's own cancel (``_cancel_quietly`` and ``_retry_named_cancel``),
    # never the binding's ``cancel``, the only path on which the quote's age is judged.
    for fn in (RB.IndexExitPaperBroker._cancel_quietly, RB.IndexExitPaperBroker._secure,
               RB.IndexExitPaperBroker._retry_named_cancel):
        src = inspect.getsource(fn)
        assert "self.cancel(" not in src and "self._dry_check_exit(" not in src, fn.__name__
    assert "self._s.cancel(" in inspect.getsource(RB.IndexExitPaperBroker._cancel_quietly)


def test_the_target_s_fill_secures_the_stop_whatever_the_quote_s_age(tmp_path):
    # The target of the idea fills: its stop is secured (cancelled by the broker's group, or by the
    # binding's watch) even while every quote would be judged stale; no stop is kept for shares
    # already sold.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        target = next(p for p in protective(run, ref) if p[0] == "LMT")
        _invented_ages(run, [60.0])
        run.tws.fill(target[3], target[1])
        run.cycles(3)
        assert not run.tws.orders[stop[3]].working
        assert events(run, RP.STOP_KEPT) == []
        assert idea_of(run, ref)[0] == 0


@pytest.mark.parametrize("flat", [True, False], ids=["the idea flat", "the idea held"])
def test_a_cancel_for_an_idea_already_flat_is_never_kept_by_the_check(tmp_path, monkeypatch,
                                                                      flat):
    # The core cancels the stop of an idea its ledger holds nothing of (housekeeping): neither the
    # exit's dry check nor the quote's age applies, so a stale quote (and another idea's stop
    # covering the whole position) never keeps it. The control: the idea still held, the same
    # stale quote keeps the stop (the owner's rule for a cancel made to make room for an exit).
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        store = run.service.coordinator.store
        pos = next(p for p in store.positions() if (p.stop_ref or "").startswith(f"{ref}."))
        if flat:  # flat everywhere: the ledger, the broker's position and the campaign journal
            from test_pf_before_campaign import make_flat, sync_reads
            make_flat(run, monkeypatch, pos.idea_id, broker=True, journal=True)
            sync_reads(run)
        assert RP.idea_flat(run.service.coordinator, run.broker, pos.stop_ref) is flat
        _invented_ages(run, [60.0])
        if flat:
            run.broker.cancel(pos.stop_ref)
            assert not run.tws.orders[stop[3]].working
        else:
            from tradingbot.execution.broker import BrokerError
            with pytest.raises(BrokerError, match=PB.STALE_AT_CANCEL):
                run.broker.cancel(pos.stop_ref)
            assert run.tws.orders[stop[3]].working
