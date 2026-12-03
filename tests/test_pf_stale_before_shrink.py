"""paper-portfolio-1: the quote's age judged before a stop is shrunk for a reduction (part 1)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's decision on the review's section 5 ("cancelling or shrinking an STP to make room for
# an exit"): immediately before a stop is SHRUNK to make room for a publisher's reduction, the
# binding judges the age of the quote its dry check reads with the close's own limit and clock, as
# before a stop's cancel. A stale or unreadable quote: the stop keeps its whole size, no sale is
# sent, the reduction is refused (EXIT_NOT_NETTED, PROTECTIVE_RESIZE_UNCONFIRMED, the binding's
# code in the core's journal); nothing halted. Never on any other resize (the core's upkeep:
# tests/test_pf_stale_before_stop_cancel.py). Tests' timings; invented data only.
from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import alerts, protective, sells, step, two_ideas
from test_pf_stale_before_stop_cancel import _invented_ages

from tradingbot.execution.broker import BrokerQuote, QuoteQuality
from tradingbot.ibkr_orders import portfolio_binding as PB
from tradingbot.runtime import portfolio as RP


def _reduce(run, monkeypatch, read: str):
    _, ref_b = two_ideas(run)
    stop = next(p for p in protective(run, ref_b) if p[0] == "STP")
    if read == "stale":
        _invented_ages(run, [run.broker.close_policy.max_quote_age_seconds + 0.001])
    elif read == "fresh":
        _invented_ages(run, [0.5])
    else:  # unreadable: the quote read for the shrink's check has no usable side time
        real = PB.PortfolioPaperBroker.quote

        def quote(self, contract):
            if self._at_shrink:  # recorded as the binding's own read records it
                self.last_quote = BrokerQuote(contract=contract, received_at=datetime.now(UTC),
                                              quality=QuoteQuality.UNAVAILABLE)
                return self.last_quote
            return real(self, contract)

        monkeypatch.setattr(PB.PortfolioPaperBroker, "quote", quote)
    d = step(run, H.REDUCE_A, cycles=1)  # "selling half": the publisher's reduction of B
    return d, ref_b, stop


def test_a_fresh_quote_lets_the_reduction_proceed(tmp_path, monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        d, _, stop = _reduce(run, monkeypatch, "fresh")
        assert d["action"] == "REDUCE" and d["status"] == "EXECUTED", d
        assert len(sells(run)) == 1
        assert run.tws.orders[stop[3]].working and int(
            run.tws.orders[stop[3]].order.totalQuantity) < stop[1]


@pytest.mark.parametrize("read", ["stale", "unreadable"])
def test_a_stale_or_unreadable_quote_keeps_the_stop_whole_and_refuses_the_reduction(
        tmp_path, monkeypatch, read):
    with H.PortfolioRun(tmp_path / "run") as run:
        d, _, stop = _reduce(run, monkeypatch, read)
        assert d["action"] == "REDUCE" and d["status"] != "EXECUTED", d
        assert "EXIT_NOT_NETTED" in d["reasons"], d
        assert any(r.startswith("PROTECTIVE_RESIZE_UNCONFIRMED") for r in d["reasons"]), d
        assert sells(run) == []  # no sale was sent
        fo = run.tws.orders[stop[3]]
        assert fo.working and int(fo.order.totalQuantity) == stop[1]  # its whole size
        failed = [e.detail.get("error", "") for e in run.service.coordinator.store.journal()
                  if e.event in ("PROTECTIVE_RESIZE_FAILED", "PROTECTIVE_RESIZED_FAILED")]
        code = PB.STALE_AT_SHRINK if read == "stale" else "EXIT_WOULD_BE_REFUSED"
        assert failed and all(f.startswith(code) for f in failed), failed
        assert all("resized" in f for f in failed)
        assert run.broker.halted() is None  # nothing halted
        assert RP.EXPOSURE_ALERT not in alerts(run)


def test_the_check_is_only_for_a_reduction_s_shrink(tmp_path):
    # The predicate the runtime hands over: a stop of an idea with a reduction recorded and not
    # yet sent, and nothing else (no reduction recorded: False; an order of no idea: False).
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        pos = next(p for p in run.service.coordinator.store.positions()
                   if (p.stop_ref or "").startswith(f"{ref_b}."))
        assert RP.reduction_pending(run.service.coordinator, pos.stop_ref) is False
        assert RP.reduction_pending(run.service.coordinator, "TB-none.STP") is False
        assert run.broker.reduction_pending is not None
