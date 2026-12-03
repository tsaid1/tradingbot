"""paper-portfolio-1: the close's own quote read journaled for the first session (C10, item 10)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's item 10, its one SHARED part: the paper coordinator (``service._PaperCoordinator``)
# overrides the core's ``_usable_quote`` to call it unchanged and return exactly what it returns,
# and only then hands the result to ``runtime.paper.close_read_evidence``, which returns at once
# for every binding but paper-portfolio-1's. For a quote that PASSED inside a non-opening's
# execution it keeps, in the binding's memory, the age measured immediately after the check (the
# coordinator's clock read once more, microseconds after the check's own read: never smaller than
# the age the check judged), the limit and the room; the paper cycle's end journals it
# (PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ). paper-runtime-1 closes as before and keeps none of it.
# The review's round 6: the hook returns the core's result WHATEVER the delegate does; a raising
# delegate is swallowed and noted (PAPER_PORTFOLIO_EVIDENCE_PROBLEM, at the cycle's end, for this
# experiment only), and a close runs exactly as with a quiet one, in both paper experiments.
# The review's round 6, attribution: the paper coordinator keeps the non-opening action it is
# executing (``paper_action``, set before the core runs it and cleared after, also when the core
# raises) and the delegate names a close's read after THAT action's idea; the core never reads it;
# two closes executed one after the other are each stamped with their own idea.
# The review's round 6, loss: the evidence is journaled with the paper reports at every cycle's
# end (and at its start, before the HALT check), also when the refresh did not run (the
# reconciliation unreadable, or the HALT engaged during it), once; that call is guarded like the
# hook: a raising delegate changes nothing the cycle does, in both experiments.
# The review's round 7: the refresh no longer journals the evidence, so a raising journaling
# leaves its halts and alerts exactly as a quiet one does; a raise midway through the journaling
# puts back what it did not journal: nothing lost, nothing journaled twice; and the cycle's
# guard notes the exception as the hook's guard does (PAPER_PORTFOLIO_EVIDENCE_PROBLEM, counted,
# journaled at the next call), for this experiment only.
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


# ---------------------------------------------------------------- attribution: the action's idea
def test_the_core_never_reads_the_action_kept_on_the_paper_coordinator():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "src" / "tradingbot" / "execution"
    assert not [p.name for p in root.rglob("*.py") if "paper_action" in p.read_text()]


def _contract(run):
    from tradingbot.execution.broker import ContractRef
    p = next(p for p in run.service.coordinator.store.positions() if p.quantity > 0)
    return ContractRef.model_validate_json(p.contract)


def test_the_action_is_cleared_also_when_the_core_raises(tmp_path, monkeypatch):
    from tradingbot.execution.coordinator import ExecutionCoordinator
    from tradingbot.models import Action

    def raising(self, *a, **k):
        assert self.paper_action is not None  # kept while the core runs
        raise RuntimeError("the core fails (invented)")

    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "stop", second=False)
        core = run.service.coordinator
        monkeypatch.setattr(ExecutionCoordinator, "execute", raising)
        with pytest.raises(RuntimeError, match="invented"):
            core.execute(None, SimpleNamespace(action=Action.CLOSE, idea_reference="x"), None)
        assert core.paper_action is None


def test_two_closes_one_after_the_other_are_each_named_after_their_own_idea(tmp_path,
                                                                          monkeypatch):
    # The core's execution reduced to its quote check: each "close" reads the quote once, inside
    # the paper coordinator's non-opening branch; the two records carry the two actions' ideas.
    from tradingbot.execution.coordinator import ExecutionCoordinator
    from tradingbot.models import Action
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "target", second=True)
        core = run.service.coordinator
        contract = _contract(run)

        def reads_once(self, source, action, gate, *, now=None):
            return self._usable_quote(contract, None)

        monkeypatch.setattr(ExecutionCoordinator, "execute", reads_once)
        ideas = [p.idea_id for p in core.store.positions() if p.quantity > 0]
        assert len(ideas) == 2
        for idea in ideas:
            q, why = core.execute(None, SimpleNamespace(action=Action.CLOSE,
                                                         idea_reference=idea), None)
            assert q is not None and why is None
        monkeypatch.undo()
        RP.journal_evidence(run.service, run.service.clock())
        assert [r["idea_id"] for r in events(run, CLOSE_READ)] == ideas


def test_a_real_close_s_read_is_named_after_the_ledger_s_idea_being_closed(tmp_path, monkeypatch):
    # The review's round 7: on the REAL path, no stand-in action. Two ideas held in one contract;
    # the publisher's close of one goes through the runtime, the paper coordinator and the core.
    # The journaled close read names the LEDGER's idea of the idea closed (the core's intent for
    # that execution), not the other one's, and never through the fallback by order rows.
    with H.PortfolioRun(tmp_path / "run") as run:
        closed_ref, other_ref = held(run, "target", second=True)
        core = run.service.coordinator.store
        closed, other = core.intent(closed_ref).idea_id, core.intent(other_ref).idea_id
        assert closed != other
        monkeypatch.setattr(RP, "_evidence_idea", lambda service, record: "the fallback")
        from tradingbot.event_models import TradeAction
        from tradingbot.runtime import service as SV
        executed, real = [], SV._PaperCoordinator.execute

        def seen(self, source, action, gate, *, now=None):  # what the coordinator is handed
            executed.append(action)
            return real(self, source, action, gate, now=now)

        monkeypatch.setattr(SV._PaperCoordinator, "execute", seen)
        d = close_cycle(run, "tests")
        assert d["status"] == "EXECUTED", d
        (action,) = executed  # the real action: no idea_id; the ledger's idea as its reference
        assert type(action) is TradeAction and not hasattr(action, "idea_id")
        assert action.idea_reference == closed
        exits = [i for i in core.intents() if i.action.value == "CLOSE"
                 and i.state.value not in ("REFUSED",)]
        assert [i.idea_id for i in exits] == [closed], exits  # the core closed that idea
        reads = events(run, CLOSE_READ)
        assert reads and {r["idea_id"] for r in reads} == {closed}, reads


def test_a_close_read_whose_reference_the_ledger_does_not_hold_falls_back_to_the_order_rows(
        tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "stop", second=False)
        idea = run.service.coordinator.store.intent(ref).idea_id
        run.broker.evidence_reports.append({
            "kind": "CLOSE_READ", "action_idea_reference": "not an idea of the ledger",
            "order_refs": [ref], "symbol": "invented", "con_id": 1})
        RP.journal_evidence(run.service, run.service.clock())
        (read,) = events(run, CLOSE_READ)
        assert read["idea_id"] == idea and "action_idea_reference" not in read


# ---------------------------------------------------------------- loss: the next cycle's start
def _counts(run) -> dict:
    return {k: len(events(run, v)) for k, v in RP.EVIDENCE.items()}


@pytest.mark.parametrize("case", ["the refresh skipped", "the HALT engaged in that cycle"])
def test_evidence_a_missed_refresh_left_is_journaled_once_by_the_cycle_s_end(tmp_path,
                                                                           monkeypatch, case):
    # The paper reports are journaled at every paper cycle's end (and at its start, before the
    # HALT check), so the evidence of a cycle whose refresh did not run is journaled by that
    # cycle's end, also when the runaway stop engaged the HALT during it; once, never again.
    from test_pf_owner_c7_c12 import _runaway_full
    from test_pf_stale_before_stop_cancel import _invented_ages
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "target", second=True)
        before = _counts(run)
        _invented_ages(run, [0.5])
        monkeypatch.setattr(run.service, "_reconcile", lambda report: None)  # no refresh
        if case == "the HALT engaged in that cycle":
            _runaway_full(run, monkeypatch)  # the close's sale is the 21st submission
        d = close_cycle(run, "tests")
        after = _counts(run)
        assert after["STOP_CANCEL_READ"] - before["STOP_CANCEL_READ"] == 2
        assert after["CLOSE_READ"] - before["CLOSE_READ"] == 2
        if case == "the HALT engaged in that cycle":
            assert d["status"] != "EXECUTED" and run.broker.halted() is not None
        else:
            assert d["status"] == "EXECUTED", d
        run.cycles(3)
        assert _counts(run) == after  # once: never journaled again


@pytest.mark.parametrize("experiment", ["paper-portfolio-1", "paper-runtime-1"])
def test_a_raising_journal_at_the_cycle_start_changes_nothing_the_cycle_does(
        tmp_path, monkeypatch, experiment):
    close = _portfolio_close if experiment == "paper-portfolio-1" else _runtime_1_close

    def raising(*a, **k):
        raise RuntimeError("an evidence journal fault (invented)")

    monkeypatch.setattr(P, "journal_evidence", lambda *a, **k: None)
    quiet, _ = close(tmp_path / "quiet")
    monkeypatch.setattr(P, "journal_evidence", raising)
    raised, noted = close(tmp_path / "raising")
    assert raised == quiet
    if experiment == "paper-runtime-1":  # the guard's note returns at once: nothing kept
        assert noted == []


def test_a_raising_journal_at_the_cycle_start_leaves_the_halt_as_before(tmp_path, monkeypatch):
    import pf_hand as K

    def raising(*a, **k):
        raise RuntimeError("an evidence journal fault (invented)")

    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "stop", second=False)
        monkeypatch.setattr(P, "journal_evidence", raising)
        K.halt_on(run)
        run.cycles(2)
        assert run.broker.halted() is not None
        assert "PAPER:HALT" in {a["key"] for a in run.service.store.alerts(open_only=True)}


# ---------------------------------------------------------------- round 7: the refresh, the put back
def _hand_sale_state(root, monkeypatch, raising: bool) -> dict:
    # A sale by hand while the service runs: the refresh's later checks act (the sale seen, its
    # alert, the halt of new exposure), with the evidence journaling quiet or raising throughout.
    from test_pf_manual_sale_halt import sold_by_hand_while_running

    def raises(*a, **k):
        raise RuntimeError("an evidence journal fault (invented)")

    with monkeypatch.context() as m:
        if raising:
            m.setattr(RP, "journal_evidence", raises)
        with H.PortfolioRun(root) as run:
            s = sold_by_hand_while_running(run)
            run.cycles(2)
            skip = {*RP.EVIDENCE.values(), RP.EVIDENCE_PROBLEM}
            names = {s["idea_a"]: "A", s["idea_b"]: "B", s["exec"]: "the execution",
                     str(root): "the run's folder"}

            def plain(text):
                for k, v in names.items():
                    text = text.replace(k, v)
                return text

            return {"events": [e["event"] for e in run.service.store.events()
                               if e["event"] not in skip],
                    "alerts": sorted((a["key"], a["kind"], plain(a["detail"]))
                                     for a in run.service.store.alerts(open_only=True)),
                    "exposure_halt": plain(run.broker.exposure_halt or ""),
                    "halted": run.broker.halted(), "hand_seen": len(events(run, RP.HAND_SEEN))}


def test_a_raising_evidence_journal_leaves_the_refresh_s_halts_and_alerts_as_they_are(
        tmp_path, monkeypatch):
    quiet = _hand_sale_state(tmp_path / "quiet", monkeypatch, raising=False)
    raised = _hand_sale_state(tmp_path / "raising", monkeypatch, raising=True)
    assert quiet["hand_seen"] == 1 and RP.HAND_HALT in quiet["exposure_halt"]  # the checks acted
    assert RP.HAND_ALERT in {k for k, _, _ in quiet["alerts"]}
    assert raised == quiet


def test_the_refresh_never_journals_the_evidence():
    import inspect
    assert "journal_evidence(" not in inspect.getsource(RP.refresh_exposure_halt)


def _close_with_one_journal_fault(root, monkeypatch, fail: bool, never: str | None = None):
    import sqlite3
    with H.PortfolioRun(root) as run:
        held(run, "target", second=True)
        store, seen = run.service.store, []
        real = store.event

        def event(at, name, **detail):
            if fail and name in RP.EVIDENCE.values():
                seen.append(name)
                if len(seen) == 2 or name == never:  # the second record of the cycle's end, once
                    raise sqlite3.OperationalError("database is locked (invented)")
            return real(at, name, **detail)

        with monkeypatch.context() as m:
            m.setattr(store, "event", event)
            d = close_cycle(run, "tests")
            assert d["status"] == "EXECUTED", d
            left = len(run.broker.evidence_reports)  # put back, for the next call
            run.cycles(2)
        records = [(e["event"], tuple(sorted((k, str(v)) for k, v in e["detail"].items())))
                   for e in run.service.store.events() if e["event"] in RP.EVIDENCE.values()]
        return records, left, events(run, RP.EVIDENCE_PROBLEM)


def test_a_raise_midway_through_the_journaling_loses_no_record_and_journals_none_twice(
        tmp_path, monkeypatch):
    from collections import Counter
    quiet, _, _ = _close_with_one_journal_fault(tmp_path / "quiet", monkeypatch, fail=False)
    faulty, left, problems = _close_with_one_journal_fault(tmp_path / "faulty", monkeypatch,
                                                           fail=True)
    assert left >= 1  # the record that raised and those after it waited for the next call
    assert len(set(faulty)) == len(faulty)  # none journaled twice
    kinds = Counter(name for name, _ in faulty)
    assert kinds == Counter(name for name, _ in quiet) and kinds[CLOSE_READ] >= 1  # none lost
    (noted,) = problems  # the cycle's swallow is not silent: counted, journaled at the next call
    assert noted["counts"] == {"OperationalError": 1}


def test_a_record_that_can_never_be_journaled_holds_back_no_other_and_stays_kept(
        tmp_path, monkeypatch):
    from collections import Counter
    quiet, _, _ = _close_with_one_journal_fault(tmp_path / "quiet", monkeypatch, fail=False)
    faulty, left, problems = _close_with_one_journal_fault(tmp_path / "faulty", monkeypatch,
                                                           fail=True, never=CLOSE_READ)
    expected = Counter(name for name, _ in quiet)
    reads = expected.pop(CLOSE_READ)
    assert reads >= 1 and Counter(name for name, _ in faulty) == expected  # every other journaled
    assert left >= reads  # the close reads kept, not lost: put back for the next call
    assert problems and all(set(p["counts"]) == {"OperationalError"} for p in problems)  # noted
