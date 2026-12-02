"""A settled exit's executions arrive under its own ref only, in the bounded exit mode as well.

The review of e26e2c6 (section 6) could not exclude that, in the bounded exit mode, an exit that
expires and is sent again carries the executions of one settled intent under another ref, so that
they would be counted on top of the declaration. From the code (coordinator.py): every order of an
exit intent is written ahead under the intent's own ref (``_record``; an exit has no child), any
resend rebuilds exactly those refs (``_rebuild``), the bounded mode never resends a submitted exit
(``_exit_not_resent``) nor an expired one (``_cancel_expired_exits``), rule R's replacement exists
only in the default mode, and the publisher's exit sent again after an expiry is a new action under
its own ref (``order_ref_for``), settled by its own ref. These tests run that in the bounded mode:
an expired exit and the exit sent again after it, with the declaration on either order, a restart
before or after the broker's report; and the review's cases (the report in parts, part first, more
than declared, the order over) in the bounded mode. Invented sequences, the simulated broker, an
invented ticker; nothing imports the broker SDK."""

from __future__ import annotations

import pytest
import test_declared_fill_counted_once as T
from execution_harness import action
from test_declared_fill_counted_once import (
    NOTE,
    OP,
    P1,
    THIRD,
    Unseen,
    broker_of,
    cyc,
    ledger_of,
    unseen_harness,
)

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.coordinator import order_ref_for
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import UNRESOLVED_STATES, IntentState
from tradingbot.models import Action

AREF = order_ref_for("c1", 1, "x1")  # the exit that expires
BREF = order_ref_for("c2", 1, "x2")  # the publisher's exit sent again: its own ref


def execs(h, ref):
    return [f for f in SimBroker.executions(h.broker) if f.order_ref == ref]


def settle_filled(h, ref, q, price, rid):
    res = S.settle_intent(h.coord, request_id=rid, order_ref=ref, outcome="FILLED", quantity=q,
                          avg_price=str(price),
                          confirmation=cat.settle_phrase(ref, "FILLED", q, str(price)),
                          note=NOTE, operator=OP)
    assert res.status == "APPLIED", res.reasons


def rows_of(h, ref):
    """(exec id, or OPERATOR for a declaration; counted quantity; declared state), sorted."""
    return sorted((r["exec_id"].split(":")[0], r["quantity"], r["declared_state"] or "")
                  for r in h.coord.store.fills(ref))


def ledger_after_fills(h, ref):
    """The ledger each FILL row of ``ref`` left (never counted twice, even within a sync)."""
    return [e.detail["ledger_quantity"] for e in h.coord.store.journal(ref) if e.event == "FILL"]


def fill_refs(h):
    """The refs the broker's exit executions were applied under (FILL journal rows)."""
    return {e.order_ref for e in h.coord.store.journal()
            if e.event == "FILL" and e.detail["role"] == "EXIT"}


@pytest.mark.parametrize("restart", [None, "before", "after"])
def test_an_expired_exit_then_the_exit_sent_again_declared_and_reported(tmp_path, restart):
    # 3 held, bounded mode (exits live 10 s). The reduce A rests and expires: its cancel is
    # confirmed, nothing of it filled. The publisher's exit is sent again as B (its own ref);
    # B's acknowledgement is lost and it fills unseen; the operator settles B FILLED 1; then the
    # broker reports B's execution: under B's ref, replacing B's declaration. A's row never
    # receives an execution and the share is counted once.
    h = unseen_harness(tmp_path, 3, bounded=True)
    h.broker.script_next_submit("REST")
    assert h.execute("c1", action("x1", Action.REDUCE, idea=P1, fraction=THIRD)
                     ).order_ref == AREF
    cyc(h, 3)
    a = h.coord.intent(AREF)
    assert a.state == IntentState.CANCELLED and C.EXIT_UNFILLED_CANCELLED in a.reasons
    assert "EXIT_EXPIRED_CANCEL_CONFIRMED" in h.events(AREF) and ledger_of(h) == 3
    v = Unseen(h, BREF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    assert h.execute("c2", action("x2", Action.REDUCE, idea=P1, fraction=THIRD)
                     ).order_ref == BREF
    cyc(h)
    assert h.coord.intent(BREF).state in UNRESOLVED_STATES
    SimBroker.fill(h.broker, BREF)
    cyc(h, 2)
    [f] = execs(h, BREF)
    settle_filled(h, BREF, 1, f.price, "inv-rq-b")
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h)
    if restart == "before":
        v.restart()
    v.rows, v.execs = False, True
    for k in range(4):
        cyc(h)
        if restart == "after" and k == 0:
            v.restart()
        assert ledger_of(h) == 2 == broker_of(h)
    assert rows_of(h, BREF) == sorted([("OPERATOR", 0, "REPLACED"), (f.exec_id, 1, "")])
    assert rows_of(h, AREF) == [] and h.coord.store.filled_quantity(AREF) == 0
    assert fill_refs(h) == {BREF}  # the report came under B's ref, never under A's
    assert ledger_after_fills(h, BREF) == [2]  # it replaced B's declaration as it was applied
    assert "LEDGER_REVERSAL" not in h.events()
    h.coord.close()


@pytest.mark.parametrize("restart", [None, "before", "after"])
def test_the_expired_exit_itself_declared_then_reported_and_the_next_exit(tmp_path, restart):
    # 3 held, bounded mode. The reduce A rests; at its expiry the cancel request fails
    # (EXIT_CANCEL_UNCONFIRMED) and A fills at the broker unseen: it leaves the working orders
    # with no row shown and becomes of unknown outcome. The operator settles A FILLED 1. The
    # next exit B is sent under its own ref and fills in view. Then the broker reports A's
    # execution: under A's ref, replacing A's declaration. 3 - 1 - 1 = 1, each share once.
    h = unseen_harness(tmp_path, 3, bounded=True)
    h.broker.script_next_submit("REST")
    h.execute("c1", action("x1", Action.REDUCE, idea=P1, fraction=THIRD))
    cyc(h, 2)
    assert h.coord.intent(AREF).state == IntentState.WORKING
    h.broker.script_next_cancel("REJECT")
    cyc(h)
    assert "EXIT_EXPIRY_CANCEL_REQUESTED" in h.events(AREF)
    assert C.EXIT_CANCEL_UNCONFIRMED in {e.kind for e in h.coord.store.exceptions(open_only=True)}
    SimBroker.fill(h.broker, AREF)
    v = Unseen(h, AREF)
    cyc(h, 3)
    assert h.coord.intent(AREF).state in UNRESOLVED_STATES and ledger_of(h) == 3
    [fa] = execs(h, AREF)
    settle_filled(h, AREF, 1, fa.price, "inv-rq-a")
    cyc(h, 2)
    assert ledger_of(h) == 2 == broker_of(h)
    assert h.execute("c2", action("x2", Action.REDUCE, idea=P1, fraction="0.5")
                     ).order_ref == BREF
    cyc(h, 2)
    assert h.coord.intent(BREF).state == IntentState.FILLED
    assert ledger_of(h) == 1 == broker_of(h)
    if restart == "before":
        v.restart()
    v.rows, v.execs = False, True
    for k in range(4):
        cyc(h)
        if restart == "after" and k == 0:
            v.restart()
        assert ledger_of(h) == 1 == broker_of(h)
    assert rows_of(h, AREF) == sorted([("OPERATOR", 0, "REPLACED"), (fa.exec_id, 1, "")])
    assert h.coord.store.filled_quantity(AREF) == 1 == h.coord.store.filled_quantity(BREF)
    assert fill_refs(h) == {AREF, BREF}
    assert ledger_after_fills(h, BREF) == [1]  # B's own execution, beside A's declaration
    assert ledger_after_fills(h, AREF) == [1]  # A's report replaced A's declaration only
    assert "LEDGER_REVERSAL" not in h.events()
    h.coord.close()


# ------------------------------------------------ the review's cases, in the bounded exit mode


@pytest.fixture
def bounded_only(monkeypatch):
    real = T.unseen_harness
    monkeypatch.setattr(T, "unseen_harness", lambda p, shares, bounded=False: real(p, shares,
                                                                                   True))


@pytest.mark.parametrize("restart", [False, True])
def test_bounded_part_reported_first_then_the_total_settled(tmp_path, bounded_only, restart):
    T.test_part_reported_first_then_the_total_settled_then_the_rest(tmp_path, restart)


@pytest.mark.parametrize("restart", [False, True])
def test_bounded_settled_then_reported_in_two_parts(tmp_path, bounded_only, restart):
    T.test_settled_then_reported_in_two_parts(tmp_path, restart)


def test_bounded_a_partial_declaration_and_a_later_fuller_report(tmp_path, bounded_only):
    T.test_a_partial_declaration_and_a_later_fuller_report(tmp_path)


def test_bounded_the_order_over_with_fewer_executions_shown(tmp_path, bounded_only):
    T.test_the_order_over_with_fewer_executions_shown_gives_the_rest_back(tmp_path)


def test_bounded_the_harness_is_bounded(tmp_path, bounded_only):
    h = T.unseen_harness(tmp_path, 2)
    assert h.config.exit_validity_seconds == 10.0
    h.coord.close()
