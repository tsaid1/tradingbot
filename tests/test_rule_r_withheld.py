"""Rule R: the withheld exit, the later publisher close beside it, and the one alert."""

# (Comments, not strings: tests/_decision_corpus.py reads every string literal as a post.)
#
# DECIDED 61, decisions 1, 5 and 6, with DECIDED 62, point 3, default exit mode only:
# * after a lost acknowledgement no second order is ever sent under the same ref; "not found"
#   is held back like an unconfirmed cancel; the cancel is still asked (three times at most);
#   an exit never submitted (attempts 0) is still sent once;
# * a later publisher exit that, with an exit of unknown outcome, could exceed what the idea
#   holds is refused with the owner's alert (held, without a working stop, the unresolved ref
#   with its unfilled quantity, the release by its phrase);
# * case D (the exit's execution shown, its row not) and the frozen settlement journal once per
#   change; one durable alert for held shares without a working stop (a resting exit is no
#   cover), opened on the first cycle that finds the state, kept without a second record or
#   notification across reads and restarts.
#
# SimBroker (strict), invented ticker and levels, the runtime's mock market, no network.

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

import pytest
from runtime_harness import CLOSE as RT_CLOSE
from runtime_harness import ENTRY as RT_ENTRY
from runtime_harness import Runtime, post
from test_exit_resend_hidden_original import (
    BOUNDED,
    REF,
    World,
    action,
    count,
    cycle,
    harness,
    held,
    kinds,
    lost_ack_close,
    opened,
    quote_now,
    stop_or_alert,
    stops_now,
)

from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement
from tradingbot.execution.coordinator import (
    EXIT_NOT_RESENT,
    EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
    HELD_WITHOUT_WORKING_STOP,
    RESEND_CANCEL_ATTEMPTS,
    RESEND_CANCEL_REQUESTED,
    UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
    UNPROTECTED_POSITION,
    WITHOUT_STOP_KINDS,
    WITHOUT_STOP_TEXT_CHANGED,
    BrokerUnreadable,
    order_ref_for,
)
from tradingbot.execution.sim_broker import SimBroker, SimulatedCrash
from tradingbot.execution.store import ExecutionStore, IntentState
from tradingbot.models import Action

# ------------------------------------------------------------------ R1: never a second order


def test_r1_not_found_is_held_back_like_an_unconfirmed_cancel(tmp_path):
    """The residual broker hides the live close and answers each cancel "not found". Rule R:
    each answer is journaled NOT_FOUND and nothing is sent; the cancel is asked three times (each
    after a new run of no-trace lookups over the settle period), then EXIT_NOT_RESENT once and
    silence; one order ever existed under the ref."""
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    lost_ack_close(h, w)
    for _ in range(12):
        cycle(h)
    results = [e.detail["result"] for e in h.coord.store.journal(REF)
               if e.event == "RESEND_CANCEL_RESULT"]
    assert results == ["NOT_FOUND"] * RESEND_CANCEL_ATTEMPTS
    assert count(h, EXIT_NOT_RESENT) == 1 and count(h, "NO_TRACE_AT_BROKER") == 0
    assert len(SimBroker.orders_with_ref(h.broker, REF)) == 1 and count(h, "SUBMIT") == 1
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED and held(h) == 2
    before = len(h.coord.store.journal())
    for _ in range(30):
        cycle(h)
    assert len(h.coord.store.journal()) == before
    h.coord.close()


def test_r1_an_exit_never_submitted_is_still_sent_once(tmp_path):
    """The process died between the write-ahead record and the request (attempts 0): the next
    recovery sends it once (nothing can be at the broker), and it fills."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    ref = h.record_never_sent("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert h.coord.intent(ref).attempts == 0
    quote_now(h)
    cycle(h)
    assert h.coord.intent(ref).state == IntentState.FILLED and held(h) == 0
    assert len(SimBroker.orders_with_ref(h.broker, ref)) == 1
    h.coord.close()


def test_r1_counted_but_never_sent_is_never_sent_again(tmp_path, monkeypatch):
    """The process died after the attempt was counted and before the request: nobody can tell
    whether it left, so rule R holds it: never sent, the cancel asked, the record and the alert
    open."""
    real = ExecutionStore.mark_submitted
    armed = {"on": True}

    def mark(self, order_ref, at):
        real(self, order_ref, at)
        if armed["on"] and order_ref == REF:
            armed["on"] = False
            raise SimulatedCrash("invented: the process dies after counting the attempt")

    monkeypatch.setattr(ExecutionStore, "mark_submitted", mark)
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    with pytest.raises(SimulatedCrash):
        h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    w.restart()
    for _ in range(4):
        cycle(h)
    assert h.coord.intent(REF).attempts == 1 and not SimBroker.orders_with_ref(h.broker, REF)
    assert count(h, RESEND_CANCEL_REQUESTED) == 1
    assert sorted(kinds(h)) == [HELD_WITHOUT_WORKING_STOP, UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    h.coord.close()


@pytest.mark.parametrize("evidence", ["listed", "filled"])
def test_r1_the_original_counts_until_the_broker_shows_it(tmp_path, evidence):
    """The withheld close counts as committed (no stop beside it) until the broker's evidence:
    ``listed`` (adopted working: its record resolves; it rests, so the alert for the 2 without a
    stop stays until it fills) or ``filled`` (its fills cover it: flat, everything resolves)."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(4):
        cycle(h)
        assert stops_now(h) == []
    assert UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h)
    if evidence == "filled":
        w.fill(w.original().broker_order_id)
    w.hidden.clear()
    cycle(h)
    if evidence == "listed":
        assert h.coord.intent(REF).state == IntentState.WORKING
        assert kinds(h) == [HELD_WITHOUT_WORKING_STOP]
        w.fill(w.original().broker_order_id)
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.FILLED and held(h) == 0 and not kinds(h)
    h.coord.close()


# ------------------------------------------------------------------ R3: the later publisher close


@pytest.mark.parametrize("kind", [Action.CLOSE, Action.REDUCE])
def test_r3_a_later_close_beside_an_exit_of_unknown_outcome_is_refused_with_the_alert(
        tmp_path, kind):
    """The publisher's next close arrives while the first exit's outcome is unknown: refused
    (UNCONFIRMED_EXIT_WOULD_OVERCOMMIT: before rule R only the plain EXIT_EXCEEDS_UNCOMMITTED_
    POSITION, with no alert), and the owner's alert opens at once. Its text: what is held and
    without a working stop, the unresolved ref with its unfilled quantity, what a hand sale
    risks, and the release by its exact phrase."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    h.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    kw = {"fraction": "0.5"} if kind == Action.REDUCE else {}
    h.execute("c1", action("close1", kind, idea="p1:open", **kw))
    cycle(h)
    quote_now(h)
    late = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert late.state == IntentState.REFUSED
    unfilled = 2 if kind == Action.CLOSE else 1
    assert f"UNCONFIRMED_EXIT_WOULD_OVERCOMMIT:{REF}={unfilled}+2>2" in late.reasons
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind == EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    without = 2 - (0 if kind == Action.CLOSE else 1)
    assert alert.detail.startswith(f"{without} of 2 ZZQ held by p1:open WITHOUT a working stop.")
    assert f"Unresolved order: {REF} ({unfilled} unfilled; its outcome is unknown" in alert.detail
    assert f"RELEASE {REF} ABSENT_AT_BROKER_ALL_CLIENTS" in alert.detail
    assert f"short by up to {unfilled}" in alert.detail
    assert cat.action_for(EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT)[0] == cat.EVIDENCE
    for _ in range(3):  # it stays while the exit of unknown outcome counts
        cycle(h)
    assert EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT in kinds(h)
    h.coord.close()


def test_r3_normal_processing_resumes_on_broker_evidence(tmp_path):
    """The refusal holds while the first close may still work; once the broker shows it ended
    (cancelled by hand, its row shown) the stop comes back and, the later publisher close having
    been refused (never sent), the first close's one replacement goes and closes the position
    (the owner's DECIDED 66; before: SUPERSEDED, no replacement, the stop kept); the refused
    close's alert resolves, the refused close is never sent, and the publisher's NEXT close finds
    the idea flat: nothing is sent for it."""
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    lost_ack_close(h, w)
    w.cancel_mode = "fail"
    for _ in range(3):
        cycle(h)
    quote_now(h)
    assert h.execute("c9", action("close9", Action.CLOSE, idea="p1:open")).state \
        == IntentState.REFUSED
    w.cancel_mode = None
    h.broker.cancel(REF)
    quote_now(h)
    cycle(h)
    rref = REF + ".R1"
    assert len(h.broker.orders_with_ref(rref)) == 1 and held(h) == 0
    assert h.coord.intent(rref).state == IntentState.FILLED
    assert EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT not in kinds(h) and not stops_now(h)
    late = h.coord.intent(order_ref_for("c9", 1, "close9"))
    assert late.state == IntentState.REFUSED and not h.broker.orders_with_ref(late.order_ref)
    quote_now(h)
    nxt = h.execute("c10", action("close10", Action.CLOSE, idea="p1:open"))
    assert nxt.state == IntentState.REFUSED and not h.broker.orders_with_ref(nxt.order_ref)
    assert len(h.broker.orders_with_ref(REF)) == 1
    h.coord.close()


# ------------------------------------------------------------------ R4: journal once, one alert


def _reads(h) -> dict:
    """Count the broker reads (open orders, executions, completed orders, positions)."""
    n = {"reads": 0}
    for name in ("open_orders", "executions", "completed_orders", "positions"):
        real = getattr(h.broker, name)

        def wrapped(*a, _real=real, **k):
            n["reads"] += 1
            return _real(*a, **k)
        setattr(h.broker, name, wrapped)
    return n


def test_r4_case_d_journals_once_and_reads_no_more_than_a_quiet_cycle(tmp_path):
    """Proof P2, case D: the close's own execution is shown (1 of 2), its order row is not.
    Before: ADOPTED_FROM_BROKER and EXIT_STATE_UNKNOWN every cycle, an extra full sync each time
    (about twice the reads), and no record. Now: those rows once, then nothing per cycle and the
    reads of a quiet cycle; the alert for the 1 held without a stop opens on the first cycle and
    names the 1 the hidden remainder may still sell. A new execution is still seen at once."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.fill(w.original().broker_order_id, 1)
    ex = SimBroker.executions  # its executions shown, its row hidden (proof P2, case D)
    h.broker.executions = lambda since=None: list(ex(h.broker, since))
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == HELD_WITHOUT_WORKING_STOP]
    assert rec.detail.startswith("1 of 1 ZZQ held by p1:open WITHOUT a working stop")
    assert f"1 may still be sold by: {REF} (1 unfilled, outcome unknown" in rec.detail
    for _ in range(3):
        cycle(h)
    n = _reads(h)
    rows = len(h.coord.store.journal())
    per = []
    for _ in range(20):
        before = n["reads"]
        cycle(h)
        per.append(n["reads"] - before)
    assert len(h.coord.store.journal()) == rows  # nothing journaled while nothing changes
    assert count(h, "ADOPTED_FROM_BROKER") == 1 and count(h, "EXIT_STATE_UNKNOWN") == 1
    assert len(set(per)) == 1
    quiet = harness(tmp_path / "quiet")
    qw = World(quiet)
    opened(quiet)
    lost_ack_close(quiet, qw)
    for _ in range(12):
        cycle(quiet)
    qn = _reads(quiet)
    cycle(quiet)
    assert per[0] <= qn["reads"], (per[0], qn["reads"])
    w.fill(w.original().broker_order_id)  # the rest fills, its execution shown: seen at once
    cycle(h)
    assert h.coord.intent(REF).state == IntentState.FILLED and held(h) == 0 and not kinds(h)
    quiet.coord.close()
    h.coord.close()


def test_r4_case_d_still_checks_the_lookup_horizon(tmp_path):
    """Nothing is journaled per cycle in case D, but the lookup horizon is still checked: past
    it, UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON opens once."""
    h = harness(tmp_path, lookup_horizon_seconds=60)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.fill(w.original().broker_order_id, 1)
    ex = SimBroker.executions
    h.broker.executions = lambda since=None: list(ex(h.broker, since))
    for _ in range(16):
        cycle(h)
    assert kinds(h).count("UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON") == 1
    assert count(h, "UNKNOWN_OUTCOME_BEYOND_LOOKUP_HORIZON") == 1
    h.coord.close()


def _settled_never_placed(h, w):
    opened(h)
    lost_ack_close(h, w, placed=False)
    for _ in range(3):
        cycle(h)
    res = settlement.settle_intent(
        h.coord, request_id="inv-rq-alder-6", order_ref=REF, outcome="NOT_AT_BROKER",
        confirmation=cat.settle_phrase(REF, "NOT_AT_BROKER"),
        note="invented: nothing at the thistle desk", operator="inv-op-reed")
    assert res.status == "APPLIED", res.reasons


def _runtime_cycle(h):
    cycle(h)
    with contextlib.suppress(BrokerUnreadable):
        settlement.lift_verified_blocks(h.coord)


def test_r4_the_frozen_settlement_journals_its_lookup_once_per_change(tmp_path):
    """Review run 6, the frozen settlement: before, SETTLEMENT_NO_TRACE_LOOKUP was journaled on
    every cycle without end. Now the run the evidence rule needs is journaled (three lookups over
    the settle period) and then nothing while the result does not change; a failed lookup is a
    change (one SETTLEMENT_LOOKUP_FAILED, however long it fails), after which the run is
    journaled again, once."""
    h = harness(tmp_path)
    w = World(h)
    _settled_never_placed(h, w)
    for _ in range(30):
        _runtime_cycle(h)
    assert count(h, "SETTLEMENT_NO_TRACE_LOOKUP") == 3
    h.broker.lookup_failures = 10 ** 6
    for _ in range(4):
        _runtime_cycle(h)
    h.broker.lookup_failures = 0
    for _ in range(20):
        _runtime_cycle(h)
    assert count(h, "SETTLEMENT_LOOKUP_FAILED") == 1
    assert count(h, "SETTLEMENT_NO_TRACE_LOOKUP") == 6
    h.coord.close()


def test_r4_the_frozen_settlement_rows_are_unchanged_in_the_bounded_mode(tmp_path):
    """The bounded mode keeps main's rule (one row per lookup); its settlement lifts on its own,
    so its rows stop there anyway."""
    h = harness(tmp_path, **BOUNDED)
    w = World(h)
    _settled_never_placed(h, w)
    for _ in range(6):
        _runtime_cycle(h)
    assert count(h, "SETTLEMENT_NO_TRACE_LOOKUP") >= 3
    h.coord.close()


def test_r4_a_resting_exit_alerts_on_the_first_cycle_and_one_that_fills_before_never(tmp_path):
    """DECIDED 62, point 3: a resting exit commits shares but is no stop cover. An ordinary
    acknowledged close that is still resting when the next cycle runs opens the alert in that
    cycle (2 of 2 without a working stop, 2 may still be sold by it, resting); when it fills the
    idea is flat and the alert resolves. A close that fills before the next cycle never alerts."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    h.broker.script_next_submit("REST")
    out = h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.WORKING and not kinds(h)
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == HELD_WITHOUT_WORKING_STOP]
    assert rec.detail.startswith("2 of 2 ZZQ held by p1:open WITHOUT a working stop")
    assert f"2 may still be sold by: {REF} (2 unfilled, resting at the broker)" in rec.detail
    h.broker.fill(REF)
    cycle(h)
    assert held(h) == 0 and not kinds(h)
    filled = harness(tmp_path / "filled")
    World(filled)
    opened(filled)
    filled.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    cycle(filled)
    assert held(filled) == 0 and HELD_WITHOUT_WORKING_STOP not in filled.events()
    filled.coord.close()
    h.coord.close()


def test_r4_the_alert_text_follows_the_quantities_without_a_new_record(tmp_path):
    """The resting close part-fills (1 of 2): the alert's text follows (1 of 1 held without a
    working stop, 1 may still be sold), with one WITHOUT_STOP_TEXT_CHANGED row and the same
    record (no second record, no second notification); repeated cycles and a restart add
    nothing."""
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    h.broker.script_next_submit("REST")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    cycle(h)
    [first] = [e for e in h.coord.store.exceptions() if e.kind == HELD_WITHOUT_WORKING_STOP]
    h.broker.fill(REF, 1)
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions() if e.kind == HELD_WITHOUT_WORKING_STOP]
    assert rec.id == first.id and rec.resolved_at is None
    assert rec.detail.startswith("1 of 1 ZZQ held by p1:open WITHOUT a working stop")
    assert count(h, WITHOUT_STOP_TEXT_CHANGED, None) == 1
    rows = len(h.coord.store.journal())
    for k in range(10):
        cycle(h)
        if k == 4:
            w.restart()
    assert len(h.coord.store.journal()) == rows
    assert [e.id for e in h.coord.store.exceptions() if e.kind == HELD_WITHOUT_WORKING_STOP] \
        == [first.id]
    h.coord.close()


def test_r4_without_stop_kinds_is_exported_and_never_two_at_once(tmp_path):
    """WITHOUT_STOP_KINDS names the class, HELD_WITHOUT_WORKING_STOP alone (review round 5,
    moved: before, UNPROTECTED_POSITION was of it and, when it opened, took the alert's place,
    a second record for one stretch). Never two open at once for one idea; when the broker's
    position differs, UNPROTECTED_POSITION opens beside the alert with its own text and no count
    of shares without a stop, and the alert stays the same record."""
    assert WITHOUT_STOP_KINDS == (HELD_WITHOUT_WORKING_STOP,)
    h = harness(tmp_path)
    w = World(h, residual=True)
    opened(h)
    w.hidden.add(REF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    ids = set()
    for k in range(1, 13):
        if k == 9:
            w.fill(w.original().broker_order_id)
        cycle(h)
        open_ = [e for e in h.coord.store.exceptions(open_only=True)
                 if e.kind in WITHOUT_STOP_KINDS]
        assert len(open_) == 1, (k, [e.kind for e in open_])
        ids.add(open_[0].id)
        for e in h.coord.store.exceptions(open_only=True):
            if e.kind == UNPROTECTED_POSITION:
                assert k >= 9 and "WITHOUT a working stop" not in e.detail, (k, e.detail[:120])
    assert len(ids) == 1
    assert UNPROTECTED_POSITION in kinds(h)
    h.coord.close()


def test_r4_the_bounded_mode_raises_no_such_alert(tmp_path):
    """The bounded mode (the paper experiments) is unchanged: no HELD_WITHOUT_WORKING_STOP."""
    h = harness(tmp_path, **BOUNDED)
    World(h)
    opened(h)
    h.broker.script_next_submit("REST")
    h.execute("c1", action("close1", Action.CLOSE, idea="p1:open"))
    for _ in range(3):
        cycle(h)
    assert HELD_WITHOUT_WORKING_STOP not in h.events()
    h.coord.close()


def test_r4_one_notification_per_alert_across_cycles_and_restarts():
    """How a record reaches the operator: the runtime service raises one alert per open record
    (key EXC:<record id>), notified in the cycle that first sees it and again only after the
    re-alert period. The withheld close's record and the without-a-stop alert therefore notify
    once each, over 30 cycles and two service restarts: no second record, no second
    notification."""
    rt = Runtime(Path(tempfile.mkdtemp()), [post("1", 0, RT_ENTRY), post("2", 20, RT_CLOSE)])
    rt.run(2)
    rt.broker.script_next_submit("LOST_ACK_NOT_PLACED")
    for k in range(30):
        rt.step()
        if k in (10, 20):
            rt.restart()
    store = rt.service.coordinator.store
    open_ = store.exceptions(open_only=True)
    kinds_ = sorted(e.kind for e in open_)
    assert HELD_WITHOUT_WORKING_STOP in kinds_ and UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds_
    for kind in (HELD_WITHOUT_WORKING_STOP, UNKNOWN_OUTCOME_EXIT_NOT_RESENT):
        assert len([e for e in store.exceptions() if e.kind == kind]) == 1
        [rec] = [e for e in open_ if e.kind == kind]
        sent = [m for _, _, m in rt.notifier.sent if m.startswith(f"exception {rec.id} {kind}")]
        assert len(sent) == 1, (kind, len(sent))
    rt.service.close()


def test_r4_stop_or_alert_holds_in_this_files_scenarios(tmp_path):
    """The invariant helper itself, on a shape where everything is covered (no record needed)."""
    h = harness(tmp_path)
    World(h)
    opened(h)
    cycle(h)
    stop_or_alert(h)
    assert not kinds(h)
    h.coord.close()
