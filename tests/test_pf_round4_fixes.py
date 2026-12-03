"""paper-portfolio-1: the independent review's round 4 on the stack, its fixes and hardenings."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# One section per point of BRIEF_PF6 (each its own commit): B-1, an own order the broker's read
# omits is never counted as zero by the oversell checks; and the points that follow. Tests'
# timings; invented data only.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_journal import SOLD
from test_pf_refused_close import Listing, alerts, two_ideas

from tradingbot.runtime import paper as P
from tradingbot.runtime import portfolio as RP


def _two(run):
    ref_a, ref_b = two_ideas(run)
    idea_b = K.idea_id(run, ref_b)
    held_b = int(run.service.coordinator.store.position(idea_b).quantity)
    return ref_a, ref_b, idea_b, held_b


# ---------------------------------------------------------------- B-1
def test_a_read_that_omits_the_idea_s_stop_keeps_the_attribution_waiting(tmp_path):
    # He reduces B's target but not its stop, sells and queues the attribution; the broker's read
    # omits B's stop. Counted as zero it would let the attribution pass while the stop still
    # sells what was sold; counted at its last known remaining it waits, nothing is applied.
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b, idea_b, held_b = _two(run)
        K.halt_on(run)
        run.cycles(1)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        ex = K.by_hand(run, SOLD)
        K.queue_attribution(run, idea_b, {ex: SOLD})
        listing = Listing(run)
        listing.omitted.add(b["STP"])  # the broker's read leaves B's stop out
        K.halt_off_and_start(run)
        run.cycles(2)
        assert [r["status"] for r in K.requests(run)] == [None]
        assert run.service.coordinator.store.attributions() == []
        pos = run.service.coordinator.store.position(idea_b)
        assert (f"its stop {pos.stop_ref} from {held_b} to {held_b - SOLD}"
                in alerts(run)[P.PAPER_QUEUE_ALERT])
        listing.clear()  # listed again; he then reduces the stop as the alert says
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED"


def test_the_every_cycle_check_counts_an_omitted_order(tmp_path):
    # B's stop reduced, its target not; 600 sold by hand. The broker's read omits B's target:
    # counted as zero the excess would vanish; counted at its last known remaining it is alerted.
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b, _, held_b = _two(run)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.by_hand(run, SOLD)  # at once (a cycle between would size the stop back to the ledger)
        listing = Listing(run)
        listing.omitted.add(b["TGT"])
        run.cycles(2)
        assert f"by {SOLD}" in alerts(run)[RP.SELLS_ALERT]
        assert RP.SELLS_HALT in run.broker.exposure_halt


# ---------------------------------------------------------------- B-2
def test_an_applied_attribution_raises_no_alert_on_a_later_day(tmp_path):
    # Applied and journaled on its day; the next day the broker no longer reports the execution.
    # The journaling, run again for every attribution the core holds, finds the record already
    # there: no "not in the campaign journal" alert, nothing written twice.
    from test_pf_manual_sale_journal import allocation_lines, partial_sale_under_halt
    from test_pf_manual_sale_next_day import next_day
    from test_pf_refused_close import events
    with H.PortfolioRun(tmp_path / "run") as run:
        partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED" and len(allocation_lines(run)) == 1
        next_day(run)
        run.cycles(3)
        assert RP.ALLOCATION_ALERT not in alerts(run)
        assert events(run, RP.ALLOCATION_NOT_JOURNALED) == []
        assert len(allocation_lines(run)) == 1


# ---------------------------------------------------------------- 4: journaling every cycle
class _Crash(BaseException):
    """The process stops here (a kill)."""


def _crash_after_the_core_s_write(run, monkeypatch):
    """Under the HALT a partial sale of B and its attribution; the HALT removed; the first cycle
    stops after the core's write and before the campaign journal's."""
    from test_pf_manual_sale_journal import partial_sale_under_halt

    def die(service, results):
        raise _Crash

    s = partial_sale_under_halt(run)
    monkeypatch.setattr(P, "operator_requests_applied", die)
    K.halt_off_and_start(run)
    with pytest.raises(_Crash):
        run.cycles(1)
    monkeypatch.undo()
    assert len(run.service.coordinator.store.attributions()) == 1
    return s


@pytest.mark.parametrize("case", ["a second request waits", "a day boundary"])
def test_the_repair_of_a_crash_between_the_two_writes_is_made_every_cycle(tmp_path, monkeypatch,
                                                                         case):
    from test_pf_manual_sale_journal import allocation_lines
    from test_pf_manual_sale_next_day import next_day
    from test_pf_refused_close import events
    with H.PortfolioRun(tmp_path / "run") as run:
        s = _crash_after_the_core_s_write(run, monkeypatch)
        assert allocation_lines(run) == []
        if case == "a second request waits":
            # another 100 of B sold by hand with B's stop not reduced: its attribution waits, so
            # nothing in the queue is applied; the repair is made all the same
            ex2 = K.by_hand(run, 100)
            K.queue_attribution(run, s["idea_b"], {ex2: 100})
            run.restart()
        else:  # the broker's day ends before the service starts again
            next_day(run)
        run.cycles(1)
        if case == "a second request waits":
            assert K.requests(run)[-1]["status"] is None  # the second still waits
        (line,) = allocation_lines(run)
        assert (line["exec_id"], line["idea_id"]) == (s["exec"], s["idea_b"])
        (ev,) = events(run, RP.ALLOCATION_JOURNALED)
        assert ev["repaired"] is True and RP.ALLOCATION_ALERT not in alerts(run)
        if case == "a day boundary":
            agree = run.broker.position_agreement()
            assert agree["broker"] == agree["implied"]


# ---------------------------------------------------------------- 5: the alerts' words
def test_while_an_attribution_waits_both_alerts_say_so_and_the_deadline(tmp_path):
    # No HALT: he sells 600 of B without reducing B's stop and target, and queues the attribution.
    # It waits; the sale-by-hand alert says it waits and what to reduce (never "queued ... remove
    # the HALT"), and both alerts state the same-day deadline.
    with H.PortfolioRun(tmp_path / "run") as run:
        idea_b = _two(run)[2]
        ex = K.by_hand(run, SOLD)
        K.queue_attribution(run, idea_b, {ex: SOLD})
        run.cycles(2)
        assert [r["status"] for r in K.requests(run)] == [None]
        hand, queue = alerts(run)[RP.HAND_ALERT], alerts(run)[P.PAPER_QUEUE_ALERT]
        assert "waits: the bot's orders still sell more than the idea will keep" in hand
        assert "remove the HALT" not in hand and "queued" not in hand
        for text in (hand, queue):
            assert RP.SAME_DAY in text, text


def test_a_sale_by_hand_not_yet_queued_states_the_deadline(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        _two(run)
        K.by_hand(run, SOLD)
        run.cycles(1)
        assert RP.SAME_DAY in alerts(run)[RP.HAND_ALERT]


# ---------------------------------------------------------------- 6: a failed read waits
def test_a_listing_that_cannot_be_read_makes_the_attribution_wait(tmp_path, monkeypatch):
    from test_pf_manual_sale_journal import partial_sale_under_halt
    from test_pf_refused_close import events

    from tradingbot.execution.broker import BrokerError

    def unreadable(*a, **k):
        raise BrokerError("open orders unreadable: an invented failure")

    with H.PortfolioRun(tmp_path / "run") as run:
        partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        monkeypatch.setattr(RP, "waiting_attributions", unreadable)
        run.cycles(1)  # no exception out of the service's cycle
        assert [r["status"] for r in K.requests(run)] == [None]
        (refused,) = events(run, P.PAPER_QUEUE_REFUSED)
        assert "could not be read (BrokerError)" in refused["detail"]
        monkeypatch.undo()
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED"


# ---------------------------------------------------------------- 7: the flat skip (now fresh)
@pytest.mark.parametrize("agreed", [True, False], ids=["agreed", "the ledger disagreed"])
def test_a_flat_idea_s_stop_is_judged_whatever_the_last_record_says(tmp_path, monkeypatch,
                                                                    agreed):
    # B is flat in the ledger (made so: a ledger that is flat and WRONG while the broker still
    # holds B's shares) and every quote is stale. Round 4 skipped the checks when the last
    # reconciliation had found the ledger and the broker agreeing; since the review's round 5 the
    # comparison is fresh, made at the cancel (tests/test_pf_before_campaign.py, item 2), so
    # whatever the last record says the cancel is judged and the stale quote keeps the stop.
    from datetime import UTC, datetime

    from test_pf_before_campaign import sync_reads
    from test_pf_stale_before_stop_cancel import _invented_ages

    from tradingbot.execution.broker import BrokerError
    from tradingbot.ibkr_orders import portfolio_binding as PB
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b, idea_b, _ = _two(run)
        stop = K.orders_of(run, ref_b)["STP"]
        store = run.service.coordinator.store
        pos = store.position(idea_b)
        real = store.positions
        monkeypatch.setattr(store, "positions", lambda *a, **k: [
            p.model_copy(update={"quantity": 0}) if p.idea_id == idea_b else p
            for p in real(*a, **k)])
        last = dict(run.service.store.get(RP.RECONCILED_KEY))
        assert last["clean"] is True
        if not agreed:
            run.service.store.put(RP.RECONCILED_KEY, {**last, "clean": False},
                                  datetime.now(UTC))
        sync_reads(run)
        _invented_ages(run, [60.0])
        with pytest.raises(BrokerError, match=PB.STALE_AT_CANCEL):
            run.broker.cancel(pos.stop_ref)
        assert run.tws.orders[stop].working


# ---------------------------------------------------------------- 8: no quote recorded refuses
def test_a_check_with_no_quote_recorded_refuses_the_stop_s_cancel(tmp_path, monkeypatch):
    # A price obtained without a read through the binding's quote (none recorded): the age cannot
    # be judged, so the stop's cancel is refused and the stop keeps working.
    from decimal import Decimal

    from tradingbot.execution.broker import BrokerError
    from tradingbot.ibkr_orders import portfolio_binding as PB
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b, idea_b, _ = _two(run)
        stop = K.orders_of(run, ref_b)["STP"]
        monkeypatch.setattr(run.broker, "exit_limit", lambda: Decimal("88.00"))
        pos = run.service.coordinator.store.position(idea_b)
        with pytest.raises(BrokerError, match=f"{PB.STALE_AT_CANCEL}: no quote was recorded"):
            run.broker.cancel(pos.stop_ref)
        assert run.tws.orders[stop].working
