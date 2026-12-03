"""paper-portfolio-1: an idea ended or reduced by an attribution is a manual intervention (PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# DECIDED 94, point 3, and the lead's item 5: the count (runtime.portfolio.count_round_trips, printed
# by scripts/paper_portfolio_count.py) reports an idea ended or reduced by the owner's attribution of
# a sale by hand as a MANUAL INTERVENTION on its own line, never among the 36 completed round trips;
# an idea reduced so and then closed by the publisher stays one. Tests' timings; invented data.
from __future__ import annotations

import re

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_journal import SOLD, partial_sale_under_halt
from test_pf_refused_close import step

from tradingbot.runtime import portfolio as RP


def count(run) -> tuple[dict, str]:
    report = RP.count_round_trips(run.root / "state")
    return report, RP.render_count(report)


def row_of(run, report, n: int) -> dict:
    return report["ideas"][n]


def full_sale_of_the_rest(run, s) -> None:
    """Under the HALT: B's stop and target cancelled in TWS, B's rest sold by hand, attributed."""
    K.halt_on(run)
    run.cycles(1)
    b = K.orders_of(run, s["refs"]["B"])
    for oid in (b["TGT"], b["STP"]):
        if run.tws.orders[oid].working:
            K.cancel_in_tws(run, oid)
    rest = int(run.service.coordinator.store.position(s["idea_b"]).quantity)
    ex = K.by_hand(run, rest)
    K.queue_attribution(run, s["idea_b"], {ex: rest})
    K.halt_off_and_start(run)
    run.cycles(2)


def test_a_partial_then_a_full_sale_by_hand_is_one_manual_intervention_never_counted(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(2)
        report, text = count(run)
        a, b = report["ideas"]  # in the order they opened: A, then B
        assert b["manual"] and not b["completed"] and b["ended_by"] is None
        assert "a manual intervention, not counted: reduced by a sale by hand" in text
        assert report["manual_interventions"] == 1 and report["completed"] == 0
        full_sale_of_the_rest(run, s)
        assert int(run.service.coordinator.store.position(s["idea_b"]).quantity) == 0
        report, text = count(run)
        a, b = report["ideas"]
        assert b["manual"] and not b["completed"]
        assert b["ended_by"] == "a sale by hand (attributed)"  # never "publisher"
        assert not a["manual"] and not a["completed"]  # A still held: open
        assert report["manual_interventions"] == 1 and report["completed"] == 0
        assert report["remaining"] == RP.TARGET_ROUND_TRIPS
        assert "MANUAL INTERVENTIONS, never counted: 1" in text
        assert "ended by a sale by hand (attributed)" in text


def test_an_idea_reduced_by_hand_then_closed_by_the_publisher_stays_a_manual_intervention(
        tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(2)
        close = step(run, H.CLOSE, cycles=3)  # the publisher closes B (A's close came late)
        assert close["status"] == "EXECUTED", close
        assert int(run.service.coordinator.store.position(s["idea_b"]).quantity) == 0
        run.cycles(2)
        report, _ = count(run)
        b = report["ideas"][1]
        assert b["ended_by"] == "publisher" and b["manual"] and not b["completed"]
        assert report["completed"] == 0 and report["manual_interventions"] == 1


def test_the_count_s_text_never_puts_a_market_beside_two_numbers(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(2)
        _, text = count(run)
        for line in text.splitlines():
            if "TLT" in line:
                assert len(re.findall(r"\d+", line)) < 2, line
        assert SOLD  # the module's shares sold, used by the scenario above
