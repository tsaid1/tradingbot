"""paper-portfolio-1: a sale by hand not attributed the same day (EXECUTION_NOT_AT_BROKER, PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's item 6. The broker reports an execution on its own day only, so the attribution must be
# made the same day (the alert says so). The next day it is refused (EXECUTION_NOT_AT_BROKER): the
# ledger keeps the shares the broker no longer holds, the count does not count the idea, the halt of
# new exposure holds, and the guard refuses every order (the campaign journal implies more than the
# broker holds). Nothing in the product settles it: the way out is a new campaign (fresh state
# directories) after the contract is flattened by hand, started on a later day. Tests' timings.
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_halt import sold_by_hand_while_running
from test_pf_manual_sale_journal import SOLD
from test_pf_refused_close import alerts, step

from tradingbot.runtime import portfolio as RP


def next_day(run) -> None:
    """The service stops; TWS's day ends (it reports executions of its own day only); a start."""
    run.service.close()
    run.service = None
    run.tws.execs.clear()
    run.advance(24 * 3600)
    run.tws.liquid_hours = H.all_day_hours(run.clock())
    run.start_service()


def test_the_next_day_it_is_refused_counted_as_disagreeing_and_held(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = sold_by_hand_while_running(run)
        run.cycles(2)
        assert "attribute it TODAY" in alerts(run)[RP.HAND_ALERT]
        next_day(run)
        run.cycles(1)
        K.queue_attribution(run, s["idea_b"], {s["exec"]: SOLD})
        run.cycles(1)
        (req,) = K.requests(run)
        assert req["status"] == "REFUSED"
        assert f"EXECUTION_NOT_AT_BROKER:{s['exec']}" in req["reasons"], req
        text = alerts(run)[RP.HAND_ALERT]
        assert "the broker no longer reports it" in text and "fresh state directory" in text
        assert RP.HAND_HALT in run.broker.exposure_halt
        agree = run.broker.position_agreement()
        assert agree["implied"] - agree["broker"] == SOLD  # the guard refuses every order
        stop = run.tws.orders[K.orders_of(run, s["refs"]["B"])["STP"]].order.auxPrice
        d = step(run, H.RAISE_B)
        assert d["status"] != "EXECUTED" and run.tws.orders[
            K.orders_of(run, s["refs"]["B"])["STP"]].order.auxPrice == stop, d
        # the count cannot tell which idea was sold: every idea held in the contract is shown as
        # held by the ledger, not by the broker, and none is counted (A and B both)
        report = RP.count_round_trips(run.root / "state")
        assert [(r["disagrees"], r["completed"], r["manual"]) for r in report["ideas"]] == [
            (True, False, False), (True, False, False)]
        assert report["completed"] == 0 and report["disagreeing"] == 2
        assert "held by the ledger, not by the broker: not counted" in RP.render_count(report)
        run.cycles(3)
        assert RP.HAND_HALT in run.broker.exposure_halt  # it never lifts by itself


def test_the_way_out_flattened_by_hand_then_a_new_campaign_on_a_later_day(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        sold_by_hand_while_running(run)
        next_day(run)
        run.cycles(1)
        for fo in list(run.tws.orders.values()):  # he cancels the session's orders in TWS
            if fo.working:
                K.cancel_in_tws(run, fo.order_id)
        K.by_hand(run, run.broker_position())  # and sells what is held
        assert run.broker_position() == 0
        tws, later = run.tws, run.clock() + timedelta(days=1)
    # The day after he flattened. The fake drops the earlier day's executions AND its completed
    # orders (assumed of TWS, not verified: on the same day the old campaign's orders, under the
    # same experiment's reference, make the guard refuse: SUBMISSION_COUNT_MISMATCH).
    tws.execs.clear()
    for oid in [oid for oid, fo in tws.orders.items() if not fo.working]:
        del tws.orders[oid]
    with H.PortfolioRun(tmp_path / "new-campaign", tws=tws, start=later) as fresh:
        d = step(fresh, H.OPEN_A)
        assert d["status"] == "EXECUTED", d
        assert fresh.broker.exposure_halt is None
