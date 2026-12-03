"""paper-portfolio-1: what a sale by hand's settlement does not cover, refused or held (PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The lead's conditions: stated plainly and tested as refused or held. A PURCHASE by hand in the
# contract (no idea can be allotted it: the halt holds, the guard refuses every order); a sale by
# hand in a contract the experiment does not hold (the session does not see it; its attribution is
# refused); an attribution to the WRONG idea that passes every check (applied, cannot be undone;
# what the ledgers, the orders and the count then show). Tests' timings; invented data only.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_hand as K
import pf_harness as H
from _ibkr_fake_tws_orders import FakeOrder
from ibapi.protobuf.Contract_pb2 import Contract as ContractProto
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from test_pf_manual_sale_journal import SOLD
from test_pf_refused_close import alerts, events, step, two_ideas

from tradingbot.runtime import portfolio as RP


def test_a_purchase_by_hand_holds_the_halt_and_the_guard_refuses(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        before = run.broker_position()
        ex = K.by_hand(run, 100, side="BUY")
        run.cycles(2)
        text = alerts(run)[RP.HAND_ALERT]
        assert f"a PURCHASE by hand of 100 (execution {ex}): not covered" in text
        assert RP.HAND_HALT in run.broker.exposure_halt
        agree = run.broker.position_agreement()
        assert agree["broker"] - agree["implied"] == 100 == run.broker_position() - before
        stop = run.tws.orders[K.orders_of(run, ref_b)["STP"]].order.auxPrice
        d = step(run, H.RAISE_B)
        assert d["status"] != "EXECUTED"
        assert run.tws.orders[K.orders_of(run, ref_b)["STP"]].order.auxPrice == stop
        run.cycles(3)
        assert RP.HAND_HALT in run.broker.exposure_halt and not events(run, RP.HAND_SETTLED)


def test_a_sale_by_hand_in_another_contract_is_not_seen_and_its_attribution_is_refused(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        tws = run.tws
        other = ContractProto(conId=4100007, symbol="ZZZ", secType="STK", currency="USD",
                              exchange="SMART", primaryExch="NASDAQ")
        oid = max(tws.orders) + 1000
        tws.orders[oid] = FakeOrder(order_id=oid, client_id=0, perm_id=next(tws._perm),
                                    contract=other,
                                    order=OrderProto(action="SELL", totalQuantity="50",
                                                     orderType="LMT", lmtPrice=10.0, tif="DAY"),
                                    transmit_present=True, held=False, status="Submitted")
        ex = tws.fill(oid, 50, 10.0)
        run.cycles(2)
        assert run.broker.hand_executions() == []  # the session reads its own contract only
        assert RP.HAND_ALERT not in alerts(run) and run.broker.exposure_halt is None
        K.queue_attribution(run, K.idea_id(run, ref_b), {ex: 50})
        run.cycles(1)
        (req,) = K.requests(run)
        assert req["status"] == "REFUSED", req
        assert run.service.coordinator.store.attributions() == []


def test_an_attribution_to_the_wrong_idea_that_passes_every_check_cannot_be_undone(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        ref_a, ref_b = two_ideas(run)
        refs = {"A": ref_a, "B": ref_b}
        ida, idb = K.idea_id(run, ref_a), K.idea_id(run, ref_b)
        held = {k: int(run.service.coordinator.store.position(v).quantity)
                for k, v in (("A", ida), ("B", idb))}
        K.halt_on(run)
        run.cycles(1)
        b = K.orders_of(run, ref_b)  # he sells from B, as he means to ...
        K.amend_in_tws(run, b["STP"], held["B"] - SOLD)
        K.amend_in_tws(run, b["TGT"], held["B"] - SOLD)
        ex = K.by_hand(run, SOLD)
        K.queue_attribution(run, ida, {ex: SOLD})  # ... and names A (A holds enough)
        K.halt_off_and_start(run)
        run.cycles(1)
        # A's stop still sells all A holds: the attribution to A waits (the review's section 6)
        assert [q["status"] for q in K.requests(run)] == [None]
        # to pass every check he must also reduce A's stop, as the alert asks: then it applies
        K.amend_in_tws(run, K.orders_of(run, ref_a)["STP"], held["A"] - SOLD)
        run.cycles(3)
        (req,) = K.requests(run)
        assert req["status"] == "APPLIED"
        r = K.row(run, "after", refs)
        assert r["ledger"] == {"A": held["A"] - SOLD, "B": held["B"]}  # both wrong, the sum right
        assert r["ledger_total"] == r["journal_implied"] == r["broker"]
        # the bot sizes each idea's stop to its wrong ledger: B's raised back to B's ledger
        assert r["stops"] == {"A": held["A"] - SOLD, "B": held["B"]} and r["excess"] == 0
        # it cannot be undone: the pair again, and B with the same execution, are refused
        K.queue_attribution(run, ida, {ex: SOLD})
        K.queue_attribution(run, idb, {ex: SOLD})
        run.cycles(1)
        assert [q["status"] for q in K.requests(run)] == ["APPLIED", "REFUSED", "REFUSED"]
        report = RP.count_round_trips(run.root / "state")
        a, b_ = report["ideas"]
        assert a["manual"] and not b_["manual"]  # A shown as the manual intervention, B not
