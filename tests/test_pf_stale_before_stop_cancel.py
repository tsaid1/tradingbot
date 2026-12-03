"""paper-portfolio-1: the quote's age judged immediately before a stop's cancel (DECIDED 94)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The owner's words: "Immediately before cancelling the stop, apply the close's configured
# max_quote_age_seconds to the quote just read. Keep the existing limit." The stop's dry check inside
# a cancel (PortfolioPaperBroker._dry_check_exit) judges the quote it has just read with the close's
# own rule (portfolio_binding.quote_age_problem, the same as ExecutionCoordinator._usable_quote): the
# service clock read after the quote returned, less the quote's received_at; refused above the
# policy's max_quote_age_seconds or below minus five seconds. A stale quote keeps the ORIGINAL stop
# working: no sale, the missing-target alert, zero seconds without a confirmed stop. A fresh quote:
# the close proceeds as before (the control). A resize is never judged. The limit not handed over:
# fail closed. On the fake SDK session (tests/pf_harness.py) with the tests' timings and invented
# clock values (no machine dependence); the product's timings are in tests/test_pf_close_proofs.py
# and tests/pf_close_rehearsals.py. A second idea is held in the same contract throughout.
from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tradingbot.execution.broker import BrokerQuote, ContractRef, QuoteQuality
from tradingbot.execution.coordinator import ExecutionConfig, ExecutionCoordinator
from tradingbot.ibkr_orders import portfolio_binding as PB
from tradingbot.models import AssetClass

T0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
TLT = ContractRef(symbol="TLT", asset_class=AssetClass.ETF, sec_type="STK", exchange="SMART",
                  currency="USD", con_id=15547841)


def _core_verdict(age: float, limit: float) -> str | None:
    """The close's own check (ExecutionCoordinator._usable_quote, run as it is) on a quote of this
    age at the moment the service clock is read after the quote returned."""
    q = BrokerQuote(contract=TLT, bid="88.10", ask="88.12", quality=QuoteQuality.LIVE,
                    received_at=T0 - timedelta(seconds=age))
    core = SimpleNamespace(broker=SimpleNamespace(quote=lambda c: q), clock=lambda: T0,
                           config=ExecutionConfig(),
                           policy=SimpleNamespace(max_quote_age_seconds=limit))
    _, problem = ExecutionCoordinator._usable_quote(core, TLT, None)
    return problem


@pytest.mark.parametrize("limit", [3.0, 5.0])
@pytest.mark.parametrize("age", [0.0, 2.1, -4.999, -5.0, -5.001, 7.5, "edge-", "edge", "edge+"])
def test_the_check_and_the_close_s_own_check_give_the_same_verdict(age, limit):
    age = {"edge-": limit - 0.001, "edge": limit, "edge+": limit + 0.001}.get(age, age)
    core = _core_verdict(age, limit)
    mine = PB.quote_age_problem(T0 - timedelta(seconds=age), T0, limit)
    assert (core == "BROKER_QUOTE_STALE") is (mine is not None), (age, limit, core, mine)
    assert (mine is None) is (-5.0 <= age <= limit)  # at the limit: fresh; a future date: refused


pytest.importorskip("ibapi")

import pf_harness as H
from pf_close_rehearsals import Timeline
from test_pf_refused_close import (
    alerts,
    close_cycle,
    events,
    held,
    idea_of,
    protective,
    sells,
)

from tradingbot.runtime import portfolio as RP


def _invented_ages(run, ages: list[float]) -> list[float]:
    """The binding's clock, as the check reads it: the n-th reading is the quote just read plus
    ``ages[n]`` seconds (the last one repeats). Machine time plays no part in the verdict."""
    used = []

    def clock():
        age = ages[min(len(used), len(ages) - 1)]
        used.append(age)
        return run.broker.last_quote.received_at + timedelta(seconds=age)

    run.broker.close_clock = clock
    return used


@contextlib.contextmanager
def _set_up(tmp_path):
    """Two ideas held in the contract: the one to close (a stop and a target), and a second."""
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, other = held(run, "target", second=True)
        yield run, ref, other


def test_a_quote_gone_stale_between_the_two_cancels_keeps_the_original_stop(tmp_path):
    """THE CASE HE NAMES. The close's own check passes; the stop's dry check before the target's
    cancel reads a fresh quote; the one before the stop's cancel reads a quote just past the limit.
    From the fake broker's own record: the target's cancel and NOTHING ELSE (no cancel of the stop,
    no sale, no new stop). The original stop is still listed working with its reference and
    quantity; the close is refused (PROTECTIVE_CANCEL_UNCONFIRMED; the binding's code in the core's
    journal); the missing-target alert says what is held, the stop that works and why; zero seconds
    without a confirmed stop; no halt (the stop is confirmed and the close's outcome is certain)."""
    with _set_up(tmp_path) as (run, ref, other):
        limit = run.broker.close_policy.max_quote_age_seconds
        qty = idea_of(run, ref)[0]
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        target = next(p for p in protective(run, ref) if p[0] == "LMT")
        stop_ref = next(fo.order.orderRef for fo in run.tws.orders.values()
                        if fo.order_id == stop[3])
        other_before = protective(run, other)
        used = _invented_ages(run, [0.5, limit + 0.001])
        line = Timeline(run)
        d = close_cycle(run, "tests")
        run.cycles(2)
        assert used[:2] == [0.5, limit + 0.001]
        assert d["action"] == "CLOSE" and d["status"] != "EXECUTED", d
        assert any(r.startswith("PROTECTIVE_CANCEL_UNCONFIRMED") for r in d["reasons"]), d
        assert line.sequence() == [f"CANCEL {target[3]} LMT", f"STATUS {target[3]} Cancelled"]
        assert sells(run) == [] and protective(run, ref) == [stop]  # the same stop, same quantity
        assert run.tws.orders[stop[3]].working and run.tws.orders[stop[3]].order.orderRef \
            == stop_ref and stop[1] == qty
        assert line.lacked_stop(stop[3])["original_stop"] == "never left the broker"
        assert idea_of(run, ref) == (qty, "CONFIRMED")
        failed = [e.detail.get("error", "") for e in run.service.coordinator.store.journal()
                  if e.event == "CANCEL_FAILED"]
        assert len(failed) == 1 and failed[0].startswith(PB.STALE_AT_CANCEL)
        kept = events(run, RP.STOP_KEPT)  # each refused cancel of the stop (sizing, netting)
        assert kept and all(k["why"].startswith(PB.STALE_AT_CANCEL) for k in kept)
        text = alerts(run)[RP.TARGET_ALERT]
        assert f"holds {qty}; its stop " in text and f"for {qty}" in text
        assert "the quote was stale immediately before the stop's cancel, so the stop was kept" \
            in text and "by hand in TWS" in text
        assert run.broker.exposure_halt is None and RP.EXPOSURE_ALERT not in alerts(run)
        assert protective(run, other) == other_before


def test_the_fresh_quote_control_proceeds_as_before(tmp_path):
    """THE CONTROL: the same sequence with every read fresh, the last just under the limit: the
    target cancelled, the stop cancelled, the sale sent and filled, flat and reconciled."""
    with _set_up(tmp_path) as (run, ref, other):
        limit = run.broker.close_policy.max_quote_age_seconds
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        target = next(p for p in protective(run, ref) if p[0] == "LMT")
        other_before = protective(run, other)
        _invented_ages(run, [0.5, limit - 0.001])
        line = Timeline(run)
        d = close_cycle(run, "tests")
        run.cycles(2)
        assert (d["action"], d["status"]) == ("CLOSE", "EXECUTED"), d
        seq = line.sequence()
        assert seq[:4] == [f"CANCEL {target[3]} LMT", f"STATUS {target[3]} Cancelled",
                           f"CANCEL {stop[3]} STP", f"STATUS {stop[3]} Cancelled"]
        assert seq[4].startswith("PLACE ") and " SELL LMT " in seq[4]
        assert idea_of(run, ref)[0] == 0 and len(sells(run)) == 1
        assert protective(run, other) == other_before
        assert run.service.coordinator.reconcile(run.clock()).clean
        assert not events(run, RP.STOP_KEPT)


def test_a_quote_stale_already_before_the_target_s_cancel_keeps_the_stop(tmp_path):
    """Reachable only when the quote goes stale between the close's own check (fresh) and the
    stop's first dry check inside the netting's sync, before the target's cancel. The stop is
    kept; the target is still cancelled by the core's own sizing (``_maintain_protection``) after
    the stop's cancel was refused, a target's cancel never being dry-checked. The outcome is his:
    the original stop works, no sale, the missing-target alert, zero seconds without a stop."""
    with _set_up(tmp_path) as (run, ref, other):
        limit = run.broker.close_policy.max_quote_age_seconds
        qty = idea_of(run, ref)[0]
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        target = next(p for p in protective(run, ref) if p[0] == "LMT")
        other_before = protective(run, other)
        _invented_ages(run, [limit + 0.5])
        line = Timeline(run)
        d = close_cycle(run, "tests")
        run.cycles(2)
        assert d["status"] != "EXECUTED"
        assert line.sequence() == [f"CANCEL {target[3]} LMT", f"STATUS {target[3]} Cancelled"]
        assert protective(run, ref) == [stop] and sells(run) == []
        assert line.lacked_stop(stop[3])["original_stop"] == "never left the broker"
        assert idea_of(run, ref) == (qty, "CONFIRMED")
        assert events(run, RP.STOP_KEPT)
        text = alerts(run)[RP.TARGET_ALERT]
        assert f"holds {qty}; its stop " in text and "so the stop was kept" in text
        assert run.broker.exposure_halt is None and protective(run, other) == other_before


def test_the_limit_not_handed_over_fails_closed(tmp_path):
    """Unreachable after a normal start (tests/test_pf_close_limit_handover.py shows the binding
    holds the core's policy and clock): if it were reached, the check refuses while anything is
    held, with its own code; the stop is kept and no sale is sent."""
    with _set_up(tmp_path) as (run, ref, _):
        assert run.broker.close_policy is not None and run.broker.close_clock is not None
        stop = next(p for p in protective(run, ref) if p[0] == "STP")
        run.broker.close_policy = None
        d = close_cycle(run, "tests")
        run.cycles(2)
        assert d["status"] != "EXECUTED" and protective(run, ref) == [stop] and sells(run) == []
        failed = [e.detail.get("error", "") for e in run.service.coordinator.store.journal()
                  if e.event == "CANCEL_FAILED"]
        assert failed and failed[0].startswith(PB.LIMIT_UNKNOWN)


def test_a_resize_of_a_stop_is_never_judged_for_the_quote_s_age(tmp_path):
    """No resize but a reduction's shrink is judged (tests/test_pf_stale_before_shrink.py): a stop
    resized with no reduction pending (the core's upkeep) is not refused for a stale quote."""
    with _set_up(tmp_path) as (run, ref, _):
        _invented_ages(run, [1000.0])  # every reading far past the limit
        snap = next(s for s in run.session.open_orders() if s.order_type == "STP"
                    and f"{ref}." in s.order_ref)
        assert run.broker._at_cancel is False
        assert run.broker._dry_check_exit(snap) is True  # judged as before: passes
        run.broker._at_cancel = True
        with pytest.raises(PB.BrokerError, match=PB.STALE_AT_CANCEL):
            run.broker._dry_check_exit(snap)
        run.broker._at_cancel = False
