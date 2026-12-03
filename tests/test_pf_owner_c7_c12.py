"""paper-portfolio-1: the owner's C7 (a stop the runaway halt refuses) and C12 (a changed contract)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The owner's decisions of 3 December. C7: the runaway halt stays absolute; when it refuses a
# PROTECTIVE order (a SELL stop: the floor's stop placed again, a stop's amendment), an alert of its
# own in the same cycle names the idea and the contract, what the broker last listed for it, and
# says to verify the position and the working stops in TWS; a refused BUY raises the ordinary halt
# alert only. Since the review's round 5 the trigger is also STATE-BASED: in the cycle the runaway
# stop engaged the HALT, every held idea whose stop is not listed working for what it holds (a
# close's sale refused after its netting, the floor's stop then refused by the HALT). C12: a changed contract id at a reconnect locks the service out
# (PORTFOLIO_CONTRACT_CHANGED): one lockout, no reconnect attempt and no broker call after it, an
# alert naming the contract and both ids and never an account identity; a restart is refused as
# before. Tests' timings; invented data only.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import _ibkr_fake_tws_orders as F
import pf_harness as H
from test_pf_refused_close import (
    BadQuotes,
    alerts,
    close_cycle,
    events,
    held,
    idea_of,
    protective,
    sells,
    step,
    two_ideas,
)

from tradingbot.ibkr_orders import portfolio_binding as PB
from tradingbot.runtime import portfolio as RP

UTC = PB.UTC


def _runaway_full(run, monkeypatch):
    """From now on the campaign journal shows 20 submissions in the last 60 seconds (the binding's
    own clock): the next submission is the 21st and the runaway stop refuses it."""
    s = run.session
    real = s.journal_entries

    def full():
        now = PB.datetime.now(UTC).isoformat()
        return (*real(), *({"at": now} for _ in range(20)))

    monkeypatch.setattr(s, "journal_entries", full)


def _placed(run) -> int:
    return len(run.tws.placed())


# ---------------------------------------------------------------- C7
def test_the_floor_s_stop_refused_by_the_runaway_halt_raises_its_own_alert(tmp_path, monkeypatch):
    # A close refused after its cancels (the quote unusable from the stop's cancel on): the floor
    # would place the stop again; that placement is the 21st submission in 60 seconds.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        stop_id = next(fo.order_id for fo in run.tws.orders.values()
                       if fo.order.orderRef.endswith(f"{ref}.STP"))
        bad = BadQuotes(run, product=False)
        cancel = run.session.cancel

        def then_bad(order_id, *a, **k):
            if order_id == stop_id:
                bad.on = True
            return cancel(order_id, *a, **k)

        monkeypatch.setattr(run.session, "cancel", then_bad)
        _runaway_full(run, monkeypatch)
        sent = _placed(run)
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED", d
        assert _placed(run) == sent  # the stop was NOT placed again: nothing sent
        assert run.broker.halted() is not None  # the runaway halt engaged
        text = alerts(run)[RP.RUNAWAY_PROTECTION_ALERT]
        idea = next(p.idea_id for p in run.service.coordinator.store.positions()
                    if (p.stop_ref or "").startswith(f"{ref}."))
        assert f"idea {idea} in TLT (contract id {F.TLT_CON_ID})" in text
        assert "was NOT sent (a placement)" in text
        assert "the broker last listed for it:" in text
        assert "Verify the position and the working stops in TWS" in text
        (ev,) = events(run, RP.RUNAWAY_PROTECTION)
        assert ev["idea_id"] == idea and ev["kind"] != "MODIFY"
        bad.off()


def test_a_stop_s_amendment_refused_by_the_runaway_halt_raises_its_own_alert(tmp_path,
                                                                           monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        _runaway_full(run, monkeypatch)
        sent = _placed(run)
        d = step(run, H.RAISE_B)  # the publisher raises B's stop: the 21st submission
        assert d["status"] != "EXECUTED", d
        assert _placed(run) == sent
        text = alerts(run)[RP.RUNAWAY_PROTECTION_ALERT]
        idea = next(p.idea_id for p in run.service.coordinator.store.positions()
                    if (p.stop_ref or "").startswith(f"{ref_b}."))
        assert f"idea {idea} in TLT (contract id {F.TLT_CON_ID})" in text
        assert "was NOT sent (an amendment)" in text and f"{ref_b}.STP" in text
        assert "the broker last listed for it:" in text
        assert "Verify the position and the working stops in TWS" in text
        (ev,) = events(run, RP.RUNAWAY_PROTECTION)
        assert ev["idea_id"] == idea and ev["kind"] == "MODIFY"


def test_a_close_s_sale_refused_after_its_netting_raises_the_alert_for_the_idea(tmp_path,
                                                                            monkeypatch):
    # The review's round 5: the case the owner named. The netting cancels the idea's target and
    # stop (cancels are never counted), the runaway stop refuses the close's SALE (the 21st
    # submission) and engages the HALT, and the floor's stop is then refused by the HALT itself,
    # not by the runaway check: the shares are held with no stop. The alert is state-based.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, other = held(run, "target", second=True)
        qty = idea_of(run, ref)[0]
        other_before = protective(run, other)
        _runaway_full(run, monkeypatch)
        sent = _placed(run)
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED", d
        assert _placed(run) == sent and sells(run) == []  # no sale, no stop placed again
        assert run.broker.halted() is not None
        assert idea_of(run, ref)[0] == qty and protective(run, ref) == []  # held, no stop
        text = alerts(run)[RP.RUNAWAY_PROTECTION_ALERT]
        idea = next(p.idea_id for p in run.service.coordinator.store.positions()
                    if (p.stop_ref or "").startswith(f"{ref}."))
        assert (f"idea {idea} in TLT (contract id {F.TLT_CON_ID}), holding {qty}: no stop is "
                "listed working for what it holds") in text
        assert "the broker last listed for it: no sale of it working" in text
        assert "Verify the position and the working stops in TWS" in text
        (ev,) = events(run, RP.RUNAWAY_PROTECTION)  # the other idea, protected, is not named
        assert ev["idea_id"] == idea and ev["kind"] == "GAP"
        assert protective(run, other) == other_before


def test_a_refused_buy_raises_the_ordinary_halt_alert_only(tmp_path, monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        run.cycles(1)
        _runaway_full(run, monkeypatch)
        d = step(run, H.OPEN_A)  # an opening: the 21st submission
        assert d["status"] != "EXECUTED", d
        assert "PAPER:HALT" in alerts(run)
        assert RP.RUNAWAY_PROTECTION_ALERT not in alerts(run)
        assert events(run, RP.RUNAWAY_PROTECTION) == []


# ---------------------------------------------------------------- C12
def test_a_changed_contract_at_a_reconnect_locks_the_service_out(tmp_path, monkeypatch):
    from tradingbot.ibkr_orders.portfolio import ContractChanged
    with H.PortfolioRun(tmp_path / "run") as run:
        two_ideas(run)
        old = F.TLT_CON_ID
        monkeypatch.setattr(F, "TLT_CON_ID", old + 1)  # the broker now resolves another id
        run.drop()
        run.cycles(2)
        (lock,) = events(run, "BROKER_IDENTITY_LOCKOUT")
        assert lock["reason"] == PB.CONTRACT_CHANGED
        attempts = len(events(run, "BROKER_RECONNECT_ATTEMPT"))
        calls = len(run.tws.requests)
        run.cycles(5)  # locked out: no further broker call, no retry
        assert len(events(run, "BROKER_RECONNECT_ATTEMPT")) == attempts == 1
        assert len(run.tws.requests) == calls
        assert len(events(run, "BROKER_IDENTITY_LOCKOUT")) == 1
        (row,) = [a for a in run.service.store.alerts(open_only=True)
                  if a["key"] == f"BROKER:{PB.CONTRACT_CHANGED}"]
        assert row["kind"] == PB.CONTRACT_CHANGED  # a distinct alert, its own kind
        text = row["detail"]
        assert f"TLT: the broker now resolves contract id {old + 1}" in text
        assert f"the campaign journal confirmed {old}" in text
        assert "Inspect that contract's positions and working orders in TWS" in text
        assert "identity" not in text.lower() and "BROKER:IDENTITY" not in alerts(run)
        record = [e.detail for e in run.service.coordinator.store.exceptions(open_only=True)
                  if e.kind == "BROKER_RECONNECT_PENDING"]
        assert record and all("identity" not in r.lower() for r in record)
        run.service.close()
        run.service = None
        with pytest.raises(ContractChanged):  # a restart is refused, as before
            run.start_service()
        assert run.service is None
