"""paper-portfolio-1: the close's own quote read journaled for the first session (C10, item 10)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's item 10, its one SHARED part: the paper coordinator (``service._PaperCoordinator``)
# overrides the core's ``_usable_quote`` to call it unchanged and return exactly what it returns,
# and only then hands the result to ``runtime.paper.close_read_evidence``, which returns at once
# for every binding but paper-portfolio-1's. For a quote that PASSED inside a non-opening's
# execution it keeps, in the binding's memory, the age measured immediately after the check (the
# coordinator's clock read once more, microseconds after the check's own read: never smaller than
# the age the check judged), the limit and the room; the cycle's refresh journals it
# (PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ). paper-runtime-1 closes as before and keeps none of it.
# The review's round 6: the hook returns the core's result WHATEVER the delegate does; a raising
# delegate is swallowed and noted (PAPER_PORTFOLIO_EVIDENCE_PROBLEM, through the refresh, for this
# experiment only), and a close runs exactly as with a quiet one, in both paper experiments.
# The fake SDK session, the tests' timings, invented data.
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import BadQuotes, close_cycle, events, held

from tradingbot.runtime import paper as P
from tradingbot.runtime import portfolio as RP

CLOSE_READ = RP.EVIDENCE["CLOSE_READ"]


def test_every_other_binding_returns_before_anything():
    def clock():
        raise AssertionError("the clock was read")

    # even a binding that says it is inside a non-opening's execution: not this experiment's
    for broker in (SimpleNamespace(non_opening=True),
                   SimpleNamespace(portfolio_rules=None, non_opening=True)):
        P.close_read_evidence(SimpleNamespace(broker=broker, clock=clock, policy=None),
                              (object(), None), None)  # nothing read, nothing kept
        assert not hasattr(broker, "evidence_reports")


def test_each_passing_close_read_is_journaled_never_below_the_judged_age(tmp_path, monkeypatch):
    # An invented clock (the real one, a microsecond later at every reading) and a spy on the
    # core's own check that notes the reading it judged by (its last reading inside the call):
    # the hook's reading comes after it, so the age recorded is never smaller than the one judged.
    from tradingbot.execution.coordinator import ExecutionCoordinator
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        core, log, n, judged = run.service.coordinator, [], [0], []
        real_clock, check = core.clock, ExecutionCoordinator._usable_quote

        def invented():
            n[0] += 1
            t = real_clock() + timedelta(microseconds=n[0])
            log.append(t)
            return t

        def spy(self, contract, now):
            start = len(log)
            q, why = check(self, contract, now)
            at = now if now is not None else (log[start:] or [None])[-1]
            if q is not None and why is None:
                judged.append((q.received_at, at, len(log)))
            return q, why

        monkeypatch.setattr(core, "clock", invented)
        monkeypatch.setattr(ExecutionCoordinator, "_usable_quote", spy)
        d = close_cycle(run, "tests")
        run.cycles(2)
        assert d["status"] == "EXECUTED", d
        recs = events(run, CLOSE_READ)
        assert len(recs) == 2, recs  # the close's own check before its cancels, and after them
        limit = float(H.POLICY["max_quote_age_seconds"])
        idea = next(p.idea_id for p in core.store.positions()
                    if (p.stop_ref or "").startswith(f"{ref}."))
        for r in recs:
            received = datetime.fromisoformat(r["received_at"])
            (judged_at, after), = [(at, k) for rec, at, k in judged if rec == received]
            measured_at = datetime.fromisoformat(r["measured_at"])
            # the hook's own reading is the very next one after the check returned (nothing read
            # in between), so the age it records is never smaller than the age the check judged
            assert measured_at == log[after] and log[after] >= judged_at
            judged_age = (judged_at - received).total_seconds()
            recorded = r["age_seconds_measured_after_the_check"]
            assert recorded == (measured_at - received).total_seconds() >= judged_age
            assert r["limit_seconds"] == limit and r["room_seconds"] == limit - recorded
            assert (r["idea_id"], r["symbol"]) == (idea, "TLT")


def test_a_refused_close_read_records_nothing(tmp_path):
    # the quote not live when the close's own check reads it: refused as today, no record
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "target", second=True)
        bad = BadQuotes(run, product=False)
        bad.on = True
        d = close_cycle(run, "tests")
        bad.off()
        run.cycles(1)
        assert d["status"] != "EXECUTED", d
        assert events(run, CLOSE_READ) == []


def test_an_opening_s_reads_record_nothing(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "target", second=True)  # two openings, every read of them passed
        run.cycles(1)
        assert events(run, CLOSE_READ) == []


def test_paper_runtime_1_closes_as_before_and_keeps_no_evidence(tmp_path):
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun
    with PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        run.post(CLOSE_TEXT)
        run.cycle()
        run.cycles(2)
        close = run.decisions()[-1]
        assert (close["action"], close["status"]) == ("CLOSE", "EXECUTED"), close
        assert not hasattr(run.service.broker, "evidence_reports")
        assert not [e for e in run.service.store.events()
                    if e["event"].startswith("PAPER_PORTFOLIO_EVIDENCE")]


def _portfolio_close(root):
    with H.PortfolioRun(root) as run:
        held(run, "target", second=True)
        d = close_cycle(run, "tests")
        run.cycles(2)
        frames = [(n, getattr(getattr(r, "order", None), "action", None),
                   getattr(getattr(r, "order", None), "orderType", None),
                   getattr(getattr(r, "order", None), "totalQuantity", None))
                  for n, r in run.tws.requests if n in ("PLACE_ORDER", "CANCEL_ORDER")]
        ledger = sorted(int(p.quantity) for p in run.service.coordinator.store.positions())
        problems = [e["detail"] for e in run.service.store.events()
                    if e["event"] == RP.EVIDENCE_PROBLEM]
        return (d["status"], d["reasons"], frames, ledger), problems


def _runtime_1_close(root):
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun
    with PaperRun(root) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        run.post(CLOSE_TEXT)
        run.cycle()
        run.cycles(2)
        close = run.decisions()[-1]
        frames = [(n, getattr(getattr(r, "order", None), "action", None),
                   getattr(getattr(r, "order", None), "orderType", None),
                   getattr(getattr(r, "order", None), "totalQuantity", None))
                  for n, r in run.tws.requests if n in ("PLACE_ORDER", "CANCEL_ORDER")]
        problems = [e for e in run.service.store.events()
                    if e["event"].startswith("PAPER_PORTFOLIO_")]
        return (close["action"], close["status"], close["reasons"], frames,
                run.ledger()), problems


@pytest.mark.parametrize("experiment", ["paper-portfolio-1", "paper-runtime-1"])
def test_a_raising_delegate_changes_nothing_the_core_does(tmp_path, monkeypatch, experiment):
    close = _portfolio_close if experiment == "paper-portfolio-1" else _runtime_1_close

    def raising(*a, **k):
        raise RuntimeError("an evidence fault (invented)")

    monkeypatch.setattr(P, "close_read_evidence", lambda *a, **k: None)  # as without the hook
    quiet, quiet_problems = close(tmp_path / "quiet")
    monkeypatch.setattr(P, "close_read_evidence", raising)
    raised, problems = close(tmp_path / "raising")
    assert raised == quiet  # the same decision, the same frames, the same ledger
    assert quiet_problems == []
    if experiment == "paper-portfolio-1":
        assert quiet[0] == "EXECUTED"
        assert problems and all(set(p["counts"]) == {"RuntimeError"} for p in problems)
    else:
        assert quiet[:2] == ("CLOSE", "EXECUTED") and problems == []  # nothing noted there
