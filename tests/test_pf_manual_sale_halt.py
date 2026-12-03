"""paper-portfolio-1: a sale by hand under the paper HALT, the first cycle after it, the halt (PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# DECIDED 94, the lead's item 3. Under the paper HALT the service applies nothing (today's
# behaviour); the queued attribution is applied in the first cycle after the HALT is removed, and in
# that cycle the core's attribution and the campaign journal's record come BEFORE any post read and
# before any order frame. New exposure stays halted from the moment the session sees a sale by hand
# until it is attributed in full AND the ledger, the position the campaign journal implies, the
# broker's position and the remaining stops agree; also while its attribution is queued and not
# applied, and while one is refused (the alert says why and what the owner types). What lifts it
# is journaled (PAPER_PORTFOLIO_SALE_BY_HAND_SETTLED, the four side by side). Tests' timings.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_journal import SOLD, allocation_lines, partial_sale_under_halt
from test_pf_refused_close import ADD_B, alerts, events, step, two_ideas

from tradingbot.execution import settlement
from tradingbot.runtime import portfolio as RP

ACTS = ("PLACE_ORDER", "CANCEL_ORDER")


def frames(run) -> int:
    return sum(1 for name, _ in run.tws.requests if name in ACTS)


def test_under_the_paper_halt_nothing_is_applied_and_nothing_is_sent(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        partial_sale_under_halt(run)
        sent = frames(run)
        run.post(H.RAISE_B)
        run.cycles(5)
        assert frames(run) == sent
        assert [r["status"] for r in K.requests(run)] == [None]
        assert run.service.coordinator.store.attributions() == [] and allocation_lines(run) == []


def test_the_first_cycle_after_the_halt_settles_before_any_post_read_and_any_frame(tmp_path,
                                                                                     monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        run.post(H.RAISE_B)  # waiting for the first cycle that reads posts
        K.halt_off_and_start(run)
        order: list[tuple[str, int]] = []
        core_attribute, journal = settlement.attribute_executions, RP.journal_allocations
        read = run.service._poll_and_process

        def attribute(*a, **k):
            out = core_attribute(*a, **k)
            order.append(("core attribution", frames(run)))
            return out

        def record(service):
            out = journal(service)
            order.append(("journal record", frames(run)))
            return out

        def posts(*a, **k):
            order.append(("post read", frames(run)))
            return read(*a, **k)

        monkeypatch.setattr(settlement, "attribute_executions", attribute)
        monkeypatch.setattr(RP, "journal_allocations", record)
        monkeypatch.setattr(run.service, "_poll_and_process", posts)
        sent = frames(run)
        run.cycle()
        # (the journaling runs again in the cycle's refresh, after the post: idempotent)
        assert [o[0] for o in order][:3] == ["core attribution", "journal record", "post read"]
        assert all(n == sent for _, n in order[:3])  # no order frame before any of the three
        assert frames(run) > sent  # the stop's raise read from the post, sent after
        (settled,) = events(run, RP.HAND_SETTLED)
        assert settled["executions"] == [s["exec"]]
        assert settled["ledger"] == settled["journal_implied"] == settled["broker"] \
            == run.broker_position()
        assert settled["stops"][s["idea_b"]] == s["held_b"] - SOLD
        assert run.broker.exposure_halt is None and RP.HAND_ALERT not in alerts(run)


def sold_by_hand_while_running(run) -> dict:
    """No HALT: the owner reduces B's stop and target, sells by hand; the service keeps cycling."""
    ref_a, ref_b = two_ideas(run)
    held_b = int(run.service.coordinator.store.position(K.idea_id(run, ref_b)).quantity)
    b = K.orders_of(run, ref_b)
    K.amend_in_tws(run, b["STP"], held_b - SOLD)
    K.amend_in_tws(run, b["TGT"], held_b - SOLD)
    ex = K.by_hand(run, SOLD)
    run.cycles(1)
    return {"refs": {"A": ref_a, "B": ref_b}, "exec": ex, "idea_b": K.idea_id(run, ref_b),
            "idea_a": K.idea_id(run, ref_a), "held_b": held_b}


def test_the_halt_holds_while_not_attributed_queued_or_refused_and_lifts_journaled(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = sold_by_hand_while_running(run)
        (seen,) = events(run, RP.HAND_SEEN)
        assert seen["exec_id"] == s["exec"] and seen["side"] == "SELL"
        text = alerts(run)[RP.HAND_ALERT]
        assert f"a sale by hand of {SOLD} (execution {s['exec']}), {SOLD} not attributed" in text
        for idea in (s["idea_a"], s["idea_b"]):  # the exact command for each idea it may be
            assert RP.attribute_command(idea, {s["exec"]: SOLD}) in text
        assert "attribute it TODAY" in text and "set the HALT" in text
        assert RP.HAND_HALT in run.broker.exposure_halt
        add = step(run, ADD_B)  # held: the core's own UNPROTECTED_POSITION (the ledger holds more
        assert add["status"] == "HOLD", add  # than the broker) holds it too; its code comes first
        assert {RP.EXPOSURE_HALT, RP.HAND_HALT} & set(add["reasons"]), add

        # refused: the owner types more than the execution sold
        K.queue_attribution(run, s["idea_b"], {s["exec"]: SOLD + 1})
        run.cycles(1)
        (req,) = K.requests(run)
        assert req["status"] == "REFUSED"
        text = alerts(run)[RP.HAND_ALERT]
        assert f"(request {req['id']}) was REFUSED: {', '.join(req['reasons'])}" in text
        assert RP.attribute_command(s["idea_b"], {s["exec"]: SOLD}) in text
        assert RP.HAND_HALT in (run.broker.exposure_halt or "")

        # queued, not yet applied (before the next cycle): the halt says so
        rid = K.queue_attribution(run, s["idea_b"], {s["exec"]: SOLD})
        problem = RP.exposure_problem(run.service)
        assert f"its attribution is queued (request {rid})" in problem

        run.cycles(1)  # applied, journaled; the four agree: the sale is settled, journaled
        assert K.requests(run)[-1]["status"] == "APPLIED"
        (settled,) = events(run, RP.HAND_SETTLED)
        assert settled["ledger"] == settled["journal_implied"] == settled["broker"]
        assert settled["stops"] == {s["idea_a"]: settled["stops"][s["idea_a"]],
                                    s["idea_b"]: s["held_b"] - SOLD}
        assert RP.HAND_HALT not in (run.broker.exposure_halt or "")
        assert RP.HAND_ALERT not in alerts(run)
        run.cycles(1)  # the core's own exceptions resolve at its next sync: the halt lifts
        assert run.broker.exposure_halt is None and events(run, RP.EXPOSURE_LIFTED)
        add = step(run, ADD_B)
        assert add["status"] == "EXECUTED", add
        run.cycles(2)
        assert len(events(run, RP.HAND_SETTLED)) == 1  # settled once; remembered


def test_the_halt_survives_a_restart_before_the_attribution(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = sold_by_hand_while_running(run)
        run.restart()
        run.cycles(1)
        assert RP.HAND_HALT in (run.broker.exposure_halt or "")
        assert len(events(run, RP.HAND_SEEN)) == 1  # remembered, not seen twice
        K.queue_attribution(run, s["idea_b"], {s["exec"]: SOLD})
        run.cycles(2)
        assert run.broker.exposure_halt is None and events(run, RP.HAND_SETTLED)


def test_an_attribution_waits_while_the_idea_s_orders_still_sell_the_shares_sold(tmp_path):
    # The review's section 6: an allocation must not make the guard agree while a stop of the bot
    # still works for the shares sold. Under the HALT he sells without reducing B's stop and
    # target, and queues the attribution: after the HALT it is NOT applied (nothing in the queue
    # is), the alert says which orders to reduce to how much; nothing is sent (the guard still
    # refuses every order). Once he reduces both in TWS, the next cycle applies it.
    from tradingbot.runtime import paper as P
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        K.halt_on(run)
        run.cycles(1)
        ex = K.by_hand(run, SOLD)
        rid = K.queue_attribution(run, idea_b, {ex: SOLD})
        sent = frames(run)
        K.halt_off_and_start(run)
        run.cycles(2)
        assert [r["status"] for r in K.requests(run)] == [None]
        assert run.service.coordinator.store.attributions() == []
        pos = run.service.coordinator.store.position(idea_b)
        text = alerts(run)[P.PAPER_QUEUE_ALERT]
        assert (f"(request {rid}) waits" in text and f"its stop {pos.stop_ref} from {held_b} to "
                f"{held_b - SOLD} and its target {pos.target_ref} from {held_b} to "
                f"{held_b - SOLD}" in text), text
        assert frames(run) == sent and RP.HAND_HALT in run.broker.exposure_halt
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED"
        assert events(run, RP.HAND_SETTLED) and P.PAPER_QUEUE_ALERT not in alerts(run)


def test_attributed_with_the_stop_lowered_too_far_the_halt_waits_for_the_four_to_agree(tmp_path):
    # He lowers B's stop below what B keeps (the attribution may then apply) and the target to it.
    # In the first cycle the ledger, the journal and the broker agree but B's stop does not cover
    # what B keeps: the halt holds ("waiting for ... to agree"); the core sizes the stop up to
    # B's ledger in its next cycle, and only then is the sale settled.
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        K.halt_on(run)
        run.cycles(1)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD - 24)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        ex = K.by_hand(run, SOLD)
        K.queue_attribution(run, idea_b, {ex: SOLD})
        K.halt_off_and_start(run)
        run.cycles(1)
        assert K.requests(run)[-1]["status"] == "APPLIED"
        assert "the sale by hand is attributed; waiting for the ledger" in alerts(run)[RP.HAND_ALERT]
        assert RP.HAND_HALT in run.broker.exposure_halt and not events(run, RP.HAND_SETTLED)
        run.cycles(2)
        (settled,) = events(run, RP.HAND_SETTLED)
        assert settled["stops"][idea_b] == held_b - SOLD
