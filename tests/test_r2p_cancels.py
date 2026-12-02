"""The cancels on the runtime path (correction round 1, the independent review's sections 2 and 7,
items 2 and 3 of 10 (c)), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the
real ``ibapi``. No socket, no private file, invented data only.

* A publisher close cancels the TARGET before the stop: the core asks for the stop first, and the
  binding cancels the pair's target first and confirms it; only then is the stop dry-checked and
  cancelled. A target not confirmed: the stop is never touched. The stop's cancel failing after
  the target's: the share still has its stop.
* A cancel is never refused by the submission cap: at 6 of 6 it still passes the wire permit and
  reaches the broker; no CANCEL_ORDER frame passes without one. What the cap does refuse at 6 of 6
  is the closing limit itself, so the exit dry check keeps both exits for it.
"""
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

from ibapi.client_utils import createCancelOrderRequestProto
from ibapi.order_cancel import OrderCancel
from r2p_harness import CLOSE_TEXT, PaperRun
from test_r2p_end_to_end import assert_flat_and_reconciled, opened
from test_r2p_sibling import cancels, events, received, refuse_cancels

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.records import OrderModeViolation

CAP = C.PAPER_RUNTIME_1.max_submissions


def close(run: PaperRun) -> dict:
    run.post(CLOSE_TEXT)
    run.cycle()
    run.cycles(2)
    return run.decisions()[-1]


# ================================================================== the target before the stop


def test_a_publisher_close_cancels_the_target_before_the_stop(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        d = close(run)
        assert (d["action"], d["status"]) == ("CLOSE", "EXECUTED")
        assert cancels(run) == [target, stop]  # the core asked for the stop first
        assert run.frames()[-1]["type"] == "LMT"
        assert_flat_and_reconciled(run)


@pytest.mark.parametrize("answer", [True, False], ids=["refused", "unanswered"])
def test_the_second_cancel_failing_leaves_the_share_with_its_stop(tmp_path, answer):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        refuse_cancels(run, stop, answer=answer)
        d = close(run)
        assert d["status"] != "EXECUTED"
        assert cancels(run)[:2] == [target, stop]  # the target first, then the stop
        assert run.tws.orders[target].status == "Cancelled"
        assert run.tws.orders[stop].status == "PreSubmitted"  # THE SHARE STILL HAS ITS STOP
        assert run.tws.orders[stop].working
        assert len(run.frames()) == 3  # no close was sent
        assert run.ledger() == [1] and run.broker_position() == 1


@pytest.mark.parametrize("answer", [True, False], ids=["refused", "unanswered"])
def test_a_target_not_confirmed_cancelled_never_touches_the_stop(tmp_path, answer):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        refuse_cancels(run, target, answer=answer)
        d = close(run)
        assert d["status"] != "EXECUTED"
        assert stop not in cancels(run) and target in cancels(run)
        assert run.tws.orders[stop].status == "PreSubmitted" and run.tws.orders[stop].working
        assert len(run.frames()) == 3 and run.ledger() == [1]


# ================================================================== the cap of 6 and the cancels


def amend(run: PaperRun, level: int) -> None:
    run.post(f"Moving our $SPX stop to {level}.")
    run.cycle()
    run.cycles(2)
    assert run.decisions()[-1]["status"] == "EXECUTED", run.decisions()[-1]


def at_the_cap(run: PaperRun) -> tuple[int, int]:
    """The bracket (3) and three amendments of the stop's level (6 of 6)."""
    opened(run)
    stop, target = (f["order_id"] for f in run.frames()[1:])
    for level in (6700, 6710, 6720):
        amend(run, level)
    assert run.submissions() == CAP == 6
    return stop, target


def test_at_the_cap_the_sibling_is_still_cancelled_through_the_wire_permit(tmp_path):
    with PaperRun(tmp_path) as run:
        stop, target = at_the_cap(run)
        run.tws.oca_broker_cancels = False
        run.tws.set_index(6719.0)  # at or below the amended level: the stop sells
        received(run, stop)
        run.cycle()
        # the product's cancel of the target: not refused by the cap (nor by the exit dry check,
        # which would refuse a close at 6 of 6: nothing is held), sent with its permit
        assert cancels(run) == [target] and run.tws.orders[target].status == "Cancelled"
        assert [e for e in run.session.order_events if e["event"] == "SENT_CANCEL"] != []
        (rec,) = events(run, "PAPER_SIBLING_SECURED")
        assert rec["cancelled_by"] == "this binding"
        run.cycles(2)
        assert run.submissions() == CAP  # a cancel is never counted
        assert_flat_and_reconciled(run)


def test_no_cancel_frame_passes_the_wire_without_its_permit(tmp_path):
    """The order session's choke point: a CANCEL_ORDER frame needs the one-shot permit that only
    ``PaperOrderSession.cancel`` issues (also at the cap); a frame sent around it is refused."""
    with PaperRun(tmp_path) as run:
        at_the_cap(run)
        target = run.frames()[2]["order_id"]
        req = createCancelOrderRequestProto(target, OrderCancel())
        with pytest.raises(OrderModeViolation, match="without a guard permit"):
            run.session._client.cancelOrderProtoBuf(req)
        assert cancels(run) == []
        run.session.cancel(target)  # the session's own cancel, at 6 of 6: permitted, sent
        assert cancels(run) == [target] and run.tws.orders[target].status == "Cancelled"


def test_at_the_cap_a_close_is_refused_and_both_exits_are_kept(tmp_path):
    """At 6 of 6 the closing limit would be refused (EXPERIMENT_FINISHED), so the exit dry check
    removes no protection for it: no cancel, both exits work."""
    with PaperRun(tmp_path) as run:
        stop, target = at_the_cap(run)
        d = close(run)
        assert d["status"] != "EXECUTED" and "EXIT_NOT_NETTED" in d["reasons"]
        assert cancels(run) == [] and run.tws.orders[stop].working
        assert run.tws.orders[target].working and run.ledger() == [1]
