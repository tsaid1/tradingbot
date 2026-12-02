"""THE NARROW RETRY WHILE HALTED (the owner's decision of 2 December 2026, DECIDED 78, point 3;
correction round 2), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real
``ibapi``. No socket, no private file, invented data only.

When the HALT was written because the sibling of a SOLD exit could not be confirmed cancelled, the
halted runtime keeps retrying the cancel of THAT ONE order (its id and reference, named durably
beside the marker before the marker), at most every ``HALT_RETRY_SECONDS``, and verifies each
attempt by a read. It sends that cancel only while the broker's own executions confirm the sale of
the pair's other exit, the broker holds no share, and the order is listed working as named.
Nothing else acts while halted. The retry stops for good when a read shows the order Cancelled or
Filled (alerted); the HALT itself stays. Across a restart the HALT, its alert and the retry carry
on from the record; a HALT of any other kind retries nothing.
"""
from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws import error_frame
from _ibkr_fake_tws_orders import FakeOrder
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from r2p_harness import ENTRY_TEXT, PaperRun
from test_r2p_cancels import at_the_cap
from test_r2p_lockout import READS, acting_calls, lock_out
from test_r2p_sibling import cancels, fired_stop, received

from tradingbot.ibkr_orders import runtime_binding as RB
from tradingbot.runtime import paper as P

INTERVAL = 0.5  # the retry's interval in these tests (production: RB.HALT_RETRY_SECONDS, 5 s)


def refuse_first(run: PaperRun, oid: int, n: int) -> None:
    """The broker refuses the first ``n`` cancels of ``oid`` (error 10148, the order keeps
    working), then cancels it as usual."""
    real, refused = run.tws.on["CANCEL_ORDER"], []

    def cancel(s, conn, req):
        if req.orderId == oid and len(refused) < n:
            refused.append(req.orderId)
            conn.push(error_frame(req.orderId, 10148, f"OrderId {req.orderId} that needs to be "
                                                      "cancelled cannot be cancelled"))
            return None
        return real(s, conn, req)

    run.tws.on["CANCEL_ORDER"] = cancel


def halted(run: PaperRun, refusals: int, *, sold=None) -> tuple[int, int]:
    """The stop sells with the broker's group off; the product's own cancel of the target is
    refused: HALT, naming the target for the retry."""
    run._set(RB, "HALT_RETRY_SECONDS", INTERVAL)
    stop, target = sold or fired_stop(run)
    refuse_first(run, target, refusals)
    assert run.cycle().skipped == "paper_halt"
    assert run.broker.halted().startswith("SIBLING EXIT POSSIBLY STILL WORKING")
    return stop, target


def attempts(run: PaperRun) -> list[dict]:
    return [e["detail"] for e in run.service.store.events()
            if e["event"] in ("PAPER_HALT_RETRY", "PAPER_HALT_RETRY_ENDED")]


def alert(run: PaperRun, key: str) -> dict | None:
    return next((a for a in run.service.store.alerts(open_only=True) if a["key"] == key), None)


def marker(run: PaperRun):
    return run.config.paths.state_dir / P.PAPER_HALT_FILE


# ================================================================== the outcomes


def test_the_cancel_refused_twice_then_accepted(tmp_path):
    with PaperRun(tmp_path) as run:
        stop, target = halted(run, refusals=3)  # the securing's cancel, then two attempts
        named = json.loads(marker(run).with_name(RB.HALT_RETRY_FILE).read_text())
        assert (named["order_id"], named["filled_id"]) == (target, stop)  # durably, by id
        assert named["order_ref"].endswith(".TGT") and named["outcome"] is None  # and reference
        assert "retries it, and only it" in run.broker.halted()
        t0 = time.monotonic()
        run.service._paper_wait(5.0, time.sleep)  # ended early by the outcome
        assert time.monotonic() - t0 < 4.0
        run.cycle()
        assert [a.get("outcome") for a in attempts(run)] == [None, None, "CANCELLED"]
        assert all(a["read_before"]["pair_sale_confirmed"] for a in attempts(run))
        assert all("read_after" in a for a in attempts(run))  # every attempt verified by a read
        assert cancels(run) == [target] * 4 and run.tws.orders[target].status == "Cancelled"
        # the HALT stays: the marker, every cycle skipped, both alerts open
        assert marker(run).exists() and run.cycle().skipped == "paper_halt"
        assert alert(run, "PAPER:HALT") is not None
        done = alert(run, "PAPER:HALT_RETRY")
        assert done["kind"] == "PAPER_HALT_SIBLING_CANCELLED" and "The HALT stays" in done["detail"]
        # and the retry has stopped for good
        seen = len(run.tws.requests)
        run.service._paper_wait(1.5, time.sleep)
        run.cycle()
        assert len(run.tws.requests) == seen


def test_never_accepted_the_retry_goes_on_at_its_interval_and_nothing_else_acts(tmp_path):
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=1000)
        acting = acting_calls(run)
        seen = len(run.tws.requests)
        run.post(ENTRY_TEXT)  # an instruction while halted: never read
        t0 = time.monotonic()
        run.service._paper_wait(2.3, time.sleep)  # the whole wait: no busy loop
        waited = time.monotonic() - t0
        run.cycle()
        assert waited >= 2.3
        tried = attempts(run)
        assert 2 <= len(tried) <= waited / INTERVAL + 1  # never more often than its interval
        assert all(a.get("outcome") is None and "CancelFailed" in a["cancel"] for a in tried)
        assert cancels(run) == [target] * (1 + len(tried))  # one cancel per attempt
        assert {n for n, _ in run.tws.requests[seen:]} <= READS | {"CANCEL_ORDER"}
        assert acting == [] and len(run.decisions()) == 1
        assert alert(run, "PAPER:HALT") is not None and alert(run, "PAPER:HALT_RETRY") is None


def test_the_sibling_fills_during_the_retry(tmp_path):
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=1000)
        run.service._paper_wait(0.8, time.sleep)  # one attempt, refused
        sent = len(cancels(run))
        run.tws.fill(target, 1, run.tws.bid)  # the target sells too: the account is short
        run.service._paper_wait(2.0, time.sleep)
        run.cycle()
        last = attempts(run)[-1]
        assert last["outcome"] == "FILLED" and "cancel" not in last  # read first: none sent
        assert len(cancels(run)) == sent
        filled = alert(run, "PAPER:HALT_RETRY")
        assert filled["kind"] == "PAPER_HALT_SIBLING_FILLED"
        assert "buy any short back by hand" in filled["detail"]
        assert any(k == "PAPER_HALT_SIBLING_FILLED" and "SHORT" in title  # notified at once
                   for k, title, _ in run.notifier.sent)
        assert run.broker.halted() is not None and run.broker_position() == -1
        n = len(run.tws.requests)
        run.service._paper_wait(1.2, time.sleep)
        assert len(run.tws.requests) == n  # stopped for good; buying back stays with the owner


def test_a_restart_between_attempts(tmp_path):
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=2)
        run.service._paper_wait(0.8, time.sleep)  # attempt 1: refused
        run.cycle()
        assert [a.get("outcome") for a in attempts(run)] == [None]
        text = run.broker.halted()
        run.restart()
        assert run.broker.halted() == text and run.broker.halt_retry()["attempts"] == 1
        run.cycle()  # the new process resumes from the record: attempt 2, accepted
        assert [a.get("outcome") for a in attempts(run)] == [None, "CANCELLED"]
        assert attempts(run)[-1]["attempt"] == 2 and attempts(run)[-1]["order_id"] == target
        assert run.tws.orders[target].status == "Cancelled"
        assert alert(run, "PAPER:HALT") is not None  # kept across the restart
        assert alert(run, "PAPER:HALT_RETRY")["kind"] == "PAPER_HALT_SIBLING_CANCELLED"
        run.restart()  # ended: a later process retries nothing, the HALT and its alerts stay
        seen = len(run.tws.requests)
        run.cycles(2)
        assert len(run.tws.requests) == seen and alert(run, "PAPER:HALT_RETRY") is not None


def test_the_session_disconnected_the_read_fails_and_nothing_is_assumed(tmp_path):
    with PaperRun(tmp_path) as run:
        halted(run, refusals=1000)
        sent = len(cancels(run))
        run.session.disconnect()
        run.service._paper_wait(1.3, time.sleep)
        run.cycle()
        tried = attempts(run)
        assert tried and all("read_error" in a["read_before"] for a in tried)
        assert all(a.get("outcome") is None and "cancel" not in a for a in tried)
        assert "nothing is assumed" in tried[-1]["not_sent"]
        assert len(cancels(run)) == sent and run.broker.halt_retry()["outcome"] is None
        assert alert(run, "PAPER:HALT") is not None and alert(run, "PAPER:HALT_RETRY") is None


# ================================================================== what it never touches


def test_a_halt_of_another_kind_retries_nothing(tmp_path):
    """Both exits sold; a HALT marker the owner placed by hand; a retry record left beside a
    marker the owner rewrote: nothing is retried."""
    with PaperRun(tmp_path) as run:  # both exits sold
        run._set(RB, "HALT_RETRY_SECONDS", INTERVAL)
        _, target = fired_stop(run)
        run.tws.fill(target, 1, run.tws.bid)
        run.cycle()
        assert run.broker.halted().startswith("BOTH index exits sold")
        assert run.broker.halt_retry() is None
        assert not marker(run).with_name(RB.HALT_RETRY_FILE).exists()
        seen = len(run.tws.requests)
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        assert len(run.tws.requests) == seen and attempts(run) == []
    with PaperRun(tmp_path / "by hand") as run:  # the owner's own marker, a record left behind
        run._set(RB, "HALT_RETRY_SECONDS", INTERVAL)
        _, target = halted(run, refusals=1000)
        marker(run).write_text("HALTED BY THE OWNER\n")
        run.restart()
        assert run.broker.halted() == "HALTED BY THE OWNER"
        assert marker(run).with_name(RB.HALT_RETRY_FILE).exists()  # stale: not this marker's
        assert run.broker.halt_retry() is None
        seen = len(run.tws.requests)
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        assert len(run.tws.requests) == seen and attempts(run) == []


def test_never_without_the_executions_confirming_the_pairs_sale(tmp_path):
    """After a restart the broker's executions no longer show the stop's sale (TWS restarted, for
    example): the retry reads, sends nothing, and says why."""
    with PaperRun(tmp_path) as run:
        halted(run, refusals=1000)
        sent = len(cancels(run))
        run.tws.execs.clear()
        run.restart()
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        tried = attempts(run)
        assert tried and all(a["read_before"]["pair_sale_confirmed"] is False for a in tried)
        assert all("do not confirm the sale" in a["not_sent"] for a in tried)
        assert len(cancels(run)) == sent


def test_never_while_the_broker_holds_a_share(tmp_path):
    """The broker holds a share again (bought by hand by another client): the named order may be
    its protection, the ledger disagrees; the retry sends nothing and says so."""
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=1000)
        sent = len(cancels(run))
        spy = run.tws.orders[target].contract
        fo = FakeOrder(order_id=90002, client_id=0, perm_id=990002, contract=spy,
                       order=OrderProto(action="BUY", totalQuantity="1", orderType="MKT",
                                        tif="DAY"), transmit_present=True, held=False,
                       status="Submitted")
        run.tws.orders[fo.order_id] = fo
        run.tws.fill(fo.order_id, 1, run.tws.ask)
        assert run.broker_position() == 1
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        tried = attempts(run)
        assert tried and all("the broker holds 1 share(s)" in a["not_sent"] for a in tried)
        assert len(cancels(run)) == sent


def test_never_an_order_the_halt_did_not_name(tmp_path):
    """The id the HALT named is listed under another reference (an id reused): nothing is sent."""
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=1000)
        sent = len(cancels(run))
        run.tws.orders[target].order.orderRef = "paper-runtime-1:TB-ANOTHER.TGT"
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        tried = attempts(run)
        assert tried and all("is not the one named" in a["not_sent"] for a in tried)
        assert len(cancels(run)) == sent


def test_a_hand_edited_record_naming_an_order_outside_the_pair_cancels_nothing(tmp_path):
    """The review of e797369, (d): the retry's record names its order by id and reference and
    belongs to the standing marker by the marker's digest; a hand edit of the id and reference
    alone keeps that digest. At every attempt the named order and the sold exit must be the two
    recorded exits of ONE group (the binding's record of what it sent): another own SELL order,
    listed working under the reference written, is never cancelled."""
    from tradingbot.ibkr_orders.caps import PAPER_RUNTIME_1
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=1000)
        own = run.tws.orders[target]
        fo = FakeOrder(order_id=90003, client_id=own.client_id, perm_id=990003,
                       contract=own.contract,
                       order=OrderProto(action="SELL", totalQuantity="1", orderType="LMT",
                                        lmtPrice=700.0, tif="DAY",
                                        orderRef=PAPER_RUNTIME_1.ref_prefix + "TB-OTHER.SELL"),
                       transmit_present=True, held=False, status="Submitted")
        run.tws.orders[fo.order_id] = fo
        path = marker(run).with_name(RB.HALT_RETRY_FILE)
        record = json.loads(path.read_text())
        record.update(order_id=fo.order_id, order_ref="TB-OTHER.SELL")  # the digest kept
        path.write_text(json.dumps(record))
        run.restart()
        assert run.broker.halt_retry()["order_id"] == fo.order_id  # the edit is taken as named
        run.service._paper_wait(1.2, time.sleep)
        run.cycle()
        tried = [a for a in attempts(run) if a["order_id"] == fo.order_id]
        assert tried and all(a["read_before"]["listed_ref"] == "TB-OTHER.SELL" for a in tried)
        assert all(a["read_before"]["one_group"] is False for a in tried)
        assert all("not the two recorded exits of one group" in a["not_sent"] for a in tried)
        assert fo.order_id not in cancels(run) and fo.status == "Submitted"


def test_the_cap_and_the_guard_untouched_a_cancel_passes_its_own_permit(tmp_path):
    """At 6 of 6: the retry's cancel is not counted and not guarded; it leaves with its own
    permit (it reaches the broker); every frame stays refused while halted."""
    with PaperRun(tmp_path) as run:
        run._set(RB, "HALT_RETRY_SECONDS", INTERVAL)
        stop, target = at_the_cap(run)
        run.tws.oca_broker_cancels = False
        run.tws.set_index(6719.0)
        received(run, stop)
        halted(run, refusals=1, sold=(stop, target))
        places = [e for e in run.session.order_events if e["event"] == "SENT_PLACE"]
        run.service._paper_wait(2.0, time.sleep)
        run.cycle()
        assert attempts(run)[-1]["outcome"] == "CANCELLED"
        assert run.tws.orders[target].status == "Cancelled"  # reached the broker: permitted
        assert run.submissions() == 6  # never counted
        assert [e for e in run.session.order_events if e["event"] == "SENT_PLACE"] == places
        buy = run.session._tracks[run.frames()[0]["order_id"]].proposed
        assert run.session.pre_send_check(buy, "PARENT").startswith("PAPER_HALT")


def test_the_identity_lockout_and_the_retry_together(tmp_path):
    """Under a lockout the retry's cancel is part of the securing the lockout's exception allows;
    nothing else acts."""
    with PaperRun(tmp_path) as run:
        _, target = halted(run, refusals=2)
        lock_out(run)
        acting = acting_calls(run)
        seen = len(run.tws.requests)
        run.service._paper_wait(1.5, time.sleep)
        run.cycle()
        assert attempts(run)[-1]["outcome"] == "CANCELLED"
        assert run.tws.orders[target].status == "Cancelled"
        assert acting == [] and {n for n, _ in run.tws.requests[seen:]} <= READS | {
            "CANCEL_ORDER"}
