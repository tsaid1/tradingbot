"""paper-portfolio-1: the owner's steps for a sale by hand in a wrong order, and the alert (PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# DECIDED 94, the lead's item 4. Each cycle the service runs, when the experiment's working sales in
# the contract (an entry's stop and target counted once; its exits in flight added) exceed the
# broker's position, it alerts with the excess, the orders and what to do in TWS, and holds new
# exposure; it sends nothing for it. Under the paper HALT nothing is read, so the alert comes in the
# first cycle after it. The three wrong orders: he sells before reducing the stop and target; he
# reduces the stop and forgets the target; he reduces both and sells with no HALT, a cycle between
# (the core resizes them back to its ledger: the alert's reason shows it). Tests' timings.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from test_pf_manual_sale_halt import frames
from test_pf_manual_sale_journal import SOLD
from test_pf_refused_close import ADD_B, alerts, events, step, two_ideas

from tradingbot.runtime import portfolio as RP


def setup(run) -> dict:
    ref_a, ref_b = two_ideas(run)
    refs = {"A": ref_a, "B": ref_b}
    ids = {k: K.idea_id(run, v) for k, v in refs.items()}
    held = {k: int(run.service.coordinator.store.position(v).quantity) for k, v in ids.items()}
    return {"refs": refs, "ids": ids, "held": held, "b": K.orders_of(run, ref_b)}


def test_he_sells_before_reducing_the_stop_and_the_target(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        s = setup(run)
        sent = frames(run)
        ex = K.by_hand(run, SOLD)  # no HALT, nothing reduced yet; the service runs a cycle
        run.cycles(1)
        r = K.row(run, "sold first", s["refs"])
        assert r["excess"] == SOLD
        text = alerts(run)[RP.SELLS_ALERT]
        assert f"exceed the broker's position ({r['broker']}) by {SOLD}" in text
        for k in ("A", "B"):
            assert f"stop {run.service.coordinator.store.position(s['ids'][k]).stop_ref}" in text
        assert "reduce the stop AND the target of the idea you sold by hand" in text
        assert f"would be short {SOLD}" in text
        assert RP.SELLS_HALT in run.broker.exposure_halt
        assert events(run, RP.SELLS_SEEN)[-1]["excess"] == SOLD
        add = step(run, ADD_B)
        assert add["status"] == "HOLD", add
        assert frames(run) == sent  # nothing sent for any of it
        # he then follows the alert: the HALT, both reduced, the attribution, the HALT removed
        K.halt_on(run)
        run.cycles(1)
        K.amend_in_tws(run, s["b"]["STP"], s["held"]["B"] - SOLD)
        K.amend_in_tws(run, s["b"]["TGT"], s["held"]["B"] - SOLD)
        K.queue_attribution(run, s["ids"]["B"], {ex: SOLD})
        K.halt_off_and_start(run)
        run.cycles(2)
        r = K.row(run, "followed the alert", s["refs"])
        assert r["excess"] == 0 and r["ledger_total"] == r["journal_implied"] == r["broker"]
        assert RP.SELLS_ALERT not in alerts(run) and run.broker.exposure_halt is None
        assert events(run, RP.SELLS_SEEN)[-1]["excess"] == 0  # its end journaled


def test_he_reduces_the_stop_and_forgets_the_target(tmp_path):
    # The target alone still covers the shares sold. After the HALT the attribution waits (the
    # review's section 6: never applied while an order of the bot still sells the shares sold):
    # nothing applied, the queue's alert names the target and the quantity, the sales alert the
    # excess; new exposure held. He reduces the target in TWS: the next cycle applies it.
    from tradingbot.runtime import paper as P
    with H.PortfolioRun(tmp_path / "run") as run:
        s = setup(run)
        K.halt_on(run)
        run.cycles(1)
        K.amend_in_tws(run, s["b"]["STP"], s["held"]["B"] - SOLD)  # the target left as it is
        ex = K.by_hand(run, SOLD)
        window = K.row(run, "under the HALT", s["refs"])
        assert window["excess"] == SOLD  # the fake's own record: the window of the wrong order
        K.queue_attribution(run, s["ids"]["B"], {ex: SOLD})
        K.halt_off_and_start(run)
        run.cycles(1)
        assert [r["status"] for r in K.requests(run)] == [None]
        tgt = run.service.coordinator.store.position(s["ids"]["B"]).target_ref
        assert (f"its target {tgt} from {s['held']['B']} to {s['held']['B'] - SOLD}"
                in alerts(run)[P.PAPER_QUEUE_ALERT])
        assert RP.SELLS_ALERT in alerts(run) and run.broker.exposure_halt
        K.amend_in_tws(run, s["b"]["TGT"], s["held"]["B"] - SOLD)  # as the alert says
        run.cycles(1)
        r = K.row(run, "a cycle later", s["refs"])
        assert K.requests(run)[-1]["status"] == "APPLIED" and r["excess"] == 0
        assert RP.SELLS_ALERT not in alerts(run)
        run.cycles(1)
        assert run.broker.exposure_halt is None


def test_he_reduces_both_and_sells_with_no_halt_a_cycle_between(tmp_path):
    # B1: the core resizes them back to its ledger before the sale; the alert's reason says so
    with H.PortfolioRun(tmp_path / "run") as run:
        s = setup(run)
        K.amend_in_tws(run, s["b"]["STP"], s["held"]["B"] - SOLD)
        K.amend_in_tws(run, s["b"]["TGT"], s["held"]["B"] - SOLD)
        run.cycles(1)
        r = K.row(run, "a cycle after his reduction", s["refs"])
        assert r["stops"]["B"] == s["held"]["B"]  # resized back by the core
        K.by_hand(run, SOLD)
        run.cycles(1)
        text = alerts(run)[RP.SELLS_ALERT]
        stop = run.service.coordinator.store.position(s["ids"]["B"]).stop_ref
        assert (f"stop {stop} for {s['held']['B']} (resized by the bot from "
                f"{s['held']['B'] - SOLD} to {s['held']['B']} at") in text, text
        assert f"by {SOLD}" in text and RP.SELLS_HALT in run.broker.exposure_halt
        assert "set the HALT" in alerts(run)[RP.HAND_ALERT]


def test_no_alert_while_an_entry_s_children_wait_for_it(tmp_path):
    # A working entry's stop and target sell at most what it has filled: no false alarm.
    with H.PortfolioRun(tmp_path / "run", autofill=False) as run:
        run.post(H.OPEN_A)
        run.cycles(1)  # the entry is sent and works (not filled); its stop waits for it
        working = [f for f in run.tws.orders.values() if f.working]
        assert {f.order.action for f in working} == {"BUY", "SELL"}, working
        assert run.broker_position() == 0
        assert RP.SELLS_ALERT not in alerts(run)
        assert not [e for e in events(run, RP.SELLS_SEEN) if e["excess"]]


def test_a_pair_the_broker_lists_with_another_type_is_counted_apart(tmp_path):
    # The review's C3, every cycle and not only after a sale by hand: a stop and target count once
    # only as a confirmed pair (the broker's listing echoed their group with the pinned type). The
    # broker lists B's pair with type 3: each counts in full, the sales exceed the position, the
    # alert says why, new exposure is held; nothing is sent for it.
    with H.PortfolioRun(tmp_path / "run") as run:
        s = setup(run)
        for f in run.tws.orders.values():
            if f.order.orderRef.endswith((f"{s['refs']['B']}.STP", f"{s['refs']['B']}.TGT")):
                f.order.ocaType = 3
        run.restart()
        sent = frames(run)
        run.cycles(1)
        text = alerts(run)[RP.SELLS_ALERT]
        assert "not listed as one-cancels-all with block: counted apart" in text
        assert f"by {s['held']['B']}" in text and RP.SELLS_HALT in run.broker.exposure_halt
        assert frames(run) == sent
