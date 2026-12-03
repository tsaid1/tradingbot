"""paper-portfolio-1: the review's before-any-campaign items (round 5, section 6 (c))."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# Each item of the reviewer's "Remaining" list, with its test, on the fake SDK session through the
# runtime's own assembly, with the tests' timings. Invented data only.
#
# 1. C7's delivery: the runaway HALT carries, in its own text, every held idea, its contract and
#    its id and its stop as the session last saw it; the PAPER:HALT alert delivers that text every
#    cycle, also when that cycle's refresh did not run (the reconciliation's read failed), and after
#    a restart (the marker). The exposure-halt alert no longer says that protective orders pass
#    while the session is halted.
# 2. The flat idea's skip on a FRESH comparison (the review's round 5, section 2): a flat idea's
#    stop skips the exit's checks only when the ledger's total in the contract, the broker's
#    position the core read in the same set of reads and the campaign journal's implied position
#    agree. His three error cases: a ledger made flat wrongly in this sync (judged: the stale quote
#    keeps the stop, whatever the last record says); a ledger made flat rightly after a lag (the
#    last record not clean: the stop goes); the record surviving a restart (judged).
# 3. The "stop kept" record cleared once that stop is gone (the review's round 5, section 4): the
#    stall sequence, the stop's first pre-cancel read stale (kept, recorded), the core's second
#    request a fresh read (the stop cancelled), then the close's sale refused (the runaway stop),
#    so the idea stays held without that stop: the missing-target alert must not say the stop was
#    kept, and the record forgets it (journaled).
# 4. B-1's core-row branch (the review's round 5, section 1): an own order sent before a restart
#    and absent from the broker's listing altogether (the new process holds nothing of it) counts
#    for the oversell check at the core's row's remaining, because the row's status (a string, as
#    the core stores it) is in the set of the statuses' string values.
# 5. C11, a hard ceiling at the wire (the review's round 1): one frame's notional at most the gross
#    limit widened by the balance tolerance, against the campaign's balance fixed in the journal's
#    header at its start; refused before the count (nothing counted, nothing sent). The rules bound
#    a BUY far below it; a SELL reaches it only at a price five times its entry (the gross limit
#    over the per-market one).
# 6. D2 (the review's round 1): an addition whose idea the ledger does not hold (not found, or
#    flat) is held outright by the sizer with its code, never sized as a fresh opening.
# 7. C8 (the review's round 1): the places on main keyed on paper-runtime-1's binding class or its
#    name, where the portfolio's outcome matters (the list, with every site, is the hand-back's):
#    each binding serves its own experiment only; the session's inputs name the portfolio and its
#    mapping; the staged runner has no plan for it; the references the runtime-1 helper strips of
#    paper-runtime-1's prefix reach it already bare from the session, so its comparisons hold.
#    The banner of scripts/run_service.py: tests/test_pf_run_service_banner.py.
# 8. C9 (the review's round 1, section 7): the runbook items not yet written, in the campaign's
#    runbook: an open FAILURE:broker means nothing is watched; the opening gap; the monthly
#    distribution; TWS's daily restart and weekly login; what the campaign's approval names.
# 5b. C11 on a SELL (the lead's decision: the ceiling stays on both sides): a protective stop the
#    ceiling refuses (the floor's stop placed again after a refused close, made too large at the
#    wire) leaves the idea held without a stop, and the state-based alerts follow as for any other
#    refused stop: the exposure halt naming the idea "missing its stop", and the core's
#    UNPROTECTED_POSITION.
# 10. THE FIRST SESSION'S EVIDENCE (the review's C10; the lead's item 10): every check the first
#    session must measure that PASSES is journaled once, as the check judged it, in the cycle's
#    refresh (never at the decision): the stop's read immediately before its cancel and before a
#    shrink (its age, the limit, the room), the opening's frames against the send deadline (the
#    slack, read just after the check: a few microseconds smaller, conservative). A refused check
#    journals what it journals today and no passing record; paper-runtime-1 writes none of it.
#    The close's own read (the core's check, through a hook of the shared paper coordinator):
#    tests/test_pf_close_read_evidence.py.
# 10a. Attribution (the review's round 6): a stop's read resolves its idea from the core's order
#    rows, so a stop replaced under a new reference before the refresh (the floor, in the same
#    cycle) still names its idea.
# 10c. The read-only command (the review's round 6, section 5): `paper_portfolio_count.py
#    --evidence` prints the evidence records and the package's item events by idea, from the
#    runtime store and the core's journal, opening nothing for writing (run against a copy of the
#    state directory made read-only: nothing changes, nothing is created).
# 11. D6 (the review's round 1): the count's read-only opening and its "any later clean" rule. The
#    runtime's stores keep SQLite's rollback journal (not WAL), so a read-only reader needs a
#    shared lock only, and it waits while the service commits; a round trip counts only when the
#    reconciliation in effect right after its end found agreement, or the broker's read caught up
#    (the first clean one after the end, no fill of any idea in between); never a later clean one
#    after another trade. (The broker's read lagging the stop's fill and catching up still counts:
#    tests/test_pf_route_sdk.py::test_a_round_trip_counts_only_once_the_ledger_and_the_broker_agree.)
# 12. D4 (the review's round 1): the runaway window also counts this session's frames on the
#    monotonic clock, so a jump of the wall clock forward cannot let them out of the window; a jump
#    back makes the journal's times future ones, which count.
# 13. D1 (the review's round 1): the guard's own idea-level bounds on an ADDITION (the idea's
#    notional, its held value at the higher of cost and price, and its risk with the addition at
#    its stop), from the idea the sizer found, handed through the binding to the session; so they
#    no longer rest on the sizer and the gateway alone. An opening is judged as before.
# 14. D5 (the review's round 1): the narrow retry PER IDEA. B's target sells all of B with the
#    broker's group not cancelling B's stop, and the binding's own cancel of it is refused: HALT,
#    naming B's stop. A holds shares with its own stop. The retry judges B's position (the broker's
#    less what A holds in the ledger): zero, so it cancels B's stop; the control, a share the
#    ledger does not explain, keeps the retry withholding as before.
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import _ibkr_fake_tws_orders as F
import pf_harness as H
from test_pf_owner_c7_c12 import _runaway_full
from test_pf_refused_close import (
    alerts,
    close_cycle,
    events,
    held,
    idea_of,
    protective,
    sells,
    step,
)
from test_pf_stale_before_stop_cancel import _invented_ages

from tradingbot.execution.broker import BrokerError
from tradingbot.ibkr_orders import portfolio_binding as PB
from tradingbot.runtime import portfolio as RP


def _idea(run, ref: str) -> str:
    return next(p.idea_id for p in run.service.coordinator.store.positions()
                if (p.stop_ref or "").startswith(f"{ref}."))


# ---------------------------------------------------------------- 1. C7's delivery
def test_the_runaway_halt_s_own_text_names_the_idea_without_a_stop_and_survives(tmp_path,
                                                                                monkeypatch):
    # The runaway stop refuses the close's sale after its netting (the stop and the target
    # cancelled); from the moment the HALT engages the broker's position cannot be read, so that
    # cycle's reconciliation is unreadable and its refresh (the C7 alert) does not run.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, other = held(run, "target", second=True)
        qty, idea = idea_of(run, ref)[0], _idea(run, ref)
        _runaway_full(run, monkeypatch)
        engaged, engage = [], run.broker._engage_halt

        def engage_and_break(*a, **k):
            engaged.append(True)
            return engage(*a, **k)

        positions = run.broker.positions

        def unreadable(*a, **k):
            if engaged:
                raise BrokerError("positions unreadable (invented)")
            return positions(*a, **k)

        monkeypatch.setattr(run.broker, "_engage_halt", engage_and_break)
        monkeypatch.setattr(run.broker, "positions", unreadable)
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED" and sells(run) == [] and engaged
        assert idea_of(run, ref)[0] == qty and protective(run, ref) == []  # held, no stop
        assert RP.RUNAWAY_PROTECTION_ALERT not in alerts(run)  # that cycle's refresh did not run
        mine = (f"idea {idea} in TLT (contract id {F.TLT_CON_ID}) holds {qty}, its stop "
                f"{ref}.STP at ")
        for text in (run.broker.halted(), alerts(run)["PAPER:HALT"]):
            assert "THE HELD SHARES MAY LACK PROTECTION" in text
            assert mine in text and "Verify each position and its working stop in TWS" in text
            part = text[text.index(mine):].split(";")[0]
            assert ": Cancelled" in part, part  # the stop as the session last saw it
            assert f"holds {idea_of(run, other)[0]}" in text  # the protected idea is listed too
        run.restart()  # the marker carries the text into the next process
        run.cycles(2)
        assert mine in alerts(run)["PAPER:HALT"]


def test_the_exposure_alert_says_nothing_passes_while_the_session_is_halted(tmp_path,
                                                                         monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "target", second=True)
        _runaway_full(run, monkeypatch)
        close_cycle(run, "tests")
        assert run.broker.halted() is not None
        text = alerts(run)[RP.EXPOSURE_ALERT]
        assert "still pass" not in text
        assert "the session is also HALTED, so nothing is sent at all" in text


# ---------------------------------------------------------------- 2. the flat skip, fresh
def make_flat(run, monkeypatch, idea: str, *, broker: bool, journal: bool) -> None:
    """The ledger says ``idea`` holds nothing; with ``broker`` the broker's position says so too
    (its shares gone), with ``journal`` the campaign journal's implied position as well."""
    store = run.service.coordinator.store
    qty = int(store.position(idea).quantity)
    real = store.positions
    monkeypatch.setattr(store, "positions", lambda *a, **k: [
        p.model_copy(update={"quantity": 0}) if p.idea_id == idea else p for p in real(*a, **k)])
    if broker:
        run.tws.positions = [(a, s, c, str(Decimal(q) - qty) if c == F.TLT_CON_ID else q)
                             for a, s, c, q in run.tws.positions]
    if journal:
        implied = run.session._portfolio_implied
        monkeypatch.setattr(run.session, "_portfolio_implied", lambda con: implied(con) - qty)


def sync_reads(run) -> None:
    """The core's reads of a sync, in its order: the executions, then the position."""
    run.broker.executions()
    run.broker.positions()


def _flat_case(run):
    ref, _ = held(run, "target", second=True)
    stop = next(p for p in protective(run, ref) if p[0] == "STP")
    return ref, _idea(run, ref), stop


@pytest.mark.parametrize("record", ["clean", "not clean"])
def test_a_ledger_made_flat_wrongly_in_this_sync_is_judged(tmp_path, monkeypatch, record):
    # An execution correction counted twice, say: the ledger says the idea holds nothing, the
    # broker and the campaign journal still hold its shares. Whatever the last record says, the
    # cancel is judged, and the stale quote keeps the stop.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, idea, stop = _flat_case(run)
        last = dict(run.service.store.get(RP.RECONCILED_KEY))
        run.service.store.put(RP.RECONCILED_KEY, {**last, "clean": record == "clean"},
                              datetime.now(UTC))
        make_flat(run, monkeypatch, idea, broker=False, journal=False)
        sync_reads(run)
        _invented_ages(run, [60.0])
        with pytest.raises(BrokerError, match=PB.STALE_AT_CANCEL):
            run.broker.cancel(f"{ref}.STP")
        assert run.tws.orders[stop[3]].working


@pytest.mark.parametrize("journal", [True, False], ids=["all three agree", "the journal differs"])
def test_a_ledger_made_flat_rightly_after_a_lag_skips_the_checks(tmp_path, monkeypatch, journal):
    # A late execution report: the last record was NOT clean (the ledger above the broker); in
    # this sync the ledger, the broker's position and the campaign journal agree that the idea is
    # flat, so its stop goes whatever the quote; the control: the journal still implies the
    # shares, so the cancel is judged and the stale quote keeps the stop.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, idea, stop = _flat_case(run)
        last = dict(run.service.store.get(RP.RECONCILED_KEY))
        run.service.store.put(RP.RECONCILED_KEY, {**last, "clean": False}, datetime.now(UTC))
        make_flat(run, monkeypatch, idea, broker=True, journal=journal)
        sync_reads(run)
        _invented_ages(run, [60.0])
        if journal:
            run.broker.cancel(f"{ref}.STP")
            assert not run.tws.orders[stop[3]].working
        else:
            with pytest.raises(BrokerError, match=PB.STALE_AT_CANCEL):
                run.broker.cancel(f"{ref}.STP")
            assert run.tws.orders[stop[3]].working


@pytest.mark.parametrize("reads", [False, True], ids=["no read yet", "after the sync's reads"])
def test_a_record_that_survives_a_restart_is_not_trusted(tmp_path, monkeypatch, reads):
    # The last record (clean) survives the restart; in the new process the ledger is made flat
    # wrongly. The cancel is judged: before any read of the position in this process there is
    # nothing fresh to compare, and after it the ledger and the broker disagree.
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, idea, stop = _flat_case(run)
        assert run.service.store.get(RP.RECONCILED_KEY)["clean"] is True
        run.restart()
        assert run.service.store.get(RP.RECONCILED_KEY)["clean"] is True
        assert run.broker.positions_read is None
        make_flat(run, monkeypatch, idea, broker=False, journal=False)
        if reads:
            sync_reads(run)
        _invented_ages(run, [60.0])
        with pytest.raises(BrokerError, match=PB.STALE_AT_CANCEL):
            run.broker.cancel(f"{ref}.STP")
        assert run.tws.orders[stop[3]].working


def test_the_position_read_counts_only_within_its_set_of_reads(tmp_path):
    # The core reads the executions first, then the position (a sync, a reconciliation): a read
    # of the executions starts a new set, so the flat skip never compares with an older position.
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "stop", second=False)
        sync_reads(run)
        assert run.broker.positions_read == {F.TLT_CON_ID: Decimal(idea_of_total(run))}
        run.broker.executions()
        assert run.broker.positions_read is None


def idea_of_total(run) -> int:
    return sum(int(p.quantity) for p in run.service.coordinator.store.positions())


# ---------------------------------------------------------------- 3. the "stop kept" record
def test_a_stop_kept_and_then_cancelled_is_never_alerted_as_kept(tmp_path, monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        qty = idea_of(run, ref)[0]
        ages = _invented_ages(run, [0.0, 60.0, 0.0])  # fresh, then stale (kept), then fresh
        _runaway_full(run, monkeypatch)  # the close's sale is refused once the stop is gone
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED" and sells(run) == []
        assert ages[:3] == [0.0, 60.0, 0.0]  # the stall sequence happened
        assert idea_of(run, ref)[0] == qty and protective(run, ref) == []  # held, no stop
        kept = [e["stop_ref"] for e in events(run, RP.STOP_KEPT)]
        assert kept == [f"{ref}.STP"]  # the first request's verdict was recorded
        assert run.service.store.get(RP.STOP_KEPT_KEY) == {}  # and forgotten: the stop is gone
        assert [e["stop_ref"] for e in events(run, RP.STOP_KEPT_CLEARED)] == kept
        text = alerts(run)[RP.TARGET_ALERT]
        assert "so the stop was kept" not in text
        assert "its stop is NOT confirmed" in text


def test_a_stop_kept_and_then_cancelled_in_tws_is_forgotten_by_the_listing(tmp_path):
    # The stop is kept (its pre-cancel read stale at both requests: the close refused, the idea
    # held, the target gone); later the owner cancels that stop in TWS, which the core's journal
    # does not record as its own cancel: the broker's listing alone shows it gone.
    import pf_hand as K
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        _invented_ages(run, [0.0, 60.0])  # fresh before the target's cancel, then stale
        d = close_cycle(run, "tests")
        assert d["status"] != "EXECUTED"
        assert run.service.store.get(RP.STOP_KEPT_KEY).keys() == {f"{ref}.STP"}
        K.cancel_in_tws(run, K.orders_of(run, ref)["STP"])
        run.cycles(1)
        assert run.service.store.get(RP.STOP_KEPT_KEY) == {}
        assert "so the stop was kept" not in alerts(run).get(RP.TARGET_ALERT, "")


# ---------------------------------------------------------------- 4. B-1's core-row branch
def test_an_order_sent_before_a_restart_and_never_listed_counts_from_the_core_s_row(tmp_path):
    # B's stop reduced in TWS and some of B sold by hand; the process restarts and the broker's
    # listing leaves B's target out altogether: the new session has no record of it, so only the
    # core's row can say that it may still sell. Counted from that row the excess is alerted.
    import pf_hand as K
    from test_pf_manual_sale_journal import SOLD
    from test_pf_refused_close import Listing
    from test_pf_round4_fixes import _two

    from tradingbot.execution.broker import OrderStatus
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b, idea_b, held_b = _two(run)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.by_hand(run, SOLD)
        listing = Listing(run)
        listing.omitted.add(b["TGT"])
        run.restart()
        core = run.service.coordinator.store
        target = core.position(idea_b).target_ref
        listed = {o.order_ref: o for o in run.broker.open_orders()}
        assert target not in listed  # absent altogether, not reported UNKNOWN
        assert run.broker.last_seen(target) == "no record of it in this session"
        rows = {r.order_ref: r for r in core.orders()}
        row = rows[target]
        # the core stores the status as the string value; the set holds the string values
        assert type(row.status) is str and row.status == OrderStatus.SUBMITTED.value
        assert row.status in RP._MAY_SELL
        assert all(type(v) is str for v in RP._MAY_SELL)
        assert RP._oversell_left(listed, target, rows) == held_b - row.filled_quantity
        run.cycles(2)
        # counted at its row's remaining; the pair cannot be confirmed (its target is not listed),
        # so both its members count in full: A's stop, B's stop as reduced, B's whole target,
        # against the position after the sale (counted as zero, there would be no excess at all)
        a_held = sum(int(p.quantity) for p in core.positions()) - held_b
        working, position = a_held + (held_b - SOLD) + held_b, a_held + held_b - SOLD
        text = alerts(run)[RP.SELLS_ALERT]
        assert (f"working sales ({working}) exceed the broker's position ({position}) by "
                f"{working - position}") in text
        assert RP.SELLS_HALT in run.broker.exposure_halt


# ---------------------------------------------------------------- 5. C11, the wire's ceiling
def test_the_frame_ceiling_in_terms_of_the_accepted_limits():
    from tradingbot.ibkr_orders import portfolio as PF
    from tradingbot.ibkr_orders.caps import PAPER_PORTFOLIO_1
    rules, b = PAPER_PORTFOLIO_1.portfolio, Decimal(1000000)
    ceiling = PF.frame_ceiling(rules, b)
    assert ceiling == rules.gross_fraction * (1 + rules.balance_tolerance) * b == Decimal(1100000)
    # the largest BUY the rules allow: an idea's whole notional on a balance read at the top of
    # its tolerance; a tenth of the ceiling
    buy = rules.idea_notional_fraction * (1 + rules.balance_tolerance) * b
    assert buy * 10 == ceiling
    # the largest position the rules let a contract hold, at its entry prices; a SELL of all of
    # it reaches the ceiling only at five times those prices
    held = rules.family_notional_fraction * (1 + rules.balance_tolerance) * b
    assert held * 5 == ceiling
    assert PF.frame_ceiling_problem("LMT", 12500, "88", rules, b) is None  # exactly at it
    refused = PF.frame_ceiling_problem("STP", 12500, "88.01", rules, b)
    assert refused.startswith(PF.FRAME_CEILING) and "above the frame's ceiling of 1100000" in refused
    for bad in ((None, 12, "88"), (b, 0, "88"), (b, 12, 0), (b, "x", "88")):
        assert PF.frame_ceiling_problem("LMT", bad[1], bad[2], rules, bad[0]).startswith(
            PF.FRAME_CEILING)  # fails closed


def test_a_frame_above_the_ceiling_is_refused_before_the_count(tmp_path, monkeypatch):
    # The opening's frames made larger after the guard (as a fault in the code between them
    # would): the session's own check at the wire refuses the parent, before the count; nothing
    # reaches the broker and nothing is counted.
    with H.PortfolioRun(tmp_path / "run") as run:
        run.cycles(1)
        real = run.session._proto

        def oversized(p):
            req = real(p)
            if req.order.action == "BUY":
                req.order.totalQuantity = "20000"  # 20,000 at the entry: above 1.1 million
            return req

        monkeypatch.setattr(run.session, "_proto", oversized)
        sent, counted = len(run.tws.requests), len(run.session.journal_entries())
        d = step(run, H.OPEN_A)
        assert d["status"] != "EXECUTED", d
        assert [n for n, _ in run.tws.requests[sent:] if n == "PLACE_ORDER"] == []
        assert len(run.session.journal_entries()) == counted
        assert any("PORTFOLIO_FRAME_ABOVE_CEILING" in str(e.detail)
                   for e in run.service.coordinator.store.journal())  # the core's record says why


# ---------------------------------------------------------------- 6. D2, an addition of no idea
@pytest.mark.parametrize("ledger", ["not found", "flat"])
def test_an_addition_whose_idea_the_ledger_does_not_hold_is_held(tmp_path, monkeypatch, ledger):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "stop", second=False)
        idea = _idea(run, ref)
        store = run.service.coordinator.store
        real = store.position

        def position(idea_id, *a, **k):
            if idea_id != idea:
                return real(idea_id, *a, **k)
            return None if ledger == "not found" else real(idea_id).model_copy(
                update={"quantity": 0})

        real_size = RP.size_openings

        def sizing(service, *a, **k):  # the sizer alone sees the idea missing or flat
            with monkeypatch.context() as m:
                m.setattr(store, "position", position)
                return real_size(service, *a, **k)

        monkeypatch.setattr(RP, "size_openings", sizing)
        sent = len(run.tws.placed())
        d = step(run, H.ADD_A)
        assert d["status"] != "EXECUTED", d
        assert len(run.tws.placed()) == sent  # nothing sent
        (held_,) = [e for e in events(run, RP.SIZE_HELD) if e.get("action") == "ADD"]
        assert held_["code"] == RP.ADD_NOT_HELD, held_


# ---------------------------------------------------------------- 7. C8, the sites keyed on the name
def test_each_binding_serves_its_own_experiment_only():
    from types import SimpleNamespace

    from tradingbot.ibkr_orders import caps as C
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    for cls, other in ((IndexExitPaperBroker, C.PAPER_PORTFOLIO_1),
                       (PB.PortfolioPaperBroker, C.PAPER_RUNTIME_1)):
        with pytest.raises(BrokerError, match=f"{cls.EXPERIMENT.name!r} only"):
            cls(SimpleNamespace(caps=other))


def test_the_session_inputs_name_the_portfolio_and_its_mapping(tmp_path):
    from tradingbot.runtime import paper as P
    with H.PortfolioRun(tmp_path / "run") as run:
        (inputs,) = events(run, "PAPER_SESSION_INPUTS")
        assert inputs["experiment"] == "paper-portfolio-1"
        assert inputs["mapping_sha256"] == P.PORTFOLIO_MAPPING_SHA256 != P.MAPPING_SHA256
        assert run.broker.experiment.name == "paper-portfolio-1"


def test_the_staged_runner_has_no_plan_for_the_portfolio():
    from types import SimpleNamespace

    from tradingbot.ibkr_orders import caps as C
    from tradingbot.ibkr_orders import experiment as X
    with pytest.raises(X.StageRefused, match="no stage plan for experiment 'paper-portfolio-1'"):
        X._plan(SimpleNamespace(experiment=C.PAPER_PORTFOLIO_1))


def test_the_references_reach_the_runtime_1_helper_already_bare(tmp_path):
    # runtime_binding._bare strips paper-runtime-1's prefix only; the session strips each
    # experiment's own prefix from every reference it reports, so for the portfolio the helper
    # changes nothing and the narrow retry's comparisons (what was sent against what was executed
    # or listed) still match.
    from tradingbot.ibkr_orders import caps as C
    from tradingbot.ibkr_orders.runtime_binding import _bare
    with H.PortfolioRun(tmp_path / "run") as run:
        held(run, "stop", second=False)
        execs = run.session.executions()
        sent = [run.broker._sent(oid) for oid in run.session.order_ids()]
        refs = [e.order_ref for e in execs] + [p.order_ref for p in sent if p is not None]
        assert refs and all(r.startswith("TB-") for r in refs)
        assert not any(r.startswith(C.PAPER_PORTFOLIO_1.ref_prefix) for r in refs)
        assert all(_bare(r) == r for r in refs)
        wire = [fo.order.orderRef for fo in run.tws.orders.values()]
        assert wire and all(w.startswith(C.PAPER_PORTFOLIO_1.ref_prefix) for w in wire)


# ---------------------------------------------------------------- 8. C9, the runbook's items
def test_the_campaign_runbook_says_the_reviewer_s_c9_items():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "docs" / "RUNTIME.md").read_text()
    start = text.index("### Running the paper portfolio campaign (runbook)")
    section = " ".join(text[start:text.index("### A sale by hand", start)].split())
    for words in (
            "An open `FAILURE:broker` alert", "means nothing is watched: no reconciliation",
            "no floor's stop placed again",
            "otherwise the broker's own one-cancels-all group is all that cancels it",
            "Watch the session's orders and positions in TWS until the alert clears",
            "A stock stop works in regular hours only",
            "the stop then triggers at the open as a market sale",
            "pays a distribution every month", "the net liquidation moves",
            "TWS restarts itself once a day", "once a week it asks for a full login",
            "Set the daily restart outside the regular session",
            "log in before the open on that day",
            "the build record", "`PAPER_SESSION_INPUTS`", "`PORTFOLIO_MAPPING_SHA256`",
            "`approved = true` with the placeholder approver",
            "the campaign's balance recorded in the journal's header",
            "`max_quote_age_seconds`", "`cadence_seconds`", "`lookup_horizon_seconds`",
            "so that they never bind before the rules"):
        assert words in section, words


# ---------------------------------------------------------------- 5b. C11, a stop the ceiling refuses
def test_a_stop_the_ceiling_refuses_raises_the_state_based_alerts(tmp_path, monkeypatch):
    from test_pf_refused_close import BadQuotes
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, other = held(run, "target", second=True)
        qty, idea = idea_of(run, ref)[0], _idea(run, ref)
        stop_id = next(fo.order_id for fo in run.tws.orders.values()
                       if fo.order.orderRef.endswith(f"{ref}.STP"))
        bad = BadQuotes(run, product=False)
        cancel = run.session.cancel

        def then_bad(order_id, *a, **k):
            if order_id == stop_id:
                bad.on = True  # the close's price after the cancels is unusable: refused
            return cancel(order_id, *a, **k)

        real = run.session._proto

        def oversized_stop(p):  # the floor's stop placed again, made too large at the wire
            req = real(p)
            if req.order.orderType == "STP" and not req.order.parentId:
                req.order.totalQuantity = "100000"
            return req

        monkeypatch.setattr(run.session, "cancel", then_bad)
        monkeypatch.setattr(run.session, "_proto", oversized_stop)
        placed = len(run.tws.placed())
        d = close_cycle(run, "tests")
        bad.off()
        run.cycles(1)
        assert d["status"] != "EXECUTED" and sells(run) == []
        assert len(run.tws.placed()) == placed  # the stop placed again never left
        assert any("PORTFOLIO_FRAME_ABOVE_CEILING" in str(e.detail)
                   for e in run.service.coordinator.store.journal())
        assert idea_of(run, ref)[0] == qty and protective(run, ref) == []  # held, no stop
        assert f"idea {idea} holds {qty}: missing its stop" in alerts(run)[RP.EXPOSURE_ALERT]
        assert any(e.kind == "UNPROTECTED_POSITION" and e.idea_id == idea
                   for e in run.service.coordinator.store.exceptions(open_only=True))
        assert protective(run, other)  # the other idea keeps its stop


# ---------------------------------------------------------------- 10. the first session's evidence
def _evidence(run, kind: str) -> list[dict]:
    return events(run, RP.EVIDENCE[kind])


def test_each_passing_pre_cancel_read_is_journaled_once_as_judged(tmp_path):
    from tradingbot.ibkr_orders import caps as C
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        idea = _idea(run, ref)
        _invented_ages(run, [1.25])  # every judged read is 1.25 s old
        d = close_cycle(run, "tests")
        run.cycles(3)  # later refreshes journal nothing more
        assert d["status"] == "EXECUTED", d
        recs = _evidence(run, "STOP_CANCEL_READ")
        assert len(recs) == 2  # the stop's check before the target's cancel, and before its own
        limit = float(H.POLICY["max_quote_age_seconds"])
        for r in recs:
            assert (r["idea_id"], r["order_ref"], r["symbol"]) == (idea, f"{ref}.STP", "TLT")
            assert r["con_id"] == F.TLT_CON_ID and r["age_seconds"] == 1.25
            assert r["limit_seconds"] == limit and r["room_seconds"] == limit - 1.25
        assert _evidence(run, "STOP_SHRINK_READ") == []
        assert C.PAPER_PORTFOLIO_1.name == run.broker.experiment.name


def test_a_refused_check_journals_what_it_did_and_no_passing_record(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        _invented_ages(run, [0.5, 60.0])  # the first check passes, the stop's own is refused
        d = close_cycle(run, "tests")
        run.cycles(1)
        assert d["status"] != "EXECUTED"
        assert [r["age_seconds"] for r in _evidence(run, "STOP_CANCEL_READ")] == [0.5]
        kept = events(run, RP.STOP_KEPT)  # each refusal journaled as today (the core asks twice)
        assert kept and all(k["stop_ref"] == f"{ref}.STP" and "60.000 s old" in k["why"]
                            for k in kept)


def test_a_passing_pre_shrink_read_is_journaled_once(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        _invented_ages(run, [0.75])
        d = step(run, H.REDUCE_A, cycles=2)
        assert d["status"] == "EXECUTED", d
        (r,) = _evidence(run, "STOP_SHRINK_READ")
        assert r["order_ref"] == f"{ref}.STP" and r["idea_id"] == _idea(run, ref)
        assert r["age_seconds"] == 0.75


def test_each_frame_of_an_opening_journals_its_slack_once(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        run.cycles(1)
        d = step(run, H.OPEN_B)  # a bracket: the buy, its stop, its target
        run.cycles(2)
        assert d["status"] == "EXECUTED", d
        recs = _evidence(run, "OPENING_SLACK")
        assert [r["frame"] for r in recs] == ["BUY LMT", "SELL STP", "SELL LMT"]
        ref = recs[0]["order_ref"]
        idea = _idea(run, ref)
        for r in recs:
            assert r["idea_id"] == idea and r["symbol"] == "TLT" and r["con_id"] == F.TLT_CON_ID
            assert r["slack_ms_measured_after_the_check"] > 0
            assert r["deadline"] == recs[0]["deadline"] and r["deadline_why"]
        assert recs[-1]["slack_ms_measured_after_the_check"] <= recs[0][
            "slack_ms_measured_after_the_check"]  # the last frame leaves last


def test_paper_runtime_1_s_binding_keeps_no_evidence():
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    assert not hasattr(IndexExitPaperBroker, "take_evidence_reports")
    service = type("S", (), {"broker": object()})()
    RP.journal_evidence(service, None)  # nothing to take: returns without a write


def test_a_stop_read_whose_stop_was_replaced_before_the_refresh_names_its_idea(tmp_path,
                                                                             monkeypatch):
    # The close's reads before its cancels pass; after the stop's cancel the price is unusable, so
    # the close is refused and the floor places the stop again under a new reference, in the same
    # cycle, before the refresh journals the records of the old stop's reads.
    from test_pf_refused_close import BadQuotes
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        idea = _idea(run, ref)
        stop_id = next(fo.order_id for fo in run.tws.orders.values()
                       if fo.order.orderRef.endswith(f"{ref}.STP"))
        bad = BadQuotes(run, product=False)
        cancel = run.session.cancel

        def then_bad(order_id, *a, **k):
            if order_id == stop_id:
                bad.on = True
            return cancel(order_id, *a, **k)

        monkeypatch.setattr(run.session, "cancel", then_bad)
        _invented_ages(run, [0.5])
        d = close_cycle(run, "tests")
        bad.off()
        assert d["status"] != "EXECUTED"
        pos = run.service.coordinator.store.position(idea)
        assert pos.stop_ref != f"{ref}.STP"  # placed again under a new reference
        recs = _evidence(run, "STOP_CANCEL_READ")
        assert recs and all(r["order_ref"] == f"{ref}.STP" and r["idea_id"] == idea
                            for r in recs)


# ---------------------------------------------------------------- 10c. the read-only command
def test_the_evidence_command_prints_by_idea_and_opens_nothing_for_writing(tmp_path):
    import hashlib
    import json
    import os
    import shutil
    import stat
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    with H.PortfolioRun(tmp_path / "run") as run:
        ref, _ = held(run, "target", second=True)
        idea = _idea(run, ref)
        _invented_ages(run, [0.5])
        assert close_cycle(run, "tests")["status"] == "EXECUTED"
        run.cycles(1)
    copy = tmp_path / "copy"
    shutil.copytree(tmp_path / "run" / "state", copy)
    files = sorted(p for p in copy.rglob("*") if p.is_file())

    def seal():
        return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in sorted(copy.rglob("*")) if p.is_file()}

    before = seal()
    for p in files:
        p.chmod(stat.S_IRUSR)
    copy.chmod(stat.S_IRUSR | stat.S_IXUSR)  # nothing can be written or created there
    env = {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        outs = [subprocess.run([sys.executable, str(root / "scripts" / "paper_portfolio_count.py"),
                                "--state-dir", str(copy), "--evidence", *extra],
                               env=env, capture_output=True, text=True, check=False, timeout=120)
                for extra in ([], ["--json"])]
    finally:
        copy.chmod(stat.S_IRWXU)
        for p in files:
            p.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert all(o.returncode == 0 for o in outs), [o.stderr for o in outs]
    assert seal() == before  # nothing changed, nothing created
    text, report = outs[0].stdout, json.loads(outs[1].stdout)
    assert f"idea {idea}" in text and "the session" in text
    for name in ("PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ", "PAPER_PORTFOLIO_EVIDENCE_STOP_CANCEL_READ",
                 "PAPER_PORTFOLIO_EVIDENCE_OPENING_SLACK", "PAPER_SESSION_INPUTS",
                 "EXIT_PRICED_AFTER_NETTING", "PROTECTIVE_CANCELLED"):
        assert name in text, name
    mine = [r["event"] for r in report[idea]]
    assert mine.count("PAPER_PORTFOLIO_EVIDENCE_CLOSE_READ") == 2
    assert all(r["at"] <= s["at"] for r, s in zip(report[idea], report[idea][1:], strict=False))


# ---------------------------------------------------------------- 11. D6, the count's reading
def _round_trip(tmp_path):
    root = tmp_path / "run"
    with H.PortfolioRun(root) as run:
        assert step(run, H.OPEN_A)["status"] == "EXECUTED"
        run.cycles(3)
        assert step(run, H.CLOSE, cycles=3)["status"] == "EXECUTED"
    return root / "state"


def test_the_stores_keep_the_rollback_journal_and_the_count_reads_them_read_only(tmp_path):
    import sqlite3
    state = _round_trip(tmp_path)
    for name in ("runtime.sqlite3", "execution.sqlite3"):
        conn = sqlite3.connect(f"file:{state / name}?mode=ro", uri=True)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete", name
        finally:
            conn.close()
    assert RP.count_round_trips(state)["completed"] == 1


def test_the_count_waits_while_the_service_commits(tmp_path):
    import sqlite3
    import threading
    import time
    state = _round_trip(tmp_path)
    lock = sqlite3.connect(state / "runtime.sqlite3", isolation_level=None,
                           check_same_thread=False)
    lock.execute("BEGIN EXCLUSIVE")  # the service in the middle of a commit
    release = threading.Timer(0.5, lambda: lock.execute("COMMIT"))
    release.start()
    started = time.monotonic()
    try:
        assert RP.count_round_trips(state)["completed"] == 1
    finally:
        release.join()
        lock.close()
    assert time.monotonic() - started >= 0.4  # it waited for the commit, it did not fail


def test_a_later_clean_reconciliation_counts_only_when_no_trade_came_between(tmp_path):
    import json
    import shutil
    import sqlite3
    from datetime import timedelta
    state = _round_trip(tmp_path)
    assert RP.count_round_trips(state)["completed"] == 1  # the control
    ex = sqlite3.connect(state / "execution.sqlite3")
    end = max(datetime.fromisoformat(r[0]) for r in ex.execute(
        "SELECT executed_at FROM exec_fills WHERE role != 'ENTRY'"))
    ex.close()
    rt = sqlite3.connect(state / "runtime.sqlite3")
    with rt:
        rows = rt.execute("SELECT seq, at, detail FROM service_events WHERE event=? ORDER BY seq",
                          (RP.RECONCILED,)).fetchall()
        first = next(r for r in rows if datetime.fromisoformat(r[1]) >= end)
        detail = {**json.loads(first[2]), "clean": False}  # the first after the end disagreed
        rt.execute("UPDATE service_events SET detail=? WHERE seq=?",
                   (json.dumps(detail), first[0]))
        later = datetime.fromisoformat(rows[-1][1]) + timedelta(hours=1)
        rt.execute("INSERT INTO service_events (at, event, detail) VALUES (?, ?, ?)",
                   (later.isoformat(), RP.RECONCILED, json.dumps({**detail, "clean": True})))
    rt.close()
    # nothing traded in between: the broker's read caught up, the round trip counts
    assert RP.count_round_trips(state)["completed"] == 1
    traded = tmp_path / "traded"
    shutil.copytree(state, traded)
    ex = sqlite3.connect(traded / "execution.sqlite3")
    with ex:  # another idea's fill between the disagreement and the clean reconciliation
        ex.execute("INSERT INTO exec_fills (exec_id, order_ref, idea_id, role, side, quantity, "
                   "price, executed_at) VALUES ('invented.1', 'TB-invented.ENT', 'invented', "
                   "'ENTRY', 'BUY', 12, '100', ?)", ((later - timedelta(minutes=30)).isoformat(),))
    ex.close()
    assert RP.count_round_trips(traded)["completed"] == 0
    still = [i for i in RP.count_round_trips(traded)["ideas"] if i["completed"] is False]
    assert still, RP.count_round_trips(traded)


# ---------------------------------------------------------------- 12. D4, the runaway's clocks
def test_the_runaway_window_counts_this_session_s_frames_on_the_monotonic_clock():
    from tradingbot.ibkr_orders import portfolio as PF
    from tradingbot.ibkr_orders.caps import PAPER_PORTFOLIO_1
    rules, now = PAPER_PORTFOLIO_1.portfolio, datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    old = [(now.replace(minute=0) - timedelta(minutes=2)).isoformat()] * 20  # the wall jumped on
    assert PF.runaway_problem(rules, old, now) is None  # by the wall clock alone: out of window
    refused = PF.runaway_problem(rules, old, now, sent_monotonic=[100.0] * 20,
                                 monotonic_at=130.0)  # 30 s ago by the monotonic clock
    assert refused and refused.startswith(PF.RUNAWAY) and "21 submissions in 60 seconds" in refused
    future = [(now + timedelta(minutes=5)).isoformat()] * 20  # the wall clock went back
    assert PF.runaway_problem(rules, future, now) is not None


def test_a_wall_clock_jump_forward_does_not_let_the_session_pass_the_runaway_stop(tmp_path,
                                                                                monkeypatch):
    import time
    with H.PortfolioRun(tmp_path / "run") as run:
        run.cycles(1)
        s = run.session
        real = s.journal_entries
        two_minutes_ago = (PB.datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        monkeypatch.setattr(s, "journal_entries", lambda: (
            *real(), *({"at": two_minutes_ago} for _ in range(20))))  # out of window by the wall
        s.order_events.extend({"event": "SENT_PLACE", "mono": time.monotonic(), "order_id": -1}
                              for _ in range(20))  # but sent in this session within the minute
        sent = len(run.tws.placed())
        d = step(run, H.OPEN_A)  # an opening: the 21st submission
        assert d["status"] != "EXECUTED", d
        assert len(run.tws.placed()) == sent and run.broker.halted() is not None


# ---------------------------------------------------------------- 13. D1, the guard's idea bounds
def _add(idea, qty, limit="100"):
    from dataclasses import replace

    from test_pf_rules import GOOD, buy, ctx

    from tradingbot.ibkr_orders.guard import order_guard
    return order_guard(buy(qty=qty, limit=limit), ctx(portfolio=replace(GOOD, idea=idea)))


def test_the_guard_bounds_an_addition_s_idea_notional():
    from tradingbot.ibkr_orders.guard import ALLOW, PortfolioIdea, RefusalReason
    # a tenth of one million: 600 held at 100 and 400 more at 100 pass; 401 do not (the stop
    # close below, so that the risk stays far inside its own bound)
    idea = PortfolioIdea(held=Decimal(600), avg_price=Decimal(100), stop_price=Decimal("99.9"))
    assert _add(idea, 400) is ALLOW
    refused = _add(idea, 401)
    assert refused.reason == RefusalReason.NOTIONAL_CAP and "the idea's 600 held" in refused.detail
    # the held value at the higher of its cost and the price: 200 held at 110 and 780 more at 100
    # pass; 781 do not
    dearer = PortfolioIdea(held=Decimal(200), avg_price=Decimal(110), stop_price=Decimal("99.9"))
    assert _add(dearer, 780) is ALLOW and _add(dearer, 781).reason == RefusalReason.NOTIONAL_CAP


def test_the_guard_bounds_an_addition_s_idea_risk():
    from tradingbot.ibkr_orders.guard import ALLOW, PortfolioIdea, RefusalReason
    # a quarter of one percent of one million, 2500: 300 held at 100 above a stop at 96 (1200)
    # and 325 more at 100 (1300) pass; 326 do not
    idea = PortfolioIdea(held=Decimal(300), avg_price=Decimal(100), stop_price=Decimal(96))
    assert _add(idea, 325) is ALLOW
    refused = _add(idea, 326)
    assert refused.reason == RefusalReason.RISK_CAP and "the idea's risk" in refused.detail
    for stop_price in (None, Decimal(100), Decimal(101)):  # no stop, or not below: undefined
        bad = PortfolioIdea(held=Decimal(300), avg_price=Decimal(100), stop_price=stop_price)
        assert _add(bad, 1).reason == RefusalReason.RISK_CAP


def test_the_sizer_s_idea_reaches_the_guard_for_an_addition(tmp_path, monkeypatch):
    # The idea the sizer found is handed to the guard: made ten times larger on its way, the
    # addition is refused by the guard's own bound, and nothing is sent; the control executes.
    for inflated in (False, True):
        with H.PortfolioRun(tmp_path / f"run-{inflated}") as run:
            assert step(run, H.OPEN_A)["status"] == "EXECUTED"
            run.cycles(3)
            assert step(run, H.RAISE_A)["status"] == "EXECUTED"  # less risk: room to add
            run.cycles(3)
            real = run.broker.record_size

            def record(ref, units, report, idea=None, _real=real, _inflate=inflated):
                if idea is not None and _inflate:
                    idea = (idea[0] * 10, idea[1], idea[2])
                return _real(ref, units, report, idea=idea)

            monkeypatch.setattr(run.broker, "record_size", record)
            sent = len(run.tws.placed())
            d = step(run, H.ADD_A, cycles=2)
            monkeypatch.undo()
            ideas = list(run.broker.sized_ideas.values())
            assert len(ideas) == 1 and ideas[0].held > 0
            if inflated:
                assert d["status"] != "EXECUTED" and len(run.tws.placed()) == sent
                assert any("the idea's" in str(e.detail)
                           for e in run.service.coordinator.store.journal())
            else:
                assert d["status"] == "EXECUTED", d


# ---------------------------------------------------------------- 14. D5, the narrow retry per idea
def _halted_on_b_s_stop(run, monkeypatch, refusals: int, unexplained: int = 0):
    from _ibkr_fake_tws import error_frame

    from tradingbot.ibkr_orders import runtime_binding as RB
    monkeypatch.setattr(RB, "HALT_RETRY_SECONDS", 0.5)
    ref, other = held(run, "target", second=True)
    run.tws.positions = [(a, s, c, str(Decimal(q) + unexplained))
                         for a, s, c, q in run.tws.positions]  # a share no idea explains
    orders = {fo.order.orderType: fo.order_id for fo in run.tws.orders.values()
              if fo.working and f"{ref}." in fo.order.orderRef}
    stop_b, target_b = orders["STP"], orders["LMT"]
    real, refused = run.tws.on["CANCEL_ORDER"], []

    def cancel(s, conn, req):
        if req.orderId == stop_b and len(refused) < refusals:
            refused.append(req.orderId)
            conn.push(error_frame(req.orderId, 10148, f"OrderId {req.orderId} that needs to be "
                                                      "cancelled cannot be cancelled"))
            return None
        return real(s, conn, req)

    run.tws.on["CANCEL_ORDER"] = cancel
    with monkeypatch.context() as m:  # the broker's group does not cancel B's stop
        m.setattr(run.tws, "children", lambda *a, **k: [])
        run.tws.fill(target_b, run.tws.orders[target_b].order.totalQuantity)
    run.cycle()
    assert run.broker.halted() is not None
    return ref, other, stop_b


def _retries(run) -> list[dict]:
    return [e["detail"] for e in run.service.store.events()
            if e["event"] in ("PAPER_HALT_RETRY", "PAPER_HALT_RETRY_ENDED")]


def test_the_narrow_retry_cancels_the_sold_idea_s_sibling_while_another_idea_holds(
        tmp_path, monkeypatch):
    import time
    with H.PortfolioRun(tmp_path / "run") as run:
        _, other, stop_b = _halted_on_b_s_stop(run, monkeypatch, refusals=2)
        a_stop = [p for p in protective(run, other) if p[0] == "STP"]
        run.service._paper_wait(5.0, time.sleep)
        run.cycle()
        outcomes = [r.get("outcome") for r in _retries(run)]
        assert outcomes and outcomes[-1] == "CANCELLED", _retries(run)
        assert run.tws.orders[stop_b].status == "Cancelled"
        assert [p for p in protective(run, other) if p[0] == "STP"] == a_stop  # A untouched
        judged = _retries(run)[-1]["read_before"]
        assert judged["position"] == "0" and Decimal(judged["position_of_other_ideas"]) > 0


def test_a_share_the_ledger_does_not_explain_keeps_the_retry_withholding(tmp_path, monkeypatch):
    import time
    with H.PortfolioRun(tmp_path / "run") as run:
        _, _, stop_b = _halted_on_b_s_stop(run, monkeypatch, refusals=2, unexplained=12)
        run.service._paper_wait(3.0, time.sleep)
        run.cycle()
        assert all(r.get("outcome") is None for r in _retries(run))
        assert run.tws.orders[stop_b].working  # withheld: the broker holds what no idea explains


def test_the_retry_s_idea_position_is_zero_only_when_its_exit_sold_all_and_the_rest_agrees(
        tmp_path, monkeypatch):
    # The decision itself, on the binding, with the reads made to answer as each case needs.
    from types import SimpleNamespace

    from tradingbot.ibkr_orders import runtime_binding as RB
    with H.PortfolioRun(tmp_path / "run") as run:
        run.cycles(1)
        b = run.broker
        named = {"order_ref": "TB-b.STP", "order_id": 31, "filled_id": 32}
        cases = [  # (the idea holds, the others hold, the broker's position, its exit sold, zero?)
            (1128, 948, 948, 1128, True),  # sold everything; the rest agrees
            (1128, 948, 948, 500, False),  # its exit sold part only: something else sold the rest
            (1128, 948, 960, 1128, False),  # the broker holds a share no idea explains
            (0, 948, 948, 0, True),  # the ledger already flat: its stop protects nothing
        ]
        for mine, others, position, sold, zero in cases:
            monkeypatch.setattr(RB.IndexExitPaperBroker, "_named_state",
                                lambda self, r, p=position: {"position": str(p)})
            monkeypatch.setattr(b, "idea_holdings",
                                lambda ref, m=mine, o=others: (Decimal(m), Decimal(o)))
            monkeypatch.setattr(b._s, "executions", lambda s=sold: [SimpleNamespace(
                order_id=32, side="SELL", shares=Decimal(s))])
            state = b._named_state(named)
            assert (state["position"] == "0") is zero, (mine, others, position, sold, state)
        monkeypatch.setattr(RB.IndexExitPaperBroker, "_named_state",
                            lambda self, r: {"read_error": "invented"})
        assert b._named_state(named) == {"read_error": "invented"}
