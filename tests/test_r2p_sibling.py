"""THE SIBLING EXIT on the runtime path (correction round 1, the independent review's section 4 and
10 (c)), offline, on the FAKE SDK session (``tests/r2p_harness.py``). Requires the real ``ibapi``.
No socket, no private file, invented data only.

Once either index exit of the pair has reported a fill, the other must be Cancelled by the broker
within ``SIBLING_WAIT_SECONDS`` of the fill's receipt, otherwise the product cancels it; either way a
read confirms it gone and Cancelled. A cancel that cannot be confirmed HALTS: no further cycle acts,
and the alert names the order and says to cancel it in TWS at once. Any working order of the
experiment while the ledger or the broker holds no share is an open exception that blocks every
opening (``runtime.paper.working_while_flat``).
"""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

from _ibkr_fake_tws import error_frame
from _ibkr_fake_tws_orders import FakeOrder
from ibapi.protobuf.Order_pb2 import Order as OrderProto
from r2p_harness import ENTRY_TEXT, PaperRun
from test_r2p_end_to_end import assert_flat_and_reconciled, opened, working_at_the_fake

from tradingbot.ibkr_orders import runtime_binding as RB
from tradingbot.runtime import paper as P


def fired_stop(run: PaperRun) -> tuple[int, int]:
    """The pair placed, the broker's one-cancels-all group switched off, the stop released by an
    index print and filled: the share is sold and the target still works at the broker."""
    opened(run)
    stop, target = (f["order_id"] for f in run.frames()[1:])
    run.tws.oca_broker_cancels = False
    run.tws.set_index(6649.0)
    assert run.tws.orders[stop].status == "Filled"
    assert run.tws.orders[target].status == "PreSubmitted"  # nothing secured it yet
    received(run, stop)
    return stop, target


def received(run: PaperRun, oid: int) -> float:
    """When the session received the first fill report of ``oid`` (its callbacks are read on the
    SDK's own thread: waited for, at most 2 s)."""
    deadline = time.monotonic() + 2
    while run.session.exit_state(oid)[2] is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return run.session.exit_state(oid)[2]


def cancel_sent_after_fill(run: PaperRun, filled: int, sibling: int) -> float:
    sent = next(e["mono"] for e in run.session.order_events
                if e["event"] == "SENT_CANCEL" and e["order_id"] == sibling)
    return sent - run.session.exit_state(filled)[2]


def cancels(run: PaperRun) -> list[int]:
    return [r.orderId for n, r in run.tws.requests if n == "CANCEL_ORDER"]


def events(run: PaperRun, name: str) -> list[dict]:
    return [e["detail"] for e in run.service.store.events() if e["event"] == name]


def refuse_cancels(run: PaperRun, of: int | None = None, *, answer: bool = True) -> None:
    """The broker refuses the cancel of ``of`` (every order when None): error 10148 and the order
    stays working; ``answer=False``: no answer at all."""
    real = run.tws.on["CANCEL_ORDER"]

    def cancel(s, conn, req):
        if of is not None and req.orderId != of:
            return real(s, conn, req)
        if answer:
            conn.push(error_frame(req.orderId, 10148, f"OrderId {req.orderId} that needs to be "
                                                      "cancelled cannot be cancelled"))

    run.tws.on["CANCEL_ORDER"] = cancel


# ================================================================== secured


def test_the_broker_cancels_the_sibling_and_a_read_confirms_it(tmp_path):
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        run.tws.set_index(6649.0)  # the broker's group cancels the target with the fill
        run.cycles(2)
        (rec,) = events(run, "PAPER_SIBLING_SECURED")
        assert (rec["sold"], rec["siblings"], rec["cancelled_by"]) == ([stop], [target],
                                                                       "the broker")
        assert rec["confirmed_by_read"] is True and rec["product_cancels"] == []
        assert cancels(run) == [] and run.broker.halted() is None
        assert_flat_and_reconciled(run)


def test_the_group_off_the_product_cancels_the_sibling_within_the_bound(tmp_path):
    """The fake's one-cancels-all group switched off: the product sees the fill, gives the broker
    SIBLING_WAIT_SECONDS from the fill's receipt, then cancels the target itself and a read
    confirms it gone and Cancelled; flat and reconciled; no HALT."""
    with PaperRun(tmp_path) as run:
        stop, target = fired_stop(run)
        run.cycle()
        assert run.tws.orders[target].status == "Cancelled" and cancels(run) == [target]
        (rec,) = events(run, "PAPER_SIBLING_SECURED")
        assert rec["cancelled_by"] == "this binding" and rec["product_cancels"] == [target]
        assert rec["confirmed_by_read"] is True
        assert rec["as_read"][str(target)] == {"in_open_orders": False, "open_status": None,
                                               "completed_status": "Cancelled"}
        # the broker was given the bound, from the fill's receipt, and not much more
        assert RB.SIBLING_WAIT_SECONDS <= cancel_sent_after_fill(run, stop, target) < \
            RB.SIBLING_WAIT_SECONDS + 1.0  # the 50 ms looks and the cancel, under any load
        run.cycles(2)
        assert run.broker.halted() is None and run.open_exceptions() == []
        assert_flat_and_reconciled(run)
        assert run.submissions() == 3  # a cancel is never counted


def test_between_cycles_the_sibling_is_cancelled_within_the_bound_of_the_fill(tmp_path):
    """The runtime's wait between two cycles (``RuntimeService._paper_wait``, run_forever) looks
    at the exits every WATCH_SECONDS: the cancel leaves about SIBLING_WAIT_SECONDS after the fill
    was received, not at the next cycle."""
    with PaperRun(tmp_path) as run:
        stop, target = fired_stop(run)
        run.service._paper_wait(RB.SIBLING_WAIT_SECONDS + 2, time.sleep)
        assert RB.SIBLING_WAIT_SECONDS <= cancel_sent_after_fill(run, stop, target) < \
            RB.SIBLING_WAIT_SECONDS + 1.0  # the 50 ms looks and the cancel, under any load
        assert run.tws.orders[target].status == "Cancelled"
        run.cycles(2)
        assert_flat_and_reconciled(run)


# ================================================================== HALT


@pytest.mark.parametrize("how", ["the cancel refused", "the cancel unconfirmed"])
def test_a_sibling_that_cannot_be_confirmed_cancelled_halts_and_no_further_cycle_acts(tmp_path,
                                                                                    how):
    with PaperRun(tmp_path) as run:
        _, target = fired_stop(run)
        refuse_cancels(run, target, answer=how == "the cancel refused")
        report = run.cycle()
        assert report.skipped == "paper_halt" and report.halted
        text = run.broker.halted()
        assert text.startswith("SIBLING EXIT POSSIBLY STILL WORKING") and f"order {target}" in text
        assert f"CANCEL ORDER {target} IN THE TWS WINDOW AT ONCE" in text
        marker = run.config.paths.state_dir / P.PAPER_HALT_FILE
        assert marker.read_text().strip() == text  # the durable HALT, for every later process
        (alert,) = [a for a in run.service.store.alerts(open_only=True) if a["key"] == "PAPER:HALT"]
        assert alert["kind"] == "PAPER_HALT" and alert["detail"] == text
        assert any(k == "PAPER_HALT" and f"CANCEL ORDER {target}" in m
                   for k, _, m in run.notifier.sent)
        (rec,) = events(run, "PAPER_SIBLING_NOT_SECURED")
        assert rec["result"] == "NOT_CONFIRMED" and rec["product_cancels"] == [target]
        assert run.tws.orders[target].working  # still working at the broker: the owner acts
        # NO FURTHER CYCLE ACTS: no broker call at all, no post read, nothing sent
        seen, cursor = len(run.tws.requests), run.service.source.cursor()
        run.post(ENTRY_TEXT)
        for _ in range(3):
            run.advance(5)
            assert run.cycle().skipped == "paper_halt"
        assert len(run.tws.requests) == seen and run.service.source.cursor() == cursor
        assert len(run.decisions()) == 1  # the opening only; the new post is not read
        # the binding and the session refuse anything that acts
        with pytest.raises(RB.PaperHalt):
            run.broker.cancel(run.frames()[2]["order_ref"].split(":", 1)[1])
        assert run.session.pre_send_check(None, "SINGLE").startswith("PAPER_HALT")
        heartbeat = run.service.store.get("heartbeat")
        assert heartbeat["halted"] is True and heartbeat["last_cycle"]["skipped"] == "paper_halt"


def test_both_exits_sold_halts_saying_the_account_may_be_short(tmp_path):
    with PaperRun(tmp_path) as run:
        _, target = fired_stop(run)
        run.tws.fill(target, 1, run.tws.bid)  # the target sells too: a short
        run.cycle()
        text = run.broker.halted()
        assert text.startswith("BOTH index exits sold") and "SHORT" in text
        assert run.cycle().skipped == "paper_halt"


# ================================================================== a restart in between


def test_a_restart_between_the_fill_and_the_securing(tmp_path):
    """The stop sells while the group is off and the process restarts before any call of the
    binding: the new process secures the sibling at its first cycle, from the durable record of
    what was sent and the executions read at connect."""
    with PaperRun(tmp_path) as run:
        stop, target = fired_stop(run)
        run.restart()
        run.cycle()
        assert run.tws.orders[target].status == "Cancelled" and cancels(run) == [target]
        (rec,) = events(run, "PAPER_SIBLING_SECURED")
        assert rec["sold"] == [stop] and rec["cancelled_by"] == "this binding"
        run.cycles(2)
        assert run.broker.halted() is None
        assert_flat_and_reconciled(run)


def test_a_restart_while_halted_stays_halted(tmp_path):
    with PaperRun(tmp_path) as run:
        _, target = fired_stop(run)
        refuse_cancels(run, target)
        run.cycle()
        text = run.broker.halted()
        run.restart()
        assert run.broker.halted() == text  # the marker, read by the new process
        seen = len(run.tws.requests)
        run.cycles(2)
        assert len(run.tws.requests) == seen
        assert any(a["key"] == "PAPER:HALT" for a in run.service.store.alerts(open_only=True))


# ================================================================== the reconciliation rule


def manual_sale(run: PaperRun) -> None:
    """The owner sells the share by hand in TWS (another client, no experiment reference)."""
    spy = next(fo.contract for fo in run.tws.orders.values())
    fo = FakeOrder(order_id=90001, client_id=0, perm_id=990001, contract=spy,
                   order=OrderProto(action="SELL", totalQuantity="1", orderType="MKT", tif="DAY"),
                   transmit_present=True, held=False, status="Submitted")
    run.tws.orders[fo.order_id] = fo
    run.tws.fill(fo.order_id, 1, run.tws.bid)


def test_the_owner_closes_the_share_by_hand_while_the_exits_work(tmp_path):
    """The broker then holds no share while both index exits work. The reads disagree (the
    experiment's own executions still imply the share), so the product cancels nothing itself:
    each exit is an open exception naming it and saying to cancel it in TWS at once, and every
    opening is refused while one is open. Once the owner has cancelled them, they resolve."""
    with PaperRun(tmp_path) as run:
        opened(run)
        stop, target = (f["order_id"] for f in run.frames()[1:])
        manual_sale(run)
        assert run.broker_position() == 0
        run.cycles(2)
        found = [e for e in run.service.coordinator.store.exceptions(open_only=True)
                 if e.kind == P.WORKING_WHILE_FLAT]
        assert sorted(e.order_ref for e in found) == sorted(
            f["order_ref"].split(":", 1)[1] for f in run.frames()[1:])
        for e in found:
            oid = stop if e.order_ref.endswith(".STP") else target
            assert f"CANCEL ORDER {oid} IN THE TWS WINDOW AT ONCE" in e.detail
            assert "the broker holds no share" in e.detail
        assert cancels(run) == [] and sorted(working_at_the_fake(run)) == sorted([stop, target])
        assert any(k == "PAPER_WORKING_ORDER_WHILE_FLAT" for k, _, _ in run.notifier.sent)
        report = run.cycle()
        assert P.WORKING_WHILE_FLAT in report.unexplained and not report.reconciliation_clean
        # blocking: no opening while it is open (refused at the session's last word, too)
        assert run.broker.opening_block is not None
        buy = run.session._tracks[run.frames()[0]["order_id"]].proposed
        assert run.session.pre_send_check(buy, "PARENT").startswith(P.WORKING_WHILE_FLAT)
        # the owner cancels both exits in TWS: the exceptions resolve, openings are no longer
        # blocked by this rule
        for oid in (stop, target):
            run.tws.set_status(oid, "Cancelled")
        run.cycles(2)
        assert P.WORKING_WHILE_FLAT not in run.open_exceptions()
        assert run.broker.opening_block is None and run.broker.halted() is None


def test_the_entry_and_its_held_exits_while_it_works_unfilled_are_not_flagged(tmp_path):
    with PaperRun(tmp_path, autofill=False) as run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()  # decides it; this cycle's reconciliation sees the bracket working unfilled
        assert len(working_at_the_fake(run)) == 3 and run.ledger() in ([], [0])
        assert P.WORKING_WHILE_FLAT not in run.open_exceptions()
        assert run.broker.opening_block is None


def test_the_rule_and_the_binding_name_the_same_code():
    assert P.WORKING_WHILE_FLAT == RB.WORKING_WHILE_FLAT
    assert Decimal(str(RB.SIBLING_WAIT_SECONDS)) == Decimal("2.0")
