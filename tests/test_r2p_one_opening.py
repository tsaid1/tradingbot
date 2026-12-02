"""ONE OPENING PER JOURNAL (correction round 1, item 8: the lead's decision on the review's condition
(b) 2, the owner's to reverse), offline, on the FAKE SDK session (``tests/r2p_harness.py``).
Requires the real ``ibapi``. No socket, no private file, invented data only.

The review showed that the cap of 6 does not keep the journal to one sequence: after an index-fired
exit (3 used) or an unfilled entry (3 used) a second bracket of 3 fits. The rule now: once the
experiment's submission journal holds an opening, a second opening is refused with its own code,
whatever the count; by the binding before the order session, and again at each frame
(``pre_send_check``).
"""
from __future__ import annotations

import time

import pytest

pytest.importorskip("ibapi")

from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, PaperRun
from test_r2p_end_to_end import opened
from test_r2p_timing import submit_errors, unfilled_entry

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import runtime_binding as RB

CAP = C.PAPER_RUNTIME_1.max_submissions


def second_opening(run: PaperRun, *, close_first: bool = True) -> dict:
    """The publisher closes the first idea (nothing is held: nothing is sent for it), then opens
    a new one: the second opening of the journal."""
    if close_first:
        run.post(CLOSE_TEXT)
        run.cycle()
        assert run.decisions()[-1]["action"] == "CLOSE"
    run.advance(1)
    run.post(ENTRY_TEXT)
    run.cycle()
    return run.decisions()[-1]


def assert_refused_by_the_rule(run: PaperRun, frames: int, used: int) -> None:
    d = run.decisions()[-1]
    assert (d["action"], d["status"]) == ("OPEN", "REJECTED"), d
    error = submit_errors(run)[-1]
    assert error.startswith(RB.ONE_OPENING) and "nothing was sent" in error, error
    assert len(run.frames()) == frames and run.submissions() == used


def test_after_an_index_fired_exit_a_second_bracket_that_fits_the_cap_is_refused(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        run.tws.set_index(6649.0)  # the stop sells; the broker cancels the target
        run.cycles(2)
        assert run.ledger() == [0] and run.submissions() == 3  # 3 + 3 would fit the cap of 6
        run.tws.set_index(6800.25)  # the index back where the next post says it is
        second_opening(run)
        assert_refused_by_the_rule(run, frames=3, used=3)


def test_after_an_unfilled_entry_a_second_bracket_is_refused(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        unfilled_entry(run)
        run.advance(4)
        run.service._paper_wait(0.3, time.sleep)  # cancelled at its deadline
        run.cycles(2)
        assert run.decisions()[-1]["status"] == "CANCELLED" and run.submissions() == 3
        second_opening(run)
        assert_refused_by_the_rule(run, frames=3, used=3)


def test_after_a_publisher_close_the_refusal_is_the_rules_not_the_caps(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        run.post(CLOSE_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.submissions() == 4 < CAP  # 3 more would not fit; the rule refuses first
        second_opening(run, close_first=False)
        assert_refused_by_the_rule(run, frames=4, used=4)


def test_the_rule_holds_at_the_frame_and_spares_the_first_opening(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        buy = None

        def first_frame_check(p, kind):
            nonlocal buy
            out = check(p, kind)
            if p.action == "BUY" and buy is None:
                buy = (p, kind, out)
            return out

        check = run.session.pre_send_check
        run.session.pre_send_check = first_frame_check
        unfilled_entry(run)
        p, kind, out = buy
        assert (kind, out) == ("PARENT", None)  # the first opening passes the rule
        run.session.pre_send_check = check
        assert run.session.pre_send_check(p, "PARENT").startswith(RB.ONE_OPENING)
        assert run.session.pre_send_check(p, "SINGLE").startswith(RB.ONE_OPENING)
        assert run.session.pre_send_check(p, "MODIFY") is None  # an amendment is no opening
