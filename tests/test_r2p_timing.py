"""TIMING on the runtime path (correction round 1, the independent review's section 6, item 4 of
10 (c)), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real ``ibapi``.
No socket, no private file, invented data only.

* The index's age is measured at the read's OBSERVATION (its snapshot's own time less the last's
  exchange time), as SPY's sides are; not at the reference time taken before the read.
* ONE index read per reference time (one for each post's decision; the cycle's reconciliation
  after it reuses the decision's read): a second request with the same reference time is
  answered from it; the read's window is ``INDEX_STREAM_SECONDS``.
* A SEND-TIME DEADLINE for an anchored opening: the earliest of the post's publication plus its
  signal-age limit, the index value's own time plus its limit, and the execution quote's older
  side plus its limit; checked where each frame leaves (the session's ``pre_send_check``).
* An unfilled entry is CANCELLED AT THAT DEADLINE (the binding, at every call and between the
  runtime's cycles; the deadline kept across a restart). TODAY, without it, the execution core
  cancels a working entry at its first cycle after the publication plus its validity (90 s here).
"""
from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("ibapi")

import _clock
from r2p_harness import ENTRY_TEXT, PaperRun
from test_r2p_sibling import cancels, events

from tradingbot.ibkr_orders import runtime_binding as RB


def spx_reads(run: PaperRun) -> int:
    return sum(1 for n, r in run.tws.requests
               if n == "REQ_MKT_DATA" and r.contract.symbol == "SPX")


def submit_errors(run: PaperRun) -> list[str]:
    """The execution core's SUBMIT_ERROR texts (the binding's refusal, nothing sent)."""
    return [e.detail["error"] for e in run.service.coordinator.store.journal()
            if e.event == "SUBMIT_ERROR"]


def decide(run: PaperRun, *, age: float = 0.0) -> dict:
    run.cycle()
    if age:  # past the service's first start, so that the post's age is what decides
        run.cycles(int(age // 5) + 1)
    run.advance(1)
    run.post(ENTRY_TEXT, age=age)
    run.cycle()
    return run.decisions()[-1]


# ================================================================== the index's age


def test_the_index_age_is_measured_at_the_reads_observation(tmp_path):
    """A last printed 4 s before the read, read through a 1.5 s window: about 5.5 s old when the
    read observes it, above the 5 s limit: held. Measured at the reference time taken before the
    read (as before), it would have counted as about 4 s and been traded."""
    with PaperRun(tmp_path) as run:
        RB.INDEX_STREAM_SECONDS = 1.5  # restored by the run's close
        run.tws.index_timestamp_age = 4
        d = decide(run)
        assert d["status"] == "HOLD" and "ENTRY_ANCHOR_REFERENCE_LAST_STALE" in d["reasons"], d
        (rec,) = [r for r in run.broker.reference_reports if not r.get("reused")][-1:]
        assert rec["age_at_observation"] > 5.4 and rec["live"] is True  # 4 s + the window
        assert run.frames() == []


def test_a_fresh_index_read_is_traded_and_its_age_is_the_observed_one(tmp_path):
    with PaperRun(tmp_path) as run:
        run.tws.index_timestamp_age = 2
        d = decide(run)
        assert d["status"] == "EXECUTED", d
        rec = next(r for r in run.broker.reference_reports if not r.get("reused"))
        # the last printed 2 s (and a fraction: whole seconds) before it was sent, observed at the
        # end of the read's window (measured from just before the request: a hair less)
        assert 2 + RB.INDEX_STREAM_SECONDS - 0.1 <= rec["age_at_observation"] \
            < 4 + RB.INDEX_STREAM_SECONDS
        read_at = datetime.fromisoformat(rec["read_at"])
        assert round((read_at - datetime.fromisoformat(rec["last_time"])).total_seconds(), 3) == \
            rec["age_at_observation"]  # handed to the core relative to the reference time


# ================================================================== one read per decision


def test_one_index_read_per_decision_with_the_shorter_window(tmp_path):
    with PaperRun(tmp_path) as run:
        windows = []
        quote = run.session.quote

        def recording(contract, **kw):
            if contract.symbol == "SPX":
                windows.append(kw.get("stream_seconds"))
            return quote(contract, **kw)

        run.session.quote = recording
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        before = spx_reads(run)
        run.cycle()  # decides the opening; its reconciliation reads the index too
        assert run.decisions()[-1]["status"] == "EXECUTED"
        assert spx_reads(run) - before == 1  # ONE read in the decision's cycle
        assert [r.get("reused", False) for r in run.broker.reference_reports] == [False, True]
        assert windows == [RB.INDEX_STREAM_SECONDS]
    assert RB.INDEX_STREAM_SECONDS == 2.0  # the production window (the run used the fake's own)


# ================================================================== the send-time deadline


def advance_inside_place(run: PaperRun, seconds: float) -> None:
    """The order session's own reads before the first frame take ``seconds`` (the fake's clock
    jumps while the bracket's market quote is read)."""
    real = run.session.market_quote

    def slow():
        out = real()
        run.advance(seconds)
        return out

    run.session.market_quote = slow


@pytest.mark.parametrize(("post_age", "index_age"), [(0.0, 0), (60.0, 0), (0.0, 3)],
                         ids=["fresh", "an older post", "an older index value"])
def test_an_opening_that_would_leave_after_its_deadline_is_refused_at_the_frame(
        tmp_path, post_age, index_age):
    """The core submits half a second before the opening's deadline (whichever limit binds: the
    clock is set there when the binding is called, so the machine's load decides nothing); the
    order session's own reads then take a second: the frame is refused at the session's last
    word, nothing sent or counted. Which limit binds is tested on its own
    (``test_r2p_locks.py::test_the_opening_deadline_is_the_earliest_observation_plus_its_limit``)."""
    with PaperRun(tmp_path) as run:
        run.tws.index_timestamp_age = index_age
        deadlines = []
        submit = run.broker.submit

        def just_before(order, children=()):
            deadline, why = run.broker.entry_deadline()
            deadlines.append((deadline, why, run.broker._published_at))
            _clock.set_now(deadline - timedelta(seconds=0.5))
            return submit(order, children)

        run.broker.submit = just_before
        advance_inside_place(run, 1.0)
        d = decide(run, age=post_age)
        assert d["status"] == "REJECTED" and "SUBMIT_ERROR" in d["reasons"], d
        (error,) = submit_errors(run)
        assert error.startswith(RB.ENTRY_SEND_DEADLINE) and "this frame of the opening" in error
        ((deadline, why, published),) = deadlines
        assert deadline.isoformat() in error and why in error
        # the signal's age counts from the post's own publication, as the runtime recorded it
        (signal,) = run.service.store.signals()
        assert published == datetime.fromisoformat(signal["published_at"])
        assert run.frames() == [] and run.submissions() == 0  # nothing left, nothing counted
        assert run.broker.next_deadline() is None  # nothing sent: nothing to cancel later


@pytest.mark.parametrize("session_cancel", ["answered", "lost"])
def test_the_deadline_refusing_the_transmitting_frame_leaves_nothing_live(tmp_path,
                                                                         session_cancel):
    """The review of 9b41e1f (before any session, item 3): the parent and the stop have gone
    untransmitted (``transmit=False``) and the deadline passes before the TARGET's frame, the one
    that would transmit the bracket. Nothing was transmitted (both orders held at the broker, no
    execution); the journal holds the opening (two submissions: one opening per journal now
    refuses any other); the core never sees protection. Who cancels the untransmitted parent
    (and with it its held child): the order session's own partial-bracket rule at once
    (``PaperOrderSession.place``, the adapter's code, unchanged); when that cancel is lost, the
    binding's ``_expire_entries`` at the opening's deadline, confirmed by a read."""
    with PaperRun(tmp_path) as run:
        check, kinds = run.session.pre_send_check, []

        def late_third(p, kind):
            kinds.append(kind)
            if len(kinds) == 3:  # the target's frame: the clock is past the opening's deadline
                _clock.set_now(run.broker._sending[0] + timedelta(seconds=0.1))
                if session_cancel == "lost":  # the session's own parent cancel goes unanswered
                    real, dropped = run.tws.on["CANCEL_ORDER"], []

                    def once(tws, conn, req):
                        if not dropped:
                            return dropped.append(req.orderId)
                        return real(tws, conn, req)
                    run.tws.on["CANCEL_ORDER"] = once
            return check(p, kind)

        run.session.pre_send_check = late_third
        decide(run)
        run.cycles(2)
        assert kinds == ["PARENT", "CHILD", "CHILD"]
        parent, stop = run.frames()
        assert (parent["action"], parent["transmit"], stop["action"], stop["transmit"]) == (
            "BUY", False, "SELL", False) and stop["order_ref"].endswith(".STP")
        # nothing was transmitted: both held at the broker, never live, nothing executed
        assert all(run.tws.orders[f["order_id"]].held for f in (parent, stop))
        assert run.tws.execs == [] and run.broker_position() == 0
        # the journal holds the opening: a second opening is refused from now on
        assert [(e["order_id"], e["kind"], e["action"]) for e in run.session._counter.entries] \
            == [(parent["order_id"], "PARENT", "BUY"), (stop["order_id"], "CHILD", "SELL")]
        assert run.submissions() == 2 and run.broker._opening() is not None
        assert any(RB.ENTRY_SEND_DEADLINE in str(e.detail)
                   for e in run.service.coordinator.store.journal())
        # the untransmitted parent cancelled, and its held child with it
        assert [run.tws.orders[f["order_id"]].status for f in (parent, stop)] == ["Cancelled"] * 2
        at_deadline = events(run, "PAPER_ENTRY_CANCELLED_AT_DEADLINE")
        if session_cancel == "answered":  # the session's rule; the binding then only forgets it
            assert cancels(run) == [parent["order_id"]] and at_deadline == []
        else:  # the binding's deadline rule cancels it and confirms it by a read
            assert cancels(run) == [parent["order_id"]] * 2
            (rec,) = at_deadline
            assert rec["order_id"] == parent["order_id"] and rec["confirmed_by_read"] is True
        assert run.broker.next_deadline() is None
        # the core never saw protection
        d = run.decisions()[-1]
        assert d["status"] == "CANCELLED" and "PROTECTION_NOT_REQUIRED" in d["reasons"], d
        assert "CONFIRMED" not in run.protection() and run.ledger() in ([], [0])
        assert "UNPROTECTED_POSITION" not in run.open_exceptions()


def test_the_deadline_is_checked_before_the_order_session_too(tmp_path):
    """Already past when the core submits: refused by the binding before the session reads."""
    with PaperRun(tmp_path) as run:
        submit = run.broker.submit

        def late(order, children=()):
            run.advance(10)
            return submit(order, children)

        run.broker.submit = late
        d = decide(run)
        assert d["status"] == "REJECTED", d
        (error,) = submit_errors(run)
        assert error.startswith(RB.ENTRY_SEND_DEADLINE) and "nothing was sent" in error
        assert run.frames() == [] and run.tws.count("REQ_IDS") == 0


# ================================================================== the unfilled entry


def unfilled_entry(run: PaperRun) -> int:
    d = decide(run)
    assert d["status"] == "WORKING", d
    entry = run.frames()[0]["order_id"]
    assert run.tws.orders[entry].status == "Submitted" and run.tws.orders[entry].filled == 0
    return entry


def test_an_unfilled_entry_is_cancelled_at_its_deadline(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        entry = unfilled_entry(run)
        deadline = run.broker.next_deadline()
        sent_at = run.clock()
        assert timedelta(0) < deadline - sent_at <= timedelta(seconds=3)
        run.service._paper_wait(0.3, time.sleep)  # before it: nothing
        assert cancels(run) == []
        run.advance((deadline - run.clock()).total_seconds() + 0.1)
        run.service._paper_wait(0.3, time.sleep)  # between two cycles, at the deadline
        assert cancels(run) == [entry]
        assert run.tws.orders[entry].status == "Cancelled"
        assert all(run.tws.orders[f["order_id"]].status == "Cancelled" for f in run.frames())
        run.cycles(2)
        (rec,) = events(run, "PAPER_ENTRY_CANCELLED_AT_DEADLINE")
        assert rec["order_id"] == entry and rec["confirmed_by_read"] is True
        assert run.decisions()[-1]["status"] == "CANCELLED"
        assert run.broker.next_deadline() is None and run.ledger() in ([], [0])
        assert (run.clock() - sent_at).total_seconds() < 90  # long before the core's own rule


def test_the_deadline_survives_a_restart(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        entry = unfilled_entry(run)
        deadline = run.broker.next_deadline()
        run.restart()
        assert run.broker.next_deadline() == deadline
        run.advance((deadline - run.clock()).total_seconds() + 0.1)
        run.cycle()
        assert cancels(run) == [entry] and run.tws.orders[entry].status == "Cancelled"


def test_today_without_it_the_core_cancels_at_its_first_cycle_after_90_seconds(tmp_path):
    """What the product does without the binding's deadline (the core's own rule, kept as the
    backstop): the entry works on until the first cycle after its publication plus 90 s."""
    with PaperRun(tmp_path, autofill=False) as run:
        run.broker._expire_entries = lambda: None
        entry = unfilled_entry(run)
        run.cycles(17)  # 85 s later: still working
        assert cancels(run) == [] and run.tws.orders[entry].status == "Submitted"
        run.cycles(2)  # past 90 s: the core's expiry
        assert cancels(run) == [entry]
        assert "ENTRY_EXPIRED_UNFILLED" in [e for e, _ in run.journal()]


@pytest.mark.parametrize("when", ["before its deadline", "after its deadline", "deadline unknown"])
def test_an_amendment_of_the_opening_is_held_to_its_send_deadline(tmp_path, when):
    """The review of 9b41e1f (section 2, C1): the core never re-prices an entry (its three calls of
    ``modify`` resize or amend protective orders), so an anchored entry is never amended today.
    Were it amended (``modify`` of the working entry's limit), the frame is checked against the
    opening's own deadline, as its first frames are: before it, the amendment leaves (counted);
    after it, or with the deadline unknown, nothing leaves and nothing is counted. The binding's
    look is switched off here, or it would cancel the entry at its deadline first."""
    from decimal import Decimal

    from tradingbot.execution.broker import BrokerError
    with PaperRun(tmp_path, autofill=False) as run:
        entry = unfilled_entry(run)
        ref = run.decisions()[-1]["order_ref"]
        run.broker._expire_entries = lambda: None
        deadline, used = run.broker.next_deadline(), run.submissions()
        if when == "after its deadline":
            run.advance((deadline - run.clock()).total_seconds() + 0.1)
        if when == "deadline unknown":
            run.broker._deadlines.clear()
        if when == "before its deadline":
            run.broker.modify(ref, limit_price=Decimal("680.11"))
            assert run.frames()[-1]["order_id"] == entry and run.frames()[-1]["limit"] == 680.11
            assert run.submissions() == used + 1
            return
        with pytest.raises(BrokerError, match=RB.ENTRY_SEND_DEADLINE):
            run.broker.modify(ref, limit_price=Decimal("680.11"))
        assert len(run.frames()) == 3 and run.submissions() == used


def test_the_deadline_record_is_the_order_and_its_time_only(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        entry = unfilled_entry(run)
        import json
        raw = json.loads((run.config.paths.state_dir / RB.ENTRY_DEADLINES).read_text())
        assert list(raw) == [str(entry)]
        assert set(raw[str(entry)]) == {"order_ref", "deadline", "why"}
        assert datetime.fromisoformat(raw[str(entry)]["deadline"]).tzinfo == UTC


# ================================================================== the close fix (correction round 3)


def test_only_an_action_that_is_not_an_opening_refreshes_the_reference_time():
    """THE CLOSE FIX (the owner's decision of 2 December 2026, DECIDED 82): a close, a reduction
    and a stop change refresh the binding's reference time before the core executes them; an
    opening and an addition keep the decision's (their clamp and their send deadline)."""
    from tradingbot.models import Action
    from tradingbot.runtime.service import _NOT_OPENINGS
    assert _NOT_OPENINGS == {Action.CLOSE, Action.REDUCE, Action.MODIFY}
    assert Action.OPEN not in _NOT_OPENINGS and Action.ADD not in _NOT_OPENINGS


def test_paper_mode_runs_the_core_itself_with_only_execute_wrapped(tmp_path):
    """``_PaperCoordinator`` adds two methods to the execution core and nothing else: ``execute``
    (the close fix) and ``_usable_quote`` (paper-portfolio-1's first-session evidence, the lead's
    item 10: it returns exactly what the core's check returns, and its delegate returns at once
    for every binding but paper-portfolio-1's); every other mode runs the core itself."""
    from test_r2p_locks import OWNER_MAPPING, _raw

    from tradingbot.execution.coordinator import ExecutionCoordinator
    from tradingbot.runtime.app import build_service
    from tradingbot.runtime.config import parse_config
    from tradingbot.runtime.service import _PaperCoordinator
    assert _PaperCoordinator.__bases__ == (ExecutionCoordinator,)
    assert [k for k, v in vars(_PaperCoordinator).items() if callable(v)] == [
        "execute", "_usable_quote"]
    mock = build_service(parse_config(_raw(tmp_path, mapping=OWNER_MAPPING), base=tmp_path))
    try:
        assert type(mock.coordinator) is ExecutionCoordinator
    finally:
        mock.close()
    with PaperRun(tmp_path / "paper") as run:
        assert type(run.service.coordinator) is _PaperCoordinator


def spy_reads(run: PaperRun) -> int:
    return sum(1 for n, r in run.tws.requests
               if n == "REQ_MKT_DATA" and r.contract.symbol == "SPY")


def test_the_refreshed_reference_time_is_set_back_exactly(tmp_path):
    """Inside ``refreshed_reference_time`` every read is stamped at its own time (no reference
    time) and the index is read afresh; on leaving, the decision's reference time, its
    execution-quote observation and its index read are back exactly, so the opening's send
    deadline is what it was and the decision's index read is reused again."""
    with PaperRun(tmp_path) as run:
        b = run.broker
        spy = b._contract_for(run.session.contract.con_id, "SPY", "STK", "USD")
        index = b.index_contract
        decided = run.clock()
        b.set_reference_time(decided)
        b.set_decision(decided - timedelta(seconds=1))
        b.quote(spy)
        b.reference_quote(index)
        before = (b._reference, b._spy_seen, b._index_read, b._published_at, b.entry_deadline())
        assert before[-1][0] is not None
        _clock.set_now(decided + timedelta(seconds=3))
        reads = spy_reads(run)
        with b.refreshed_reference_time():
            q = b.quote(spy)
            assert b._reference is None and q.received_at > decided  # its own time
            b.reference_quote(index)
            assert "reused" not in b.reference_reports[-1]  # read afresh
        assert spy_reads(run) == reads + 1
        assert (b._reference, b._spy_seen, b._index_read, b._published_at,
                b.entry_deadline()) == before
        b.reference_quote(index)
        assert b.reference_reports[-1]["reused"] is True  # the decision's read again


@pytest.mark.parametrize(("ask", "status"), [(690.00, "REFUSED"), (680.00, "EXECUTED")])
def test_the_core_checks_the_gateways_limit_against_its_own_fresh_quote(tmp_path, ask, status):
    """The review of e797369, (d), confirmed: the opening's limit is the gateway's (the ask of
    the gateway's read, ``plan.entry_limit``), and the core's last check before the frames
    (``ExecutionCoordinator._entry_checks``) validates that limit against its OWN fresh quote: it
    reads the quote again, holds it to the anchored per-side rule, and refuses the opening when
    its ask lies outside the policy's collar around the limit (``BROKER_QUOTE_OUTSIDE_COLLAR``;
    for an anchored plan the collar's centre, ``execution_reference``, IS the entry limit). Here
    the market moves between the gateway's read and the core's: beyond the collar (one per cent
    here) nothing is sent; within it the gateway's limit is sent as it is."""
    import json
    from decimal import Decimal
    with PaperRun(tmp_path) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        quote, reads = run.broker.quote, []

        def then_move(contract):
            out = quote(contract)
            reads.append(out)
            if len(reads) == 1:  # the gateway's read: then the market moves
                run.tws.bid, run.tws.ask = round(ask - 0.02, 2), ask
            return out

        run.broker.quote = then_move
        run.cycle()
        (d,) = run.decisions()
        plan = next(i for i in run.service.coordinator.store.intents() if i.plan)
        assert json.loads(plan.plan)["entry_limit"] == "680.12" == str(reads[0].ask)
        assert reads[1].ask == Decimal(str(ask))  # the core's own fresh read
        assert d["status"] == status, run.explain()
        if status == "REFUSED":
            assert d["reasons"][-1] == "BROKER_QUOTE_OUTSIDE_COLLAR"
            assert run.frames() == [] and run.submissions() == 0
        else:
            assert run.frames()[0]["limit"] == 680.12  # the gateway's limit, as it is
