"""paper-portfolio-1: the campaign journal's allocation record of a sale by hand (DECIDED 94, PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The owner sells part of an idea by hand under the paper HALT and queues its attribution; the
# service applies it in its first cycle after the HALT. The execution core writes first (its
# exec_attributions row and the ledger); then runtime.portfolio.journal_allocations writes the
# campaign journal's ``allocation`` record, which the position the journal implies counts: the
# guard's position check agrees with the broker again and orders are possible. A crash between the
# two writes is repaired once, in the next cycle; the same request again writes nothing; a repeated
# allocation line is refused by the journal's integrity check. Tests' timings; invented data only.
from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_refused_close import events, step, two_ideas
from test_pf_rules import CON, MASKED, MILLION, PF1

from tradingbot.ibkr_orders import portfolio as PF
from tradingbot.ibkr_orders.counter import CounterCorrupt, CounterError
from tradingbot.runtime import paper as P
from tradingbot.runtime import portfolio as RP

SOLD = 600


# ---------------------------------------------------------------- the journal itself
def _journal(tmp_path):
    PF.init_portfolio_journal(tmp_path, PF1, MASKED, MILLION)
    j = PF.PortfolioJournal(tmp_path, PF1, MASKED)
    j.open()
    return j


def test_an_allocation_is_written_once_per_execution_and_idea_and_survives_a_restart(tmp_path):
    j = _journal(tmp_path)
    kw = {"exec_id": "e9", "con_id": CON, "side": "SELL", "shares": Decimal(SOLD),
          "request_id": "u1"}
    assert j.record_allocation(idea_id="8302:b", **kw) is True
    assert j.record_allocation(idea_id="8302:b", **kw) is False  # the same pair: nothing written
    assert j.record_allocation(idea_id="8301:a", **{**kw, "shares": Decimal(12)}) is True
    with pytest.raises(CounterError):  # a purchase is never allocated
        j.record_allocation(idea_id="8303:c", **{**kw, "side": "BUY"})
    j.close()
    again = PF.PortfolioJournal(tmp_path, PF1, MASKED)
    again.open()
    assert [(a["exec_id"], a["idea_id"], a["shares"]) for a in again.allocations] == [
        ("e9", "8302:b", "600"), ("e9", "8301:a", "12")]
    again.close()


@pytest.mark.parametrize("damage", ["repeat_pair", "edit_shares"])
def test_a_repeated_or_edited_allocation_line_is_refused_at_the_next_start(tmp_path, damage):
    import json

    from tradingbot.ibkr_orders.counter import journal_paths
    j = _journal(tmp_path)
    body = {"type": "allocation", "exec_id": "e9", "idea_id": "8302:b", "con_id": CON,
            "side": "SELL", "shares": "600", "request_id": "u1", "at": "x"}
    j.record_allocation(exec_id="e9", idea_id="8302:b", con_id=CON, side="SELL",
                        shares=Decimal(SOLD), request_id="u1")
    if damage == "repeat_pair":  # a well-chained line that breaks the rule: once per pair
        j._append(body)
    j.close()
    if damage == "edit_shares":
        path, _ = journal_paths(tmp_path, PF1.name)
        lines = path.read_text().splitlines()
        rec = json.loads(lines[-1])
        rec["shares"] = "60"
        lines[-1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        path.write_text("\n".join(lines) + "\n")
    with pytest.raises(CounterCorrupt):
        PF.PortfolioJournal(tmp_path, PF1, MASKED).open()


# ---------------------------------------------------------------- on the fake broker
def partial_sale_under_halt(run) -> dict:
    """Two ideas hold the contract; under the paper HALT the owner reduces B's stop and target by
    the shares he will sell, sells them by hand and queues the attribution. The HALT stays."""
    ref_a, ref_b = two_ideas(run)
    refs = {"A": ref_a, "B": ref_b}
    held_b = int(run.service.coordinator.store.position(K.idea_id(run, ref_b)).quantity)
    assert held_b > SOLD
    K.halt_on(run)
    run.cycles(1)
    b = K.orders_of(run, ref_b)
    K.amend_in_tws(run, b["STP"], held_b - SOLD)
    K.amend_in_tws(run, b["TGT"], held_b - SOLD)
    ex = K.by_hand(run, SOLD)
    rid = K.queue_attribution(run, K.idea_id(run, ref_b), {ex: SOLD})
    run.cycles(1)  # halted: nothing is applied
    return {"refs": refs, "exec": ex, "request": rid, "idea_b": K.idea_id(run, ref_b),
            "held_b": held_b}


def allocation_lines(run) -> list[dict]:
    return [r for r in run.journal_lines() if r["type"] == "allocation"]


def test_the_journal_record_follows_the_core_and_the_positions_agree_again(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        assert [r["status"] for r in K.requests(run)] == [None]  # queued, not applied (HALT)
        assert allocation_lines(run) == []
        K.halt_off_and_start(run)
        run.cycles(1)
        (req,) = K.requests(run)
        assert req["status"] == "APPLIED", req
        (core,) = run.service.coordinator.store.attributions()
        (line,) = allocation_lines(run)
        assert (line["exec_id"], line["idea_id"], line["shares"], line["request_id"]) == (
            s["exec"], s["idea_b"], str(SOLD), core["request_id"])
        (ev,) = events(run, RP.ALLOCATION_JOURNALED)
        assert ev["repaired"] is False and ev["request_id"] == req["uid"]  # the same cycle
        agree = run.broker.position_agreement()
        assert agree["broker"] == agree["implied"] == run.broker_position()
        # the core wrote first: its attribution journaled before the campaign journal's record
        seq = [e["event"] for e in run.service.store.events()
               if e["event"] in ("OPERATOR_ACTION", RP.ALLOCATION_JOURNALED)]
        assert seq == ["OPERATOR_ACTION", RP.ALLOCATION_JOURNALED]


def raise_b(run, s) -> tuple[dict, float]:
    """The publisher raises B's stop: an amendment, which the guard checks like any order."""
    d = step(run, H.RAISE_B)
    stop = run.tws.orders[K.orders_of(run, s["refs"]["B"])["STP"]].order.auxPrice
    return d, stop


def test_orders_are_possible_again_after_the_record(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(2)
        d, stop = raise_b(run, s)
        assert d["status"] == "EXECUTED" and stop == pytest.approx(87.10), (d, stop)


def test_without_the_record_the_guard_refuses_every_order(tmp_path, monkeypatch):
    # The mutant of the record: the core applied, the journal not written. The position the journal
    # implies stays above the broker's, so the guard refuses (POSITION_DISAGREEMENT) the amendment.
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        monkeypatch.setattr(RP, "journal_allocations", lambda service: [])  # at both calls
        K.halt_off_and_start(run)
        run.cycles(2)
        agree = run.broker.position_agreement()
        assert agree["implied"] - agree["broker"] == SOLD
        d, stop = raise_b(run, s)
        assert d["status"] != "EXECUTED" and stop == pytest.approx(86.90), (d, stop)


@pytest.mark.parametrize("crash", ["after_the_core_write", "after_the_queue_result"])
def test_a_crash_between_the_core_and_the_journal_is_repaired_once(tmp_path, monkeypatch, crash):
    from tradingbot.runtime import operator_actions as Q

    class Crash(BaseException):
        pass

    def die(*a, **k):
        raise Crash

    with H.PortfolioRun(tmp_path / "run") as run:
        partial_sale_under_halt(run)
        if crash == "after_the_core_write":  # before the queue records the result
            monkeypatch.setattr(Q.OperatorQueue, "record_result", die)
        else:  # the result recorded, the journal not written
            monkeypatch.setattr(P, "operator_requests_applied", die)
        K.halt_off_and_start(run)
        with pytest.raises(Crash):
            run.cycles(1)
        assert len(run.service.coordinator.store.attributions()) == 1  # the core's write held
        assert allocation_lines(run) == []
        monkeypatch.undo()
        run.restart()
        run.cycles(1)
        assert len(run.service.coordinator.store.attributions()) == 1  # nothing written twice
        assert len(allocation_lines(run)) == 1
        evs = events(run, RP.ALLOCATION_JOURNALED)
        assert len(evs) == 1
        agree = run.broker.position_agreement()
        assert agree["broker"] == agree["implied"]
        run.cycles(2)
        assert len(allocation_lines(run)) == 1 and len(events(run, RP.ALLOCATION_JOURNALED)) == 1
        # after_the_core_write: the request, still pending, is applied again after the restart and
        # the core answers it as already applied (the same request id: nothing written twice)
        assert [r["status"] for r in K.requests(run)] == ["APPLIED"]
        assert evs[0]["repaired"] is True  # the core's row is older than this service's start


def test_the_same_request_again_writes_nothing(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = partial_sale_under_halt(run)
        K.halt_off_and_start(run)
        run.cycles(1)
        K.queue_attribution(run, s["idea_b"], {s["exec"]: SOLD})
        run.cycles(1)
        first, again = K.requests(run)
        assert first["status"] == "APPLIED" and again["status"] == "REFUSED", again
        assert len(allocation_lines(run)) == 1
        assert run.broker.record_allocation(exec_id=s["exec"], idea_id=s["idea_b"], shares=SOLD,
                                            request_id="another") == "ALREADY"
        assert len(allocation_lines(run)) == 1


def test_paper_runtime_1_s_session_has_none_of_it(tmp_path):
    from r2p_harness import PaperRun

    from tradingbot.ibkr_orders.records import OrderModeViolation
    with PaperRun(tmp_path / "run") as run:
        run.cycles(1)
        for call in (lambda s: s.hand_executions(), lambda s: s.position_agreement(),
                     lambda s: s.record_allocation(exec_id="e", idea_id="i", shares=1,
                                                   request_id="r")):
            with pytest.raises(OrderModeViolation):
                call(run.session)
        assert not hasattr(run.broker, "record_allocation")  # the binding has no such method
