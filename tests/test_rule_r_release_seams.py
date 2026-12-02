"""Rule R joined with the two operator releases: the seams between the two halves."""

# (Comments, not strings: tests/_decision_corpus.py reads every string literal as a post.)
#
# Rule R (never a second order under one ref after a lost acknowledgement; one late replacement
# after a broker-proven end; journal once; one alert for held shares without a working stop; the
# return of a stop the cover rule cut) and the two operator releases (release_exit_absent,
# attribute_executions) were built apart. These tests drive them together, with the releases'
# real functions (never a journal row written by hand), the owner's decisions 61, 62 and 64.
#
# SimBroker (strict), invented ticker ZZQ, invented levels and wording only, no network.

from __future__ import annotations

import ast
import re
from decimal import Decimal
from pathlib import Path

import pytest
from execution_harness import INSTRUMENT
from test_exit_resend_hidden_original import (
    REF,
    RREF,
    SYMBOL,
    World,
    action,
    harness,
    lost_ack_close,
    opened,
    quote_now,
)

from tradingbot.execution import coordinator as C
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import (
    WORKING_STATUSES,
    OrderIntent,
    OrderSide,
    OrderType,
)
from tradingbot.execution.coordinator import BrokerUnreadable, ExecutionCoordinator
from tradingbot.execution.sim_broker import SimBroker, SimulatedCrash
from tradingbot.execution.store import UNRESOLVED_STATES, IntentState
from tradingbot.models import Action

SRC = Path(C.__file__).resolve().parents[1]


def _literals(path: Path) -> list[str]:
    # Every string constant of a module (f-string parts included), docstrings left out.
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.body and isinstance(node.body[0], ast.Expr) \
                and isinstance(node.body[0].value, ast.Constant):
            docs.add(id(node.body[0].value))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
            and isinstance(node.value, str) and id(node) not in docs]


# ================================================================ seam 1: one phrase, one source


def test_seam1_the_phrases_and_the_release_events_are_spelled_in_one_place():
    # The release's phrase and the attribution's are built by the catalog only; the releases'
    # four journal events are spelled once (their constants), and rule R reads those constants.
    events = (C.OPERATOR_RELEASE_ATTESTED, C.ATTESTED_EXIT_RELEASED, C.ATTESTATION_VOID,
              C.OPERATOR_EXECUTION_ATTRIBUTED)
    phrase_tail = cat.RELEASE_OUTCOME
    where: dict[str, list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = str(path.relative_to(SRC))
        for lit in _literals(path):
            for name in events:
                if lit == name:
                    where.setdefault(name, []).append(rel)
            if phrase_tail in lit and lit != phrase_tail:
                where.setdefault("phrase", []).append(rel)
            if lit.startswith(("ATTRIBUTE ", "RELEASE ")) or " ATTRIBUTE <" in lit \
                    or "(ATTRIBUTE " in lit:
                where.setdefault("hint", []).append(rel)
    for name in events:
        assert where.get(name) == ["execution/coordinator.py"], (name, where.get(name))
    # The catalog's own texts may spell the phrase for the operator; nothing else builds it.
    assert set(where.get("phrase", [])) <= {"execution/operator_catalog.py"}, where.get("phrase")
    assert set(where.get("hint", [])) <= {"execution/operator_catalog.py"}, where.get("hint")
    assert C.OPERATOR_RELEASE_ATTESTED in C.TAKEOVER_EVENTS
    assert C.OPERATOR_EXECUTION_ATTRIBUTED in C.TAKEOVER_EVENTS
    assert C.ATTESTED_EXIT_RELEASED in C._ExitMarks.EVENTS
    assert S.OPERATOR_RELEASE_ATTESTED is C.OPERATOR_RELEASE_ATTESTED
    assert not hasattr(C, "_release_phrase") and not hasattr(C.ExecutionCoordinator,
                                                             "_release_phrase")
    assert C.release_phrase is cat.release_phrase and C.attribute_hint is cat.attribute_hint
    assert cat.release_phrase("TB-inv-1") == "RELEASE TB-inv-1 ABSENT_AT_BROKER_ALL_CLIENTS"
    assert cat.attribute_hint("p1:open").startswith(cat.attribute_phrase("p1:open", {}))


# ================================================================ the world and the checks
#
# The world of tests/test_exit_resend_hidden_original.py (rule R): the publisher's close (or
# reduce) of p1 is placed, its acknowledgement lost, and the broker hides it while it works; the
# bot's cancel before a resend fails, so it is held back under rule R. ``until_terminal``: the
# order shows again once it is terminal (its row proves its end). A cycle is the runtime's: the
# coordinator's recover(), then the verification pass of the operator settlements.

NOTE = "invented: the plover desk checked every client"
OP = "inv-op-plover"
WORKING = {s.value for s in WORKING_STATUSES}


def kinds(h, idea=None) -> list[str]:
    return sorted(e.kind for e in h.coord.store.exceptions(open_only=True)
                  if idea is None or e.idea_id == idea)


def held(h) -> int:
    return sum(p.quantity for p in SimBroker.positions(h.broker) if p.contract.symbol == SYMBOL)


def ledger(h) -> dict[str, int]:
    return {p.idea_id: p.quantity for p in h.coord.ledger()}


def stop_of(h, idea="p1:open") -> int:
    # What the bot's own working stop of ``idea`` covers at the broker (hidden or not).
    pos = h.coord.store.position(idea)
    return sum(o.remaining for o in SimBroker.all_orders(h.broker)
               if pos is not None and o.order_ref == pos.stop_ref and o.status.value in WORKING
               and o.status.value != "PendingCancel")


def submitted(h) -> list[tuple[str, str, int]]:
    # Every order the broker ever received: (ref, type, quantity), in order.
    return [(o.order_ref, o.order_type.value, o.quantity)
            for o in sorted(SimBroker.all_orders(h.broker), key=lambda o: int(o.broker_order_id))]


def only_stops_after(h, ref) -> bool:
    # Every order the broker received after the first one under ``ref`` is the bot's own stop or
    # the operator's own hand order.
    sent = submitted(h)
    first = next(k for k, (r, _, _) in enumerate(sent) if r == ref)
    return all(t == "STP" or r.startswith("MANUAL") for r, t, _ in sent[first + 1:])


def not_sent(h, ref=REF) -> list[str]:
    return [e.detail["why"] for e in h.coord.store.journal(ref)
            if e.event == C.EXIT_REPLACEMENT_NOT_SENT]


def settle(h, ref, outcome="NOT_AT_BROKER", rid="inv-rq-settle-1"):
    return S.settle_intent(h.coord, request_id=rid, order_ref=ref, outcome=outcome,
                           confirmation=cat.settle_phrase(ref, outcome), note=NOTE, operator=OP)


def release(h, ref=REF, rid="inv-rq-release-1", confirm=None):
    return S.release_exit_absent(
        h.coord, request_id=rid, order_ref=ref, note=NOTE, operator=OP,
        confirmation=cat.release_phrase(ref) if confirm is None else confirm)


def attribute(h, execs, idea="p1:open", rid="inv-rq-attr-1", confirm=None):
    return S.attribute_executions(
        h.coord, request_id=rid, idea_id=idea, executions=execs, note=NOTE, operator=OP,
        confirmation=cat.attribute_phrase(idea, execs) if confirm is None else confirm)


def hand_sale(h, qty, ref="MANUAL-inv-plover-1") -> dict[str, int]:
    # The operator's own market sale at the broker (not under the bot's prefix), filled at once.
    h.broker.submit(OrderIntent(order_ref=ref, contract=h.broker.resolve(INSTRUMENT),
                                side=OrderSide.SELL, quantity=qty, order_type=OrderType.MKT))
    return {f.exec_id: f.quantity for f in SimBroker.executions(h.broker) if f.order_ref == ref}


_WITHOUT = re.compile(r"(\d+) of (\d+) \S+ held by (\S+) "
                      r"(?:WITHOUT a working stop|are without the bot's stop)")
_WITHOUT_FIELD = re.compile(r"[Ww]ithout a working stop: (\d+)")


def invariants(h) -> None:
    # After every completed cycle (default mode):
    # 1. STOP OR ALERT, and never two records of the without-a-stop class open for one idea; none
    #    while the bot's stop covers what is held (review round 5, F1);
    # 2. every open record stating how many shares are WITHOUT a working stop states the same
    #    number for the same idea: held less what the bot's own working stop covers (the broker's
    #    true state), and the same held;
    # 3. FLAT BUT EXPOSED IS VISIBLE: a flat idea with an exit that may still execute (of unknown
    #    outcome after a submission, or settled without a fill and neither proven ended nor
    #    released) has a blocking record naming that order open.
    open_ = h.coord.store.exceptions(open_only=True)
    journal = h.coord.store.journal()
    proven = {e.order_ref for e in journal if e.event in (C.SETTLED_EXIT_END_PROVEN,
                                                           C.ATTESTED_EXIT_RELEASED)}
    for pos in h.coord.ledger():
        idea = pos.idea_id
        mine = [e for e in open_ if e.idea_id == idea]
        cls = [e for e in mine if e.kind in C.WITHOUT_STOP_KINDS]
        assert len(cls) <= 1, (idea, [e.kind for e in cls])
        if pos.quantity > 0:
            stop = stop_of(h, idea)
            if stop >= pos.quantity:
                assert not cls, (idea, pos.quantity, stop, [e.kind for e in cls])
            if stop < pos.quantity:
                assert len(cls) == 1, (idea, pos.quantity, stop, [e.kind for e in mine])
                assert cls[0].detail.startswith(f"{pos.quantity - stop} of {pos.quantity} "), \
                    cls[0].detail[:160]
            for e in mine:
                for n, of, who in _WITHOUT.findall(e.detail):
                    if who == idea:
                        assert (int(n), int(of)) == (pos.quantity - stop, pos.quantity), \
                            (e.kind, e.detail[:200])
                for n in _WITHOUT_FIELD.findall(e.detail):
                    assert int(n) == pos.quantity - stop, (e.kind, e.detail[:300])
            continue
        for i in h.coord.store.intents():
            if i.idea_id != idea or i.action not in (Action.REDUCE, Action.CLOSE):
                continue
            left = i.quantity - h.coord.store.filled_quantity(i.order_ref)
            unknown = i.state in UNRESOLVED_STATES and i.attempts > 0
            settled = i.state == IntentState.CANCELLED and i.order_ref not in proven \
                and any(r in C.SETTLED_WITHOUT_FILL_REASONS for r in i.reasons) \
                and C.SETTLED_INTENT_CONTRADICTED not in i.reasons
            if left > 0 and (unknown or settled):
                assert any(e.order_ref == i.order_ref and e.kind in C.INSTRUMENT_BLOCKING_KINDS
                           for e in mine), (idea, i.order_ref, [e.kind for e in mine])


def cycle(h, seconds=5, check=True) -> None:
    h.clock.advance(seconds)
    quote_now(h)
    try:
        h.coord.recover()
    except BrokerUnreadable:
        return
    S.lift_verified_blocks(h.coord)
    if check:
        invariants(h)


def withheld(tmp_path, kind=Action.CLOSE, *, placed=True):
    # p1 holds 2 with its stop and target. The publisher's exit (a close, or a reduce of 1) is
    # placed and hidden while it works (or never reaches the broker); the bot's cancel fails, so
    # it is held back under rule R.
    h = harness(tmp_path)
    w = World(h, until_terminal=True)
    opened(h)
    if kind == Action.CLOSE:
        lost_ack_close(h, w, placed=placed)
    else:
        if placed:
            w.hidden.add(REF)
        h.broker.script_next_submit("LOST_ACK_PLACED_RESTING" if placed else "LOST_ACK_NOT_PLACED")
        h.execute("c1", action("close1", Action.REDUCE, idea="p1:open", fraction="0.5"))
    w.cancel_mode = "fail"
    for _ in range(3):
        cycle(h)
    assert C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT in kinds(h) and h.coord.intent(REF).attempts == 1
    w.cancel_mode = None
    return h, w


# ======================================== seam 2: the takeover with the releases' real functions
#
# DECIDED 62, point 2: a SUCCESSFUL settlement, release or execution attribution suppresses any
# automatic replacement still pending for that exit, for good, even if terminal evidence arrives
# later; acknowledging an alert or a refused request does not. OPERATOR_SATISFIED only for an exit
# the operator completed; OPERATOR_TOOK_OVER otherwise. After a partial manual exit the quantity
# still held is shown and its protection reconciled. Tested (i) before the proof of the end and
# (ii) between EXIT_REPLACEMENT_RECORDED and the submission, with a restart there too.


@pytest.mark.parametrize("how", ["settle", "release", "attribute_all", "attribute_part"])
def test_seam2_an_applied_intervention_before_the_proof_takes_the_exit_over_for_good(
        tmp_path, how):
    h, w = withheld(tmp_path)
    # The operator finds the hidden close at the broker and cancels it there; the broker keeps
    # its row hidden for a while, so the end is not proven when the operator acts.
    w.until_terminal = False
    h.broker.cancel(REF)
    if how == "settle":
        res = settle(h, REF, "CANCELLED")
    elif how == "release":
        res = release(h)
    else:
        res = attribute(h, hand_sale(h, 2 if how == "attribute_all" else 1))
    assert res.status == "APPLIED", res.reasons
    for _ in range(2):
        cycle(h)
    assert h.coord.intent(RREF) is None
    w.until_terminal = True  # the terminal row shows: the broker proves the end, later
    for _ in range(6):
        cycle(h)
    want = "OPERATOR_SATISFIED" if how == "attribute_all" else "OPERATOR_TOOK_OVER"
    assert not_sent(h) == [want]
    assert h.coord.intent(RREF) is None and not SimBroker.orders_with_ref(h.broker, RREF)
    left = {"attribute_all": 0, "attribute_part": 1}.get(how, 2)
    assert ledger(h) == {"p1:open": left} and held(h) == left
    assert stop_of(h) == left  # protection reconciled to what is still held
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.EXIT_REPLACEMENT_NOT_SENT]
    assert f"{left} held by the idea" in rec.detail
    assert only_stops_after(h, REF)
    h.coord.close()


@pytest.mark.parametrize("how", ["acknowledge", "settle_refused", "release_refused",
                                 "attribute_refused"])
def test_seam2_an_acknowledgement_or_a_refused_request_before_the_proof_takes_nothing_over(
        tmp_path, how):
    h, _w = withheld(tmp_path)
    if how == "acknowledge":
        # A record to acknowledge about the idea (invented here: none is open before the proof).
        h.coord.store.raise_exception(h.clock.now(), C.PROTECTIVE_TARGET_NOT_REPLACED,
                                      "invented: a record to read", idea_id="p1:open")
        e = next(e for e in h.coord.store.exceptions(open_only=True)
                 if cat.action_for(e.kind)[0] == cat.ACKNOWLEDGE)
        res = S.acknowledge_exception(h.coord, request_id="inv-rq-ack-1", exc_id=e.id,
                                      kind=e.kind, confirmation=cat.acknowledge_phrase(e.id, e.kind),
                                      note=NOTE, operator=OP)
        assert res.status == "APPLIED", res.reasons
    elif how == "settle_refused":
        assert S.settle_intent(h.coord, request_id="inv-rq-s-2", order_ref=REF,
                               outcome="CANCELLED", confirmation="SETTLE something else",
                               note=NOTE, operator=OP).status == "REFUSED"
    elif how == "release_refused":
        assert release(h, confirm="RELEASE something else").status == "REFUSED"
    else:
        sale = hand_sale(h, 1)
        assert attribute(h, sale, confirm="ATTRIBUTE something else").status == "REFUSED"
        h.broker.submit(OrderIntent(order_ref="MANUAL-inv-plover-2",
                                    contract=h.broker.resolve(INSTRUMENT), side=OrderSide.BUY,
                                    quantity=1, order_type=OrderType.MKT))  # bought back by hand
    h.broker.cancel(REF)
    for _ in range(4):
        cycle(h)
    assert h.coord.intent(RREF).state == IntentState.FILLED and not not_sent(h)
    assert len(SimBroker.orders_with_ref(h.broker, RREF)) == 1 and held(h) == 0
    h.coord.close()


INTERVENTIONS = ["settle_replacement", "settle_original", "release_original",
                 "release_replacement", "attribute_part", "attribute_all", "acknowledge"]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", INTERVENTIONS)
def test_seam2_an_intervention_between_recording_and_submission(tmp_path, monkeypatch, how,
                                                                 restart):
    real = ExecutionCoordinator._submit_exit
    armed = {"on": True}

    def submit_exit(self, intent, order):
        if intent.order_ref == RREF and armed["on"]:
            armed["on"] = False
            raise SimulatedCrash("invented: the process dies before the replacement is sent")
        return real(self, intent, order)

    monkeypatch.setattr(ExecutionCoordinator, "_submit_exit", submit_exit)
    h, w = withheld(tmp_path)
    h.broker.cancel(REF)  # by hand at the broker; its row is terminal, so it shows
    with pytest.raises(SimulatedCrash):
        cycle(h)
    if restart:
        w.restart()
    r = h.coord.intent(RREF)
    assert r.state == IntentState.RECORDED and r.attempts == 0
    assert C.EXIT_REPLACEMENT_RECORDED in h.events(REF)
    applied = {"settle_replacement", "attribute_part", "attribute_all"}
    if how == "settle_replacement":
        res = settle(h, RREF)
    elif how == "settle_original":
        res = settle(h, REF, "CANCELLED")
    elif how == "release_original":
        res = release(h, REF)
    elif how == "release_replacement":
        res = release(h, RREF)
    elif how in ("attribute_part", "attribute_all"):
        res = attribute(h, hand_sale(h, 2 if how == "attribute_all" else 1))
    else:
        e = next(e for e in h.coord.store.exceptions(open_only=True)
                 if cat.action_for(e.kind)[0] == cat.ACKNOWLEDGE)
        res = S.acknowledge_exception(h.coord, request_id="inv-rq-ack-2", exc_id=e.id,
                                      kind=e.kind, confirmation=cat.acknowledge_phrase(e.id, e.kind),
                                      note=NOTE, operator=OP)
        applied.add("acknowledge")
    assert res.status == ("APPLIED" if how in applied else "REFUSED"), (how, res.reasons)
    for _ in range(4):
        cycle(h)
    r = h.coord.intent(RREF)
    if how in applied and how != "acknowledge":
        assert r.attempts == 0 and not SimBroker.orders_with_ref(h.broker, RREF)
        assert r.state in (IntentState.REFUSED, IntentState.CANCELLED)
        want = "OPERATOR_SATISFIED" if how == "attribute_all" else "OPERATOR_TOOK_OVER"
        assert not_sent(h) == [want]
        left = {"attribute_all": 0, "attribute_part": 1}.get(how, 2)
        assert ledger(h) == {"p1:open": left} and held(h) == left
        assert stop_of(h) == left  # the stop reconciled to what is held
    else:  # an acknowledgement or a refused request: the recorded replacement is sent, once
        assert r.state == IntentState.FILLED and len(SimBroker.orders_with_ref(h.broker, RREF)) == 1
        assert not not_sent(h) and held(h) == 0
    h.coord.close()


# ================================================ seam 3: the release, then the bot's stop
#
# DECIDED 61, point 3: with the position intact, the owner attests the order absent for every
# client; once broker and ledger agree over the window and existing orders are accounted for,
# protection is restored for the uncovered quantity; attestation alone never triggers a
# replacement. With the REAL release on a withheld CLOSE and a withheld REDUCE (never placed): the
# bot's stop returns for the uncovered quantity only, exactly once, and nothing else is sent; a
# hand sale attributed first makes the CLOSE's stop come back through _restore_stop and the
# REDUCE's cut stop through _return_cut_stops. A later publisher close is processed normally.


def stop_placements(h) -> int:
    return sum(1 for e in h.coord.store.journal()
               if e.event in ("PROTECTIVE_STOP_REPLACE_SUBMIT", C.PROTECTIVE_STOP_RETURN_SUBMIT))


@pytest.mark.parametrize("hand", [0, 1])
@pytest.mark.parametrize("kind", [Action.CLOSE, Action.REDUCE])
def test_seam3_the_release_brings_back_only_the_bots_stop_for_the_uncovered_quantity(
        tmp_path, kind, hand):
    h, _w = withheld(tmp_path, kind, placed=False)
    assert stop_of(h) == (0 if kind == Action.CLOSE else 1)
    if hand:
        # The operator sells 1 by hand, waits past the window (the cover rule acts), then
        # attributes it to the idea: the ledger and the broker agree on 1.
        sale = hand_sale(h, 1)
        for _ in range(4):
            cycle(h)
        if kind == Action.REDUCE:  # the broker's 1 is all committed to the reduce: stop cut
            assert stop_of(h) == 0 and h.coord._cut_stops
        assert attribute(h, sale).status == "APPLIED"
        cycle(h)
    want = 2 - hand
    assert held(h) == want and ledger(h) == {"p1:open": want}
    placed_before, sent_before = stop_placements(h), len(submitted(h))
    res = release(h)
    assert res.status == "APPLIED", res.reasons
    for _ in range(6):
        cycle(h)
    assert len([e for e in h.coord.store.journal() if e.event == C.ATTESTED_EXIT_RELEASED]) == 1
    assert stop_of(h) == want and C.HELD_WITHOUT_WORKING_STOP not in kinds(h)
    new = submitted(h)[sent_before:]
    # Only the bot's own stop, at most once (a REDUCE's stop that still worked is sized up).
    assert all(t == "STP" for _, t, _ in new)
    restored = stop_placements(h) - placed_before
    assert restored == len(new) and restored == (1 if kind == Action.CLOSE or hand else 0)
    assert not SimBroker.orders_with_ref(h.broker, RREF) and len(submitted(h)) == sent_before \
        + restored
    # The exit is taken over, never replaced: completed by the hand sale only when it covers it.
    done = hand and kind == Action.REDUCE
    assert not_sent(h) == ["OPERATOR_SATISFIED" if done else "OPERATOR_TOOK_OVER"]
    for _ in range(4):
        cycle(h)
    assert stop_placements(h) - placed_before == restored  # never placed a second time
    # A later publisher close is processed normally.
    out = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert out.state == IntentState.FILLED, out
    cycle(h)
    assert held(h) == 0 and ledger(h) == {"p1:open": 0} and stop_of(h) == 0
    h.coord.close()


# ================================================ seam 4: the shared contract (DECIDED 64)
#
# The owner: show that attributing the manual sale restores the other idea's stop to the correct
# size. Idea A (p1) holds 2 and idea B (p2) holds 3 in one contract, each with its working stop.
# A hand sale; the window confirms the lower position and the cover rule cuts B's stop (it shares
# the broker's position in idea order); the sale is attributed to A with the REAL
# attribute_executions. Sizes: a sale of 2 gives A flat with no stop and B's stop back at exactly
# 3; a sale of 1 gives A's stop at exactly 1 and B's at 3. Never short at any sync; no
# without-a-stop alert left. Also with a restart between the sale and the attribution, and between
# the attribution and the stop's return.


def a2_b3(tmp_path):
    from execution_harness import open_action

    from tradingbot.models import MockPolicy
    h = harness(tmp_path)
    World(h)
    opened(h)
    h.coord.policy = MockPolicy(quantity=3, quantity_per_add=2, max_notional_usd=Decimal(1000))
    assert h.execute("p2", open_action(entry="50.02", stop="47.29", target="55.73")) \
        .filled_quantity == 3
    assert stop_of(h, "p1:open") == 2 and stop_of(h, "p2:open") == 3
    return h


@pytest.mark.parametrize("restart", ["none", "after_sale", "after_attribution"])
@pytest.mark.parametrize("sale", [2, 1])
def test_seam4_attributing_the_hand_sale_restores_the_other_ideas_stop_to_its_size(
        tmp_path, sale, restart):
    h = a2_b3(tmp_path)
    shorts = []

    def run(n):
        for _ in range(n):
            cycle(h)
            shorts.append(held(h))

    execs = hand_sale(h, sale)
    run(3)  # the window confirms the lower position: B's stop is cut
    assert stop_of(h, "p2:open") == 3 - sale and stop_of(h, "p1:open") == 2
    if restart == "after_sale":
        h.restart()
    assert attribute(h, execs).status == "APPLIED"
    assert ledger(h) == {"p1:open": 2 - sale, "p2:open": 3}
    if restart == "after_attribution":
        h.restart()
    run(3)
    assert stop_of(h, "p2:open") == 3 and stop_of(h, "p1:open") == 2 - sale
    assert held(h) == 5 - sale and min(shorts) >= 0
    assert not [e for e in h.coord.store.exceptions(open_only=True)
                if e.kind in C.WITHOUT_STOP_KINDS]
    # Only stop sizes changed after the sale: nothing else was sent.
    assert only_stops_after(h, "MANUAL-inv-plover-1")
    h.coord.close()


# ================================================ seam 5: one alert, one live number per idea
#
# DECIDED 61 point 6 and DECIDED 62 point 3: one durable alert as soon as held shares lack a
# working stop, showing held, without a working stop, and what the unresolved exit may still sell.
# For one idea exactly one record of WITHOUT_STOP_KINDS is open; every record that names a
# quantity WITHOUT a working stop takes it from the same live computation (the cycle's alert), so
# no two open records state different numbers for the same shares. The order's own record (what
# is unresolved, what proof is missing, the release phrase) stays a separate record and states no
# such number of its own. The cycle's ``invariants`` check all of this after every cycle.


def test_seam5_a_settled_exits_record_states_no_number_of_its_own_beside_the_alert(tmp_path):
    h, w = withheld(tmp_path, Action.REDUCE)
    assert stop_of(h) == 1
    w.until_terminal = False
    h.broker.cancel(REF)  # cancelled by hand at the broker; its row stays hidden for now
    assert settle(h, REF, "CANCELLED").status == "APPLIED"
    for _ in range(2):
        cycle(h)
    assert C.STOP_WITHHELD_AFTER_SETTLEMENT in kinds(h)
    assert C.HELD_WITHOUT_WORKING_STOP in kinds(h)
    sale = hand_sale(h, 1)  # a hand sale, not attributed yet: the broker holds 1, the ledger 2
    for _ in range(4):
        cycle(h)  # the window confirms the lower position: the cover rule cuts the stop
    assert stop_of(h) == 0 and C.UNPROTECTED_POSITION in kinds(h)
    [withheld_rec] = [e for e in h.coord.store.exceptions(open_only=True)
                      if e.kind == C.STOP_WITHHELD_AFTER_SETTLEMENT]
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind in C.WITHOUT_STOP_KINDS]
    assert alert.detail.startswith("2 of 2 ZZQ held by p1:open WITHOUT a working stop")
    assert cat.release_phrase(REF) in withheld_rec.detail and REF in withheld_rec.detail
    assert withheld_rec.detail.startswith(f"{REF}, settled by you CANCELLED, may still sell 1 of")
    assert attribute(h, sale).status == "APPLIED"
    w.until_terminal = True  # the cancelled row shows: the end is proven
    for _ in range(4):
        cycle(h)
    assert stop_of(h) == 1 and ledger(h) == {"p1:open": 1} and held(h) == 1
    assert not [k for k in kinds(h) if k in C.WITHOUT_STOP_KINDS
                or k == C.STOP_WITHHELD_AFTER_SETTLEMENT]
    h.coord.close()


def test_seam5_a_refused_exits_record_follows_the_live_number(tmp_path):
    h, w = withheld(tmp_path, Action.REDUCE)
    late = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert late.state == IntentState.REFUSED
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    assert rec.detail.startswith("1 of 2 ZZQ held by p1:open WITHOUT a working stop")
    cycle(h)
    w.until_terminal = False
    w.fill(w.original().broker_order_id)  # the hidden reduce fills, still hidden
    for _ in range(4):
        cycle(h)  # the window cuts the stop on the remaining share: 2 of 2 without
    assert stop_of(h) == 0
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    assert rec.detail.startswith("2 of 2 ZZQ held by p1:open WITHOUT a working stop")
    changed = [e for e in h.coord.store.journal() if e.event == C.WITHOUT_STOP_TEXT_CHANGED
               and e.detail.get("kind") == C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    assert len(changed) == 1  # once per change, not per cycle
    h.coord.close()


# ================================================ seam 6: flat but exposed stays visible
#
# DECIDED 62, point 3: an unresolved sell that can still execute after the idea goes flat is a
# separate risk kept visible. Whenever an idea is flat and an order of one of its exits may still
# execute, a blocking record naming that order and the release phrase is open: a SETTLED exit
# (OPERATOR_SETTLEMENT_UNVERIFIED), an UNSETTLED exit held back under rule R and case D (its
# executions shown, its row not: UNKNOWN_OUTCOME_EXIT_NOT_RESENT, which for case D says that the
# release does not apply), each flattened by the operator's real attribution. The record is open
# from the moment the attribution is applied (a new opening in the contract is refused at once),
# and after every cycle.


def _case_d(tmp_path):
    h = harness(tmp_path)
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    w.fill(w.original().broker_order_id, 1)
    ex = SimBroker.executions  # its executions shown, its order row hidden (proof P2, case D)
    h.broker.executions = lambda since=None: list(ex(h.broker, since))
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(REF).state == IntentState.UNRESOLVED and ledger(h) == {"p1:open": 1}
    assert C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)  # held, not flat: the alert only
    return h, w


@pytest.mark.parametrize("path", ["held_back", "settled", "case_d"])
def test_seam6_flat_after_an_attribution_the_order_that_may_still_execute_stays_blocking(
        tmp_path, path):
    if path == "case_d":
        h, w = _case_d(tmp_path)
        left, kind = 1, C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT
    else:
        h, w = withheld(tmp_path)
        w.cancel_mode = "fail"  # the hidden close stays live: the bot's cancels never reach it
        left, kind = 2, C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT
        if path == "settled":
            assert settle(h, REF).status == "APPLIED"
            cycle(h)
            kind = C.OPERATOR_SETTLEMENT_UNVERIFIED
    assert attribute(h, hand_sale(h, left)).status == "APPLIED"
    assert ledger(h) == {"p1:open": 0} and held(h) == 0

    def exposed():
        recs = [e for e in h.coord.store.exceptions(open_only=True)
                if e.order_ref == REF and e.kind == kind]
        assert len(recs) == 1 and kind in C.INSTRUMENT_BLOCKING_KINDS, kinds(h)
        return recs[0].detail

    exposed()  # at once, before any cycle
    from execution_harness import open_action
    out = h.execute("p7", open_action(entry="50.02", stop="47.29", target="55.73"))
    assert out.state == IntentState.REFUSED and not out.filled_quantity
    for _ in range(4):
        cycle(h)
    text = exposed()
    assert text.startswith(f"The idea p1:open is flat; the order {REF} for {left} may still "
                           f"execute; if it does the account is short by up to {left}")
    assert cat.release_phrase(REF) in text
    if path == "case_d":
        assert f"The release ({cat.release_phrase(REF)}) does not apply" in text
        res = release(h)
        assert res.status == "REFUSED" and res.reasons[0].startswith("BROKER_SHOWS_ORDER")
    else:
        assert f"then {cat.release_phrase(REF)}" in text
    h.coord.close()


def test_seam6_no_text_offers_the_release_for_case_d_while_shares_are_held(tmp_path):
    # Case D while the idea still holds 1: the alert names the hidden remainder but never offers
    # the release (it would be refused: the broker shows the order's executions).
    h, _w = _case_d(tmp_path)
    [alert] = [e for e in h.coord.store.exceptions(open_only=True)
               if e.kind in C.WITHOUT_STOP_KINDS]
    assert f"1 may still be sold by: {REF} (1 unfilled, outcome unknown" in alert.detail
    assert "RELEASE " not in alert.detail
    late = h.execute("c9", action("close9", Action.CLOSE, idea="p1:open"))
    assert late.state == IntentState.REFUSED
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT]
    assert "RELEASE " not in rec.detail and REF in rec.detail
    assert release(h).status == "REFUSED"
    h.coord.close()


# ================================================ seam 8: the catalog and the operator's texts
#
# Every record kind the code opens is classed in the catalog exactly once (the kinds read from
# the source, not from a list kept by hand); the instructions name the release and the
# attribution by their exact phrases where they apply, never let "without a working stop" read as
# "safe to sell by hand", and say what rule R does now (EXIT_FOUND_BEFORE_RESEND: the
# replacement waits; it no longer says the exit is not sent again and must be made by hand).

# Kinds main opens that the catalog has never classed; they fail closed (EVIDENCE: no operator
# action). Neither rule R nor the releases open them; listed so that a new one cannot hide.
MAIN_UNCLASSED = {"ENTRY_ANCHOR_PAPER_ONLY", "EXIT_FILLS_NOT_APPLIED", "EXIT_OUTCOME_UNKNOWN",
                  # paper mode's reconciliation rule (runtime-to-paper): no operator tool runs
                  # in paper mode; the exception names the order to cancel in TWS
                  "PAPER_WORKING_ORDER_WHILE_FLAT"}


def _opened_kinds() -> set[str]:
    import importlib
    mods = {"execution/coordinator.py": "tradingbot.execution.coordinator",
            "execution/settlement.py": "tradingbot.execution.settlement",
            "execution/replay.py": "tradingbot.execution.replay",
            "execution/store.py": "tradingbot.execution.store",
            "runtime/service.py": "tradingbot.runtime.service"}
    out: set[str] = set()
    for rel, name in mods.items():
        mod = importlib.import_module(name)
        for node in ast.walk(ast.parse((SRC / rel).read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            arg = None
            if node.func.attr == "raise_exception" and len(node.args) >= 2:
                arg = node.args[1]
            elif node.func.attr == "execute" and node.args \
                    and isinstance(node.args[0], ast.Constant) \
                    and "INSERT INTO exec_exceptions" in str(node.args[0].value):
                arg = node.args[1].elts[1]
            if arg is None:
                continue
            if isinstance(arg, ast.Name) and arg.id == "kind" and rel == "execution/store.py":
                continue  # raise_exception itself
            value = arg.value if isinstance(arg, ast.Constant) else getattr(mod, arg.id)
            assert isinstance(value, str), (rel, node.lineno)
            out.add(value)
    return out


def test_seam8_every_record_kind_opened_is_classed_exactly_once():
    tree = ast.parse((SRC / "execution/operator_catalog.py").read_text(encoding="utf-8"))
    [table] = [n.value for n in tree.body if isinstance(n, ast.AnnAssign)
               and getattr(n.target, "id", "") == "EXCEPTION_ACTIONS"]
    keys = [k.value for k in table.keys]
    assert len(keys) == len(set(keys))  # exactly once
    opened = _opened_kinds()
    assert {C.HELD_WITHOUT_WORKING_STOP, C.EXIT_REPLACEMENT_NOT_SENT,
            C.STOP_WITHHELD_AFTER_SETTLEMENT, C.OPERATOR_SETTLEMENT_UNVERIFIED} <= opened
    assert opened - MAIN_UNCLASSED == set(cat.EXCEPTION_ACTIONS)
    assert not MAIN_UNCLASSED & set(cat.EXCEPTION_ACTIONS)
    assert all(cat.action_for(k)[0] == cat.EVIDENCE for k in MAIN_UNCLASSED)


def test_seam8_the_instructions_name_both_phrases_and_never_call_shares_safe_to_sell():
    assert cat.RELEASE_REF == cat.release_phrase("<ref>")
    assert cat.ATTRIBUTE_IDEA == cat.attribute_hint("<idea>")
    releasable = (C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT, C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
                  C.STOP_WITHHELD_AFTER_SETTLEMENT, C.OPERATOR_SETTLEMENT_UNVERIFIED,
                  C.HELD_WITHOUT_WORKING_STOP, C.UNPROTECTED_POSITION)
    hand_exit = (C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT, C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT,
                 C.STOP_WITHHELD_AFTER_SETTLEMENT, C.HELD_WITHOUT_WORKING_STOP,
                 C.UNPROTECTED_POSITION, C.EXIT_REPLACEMENT_NOT_SENT, C.EXIT_FOUND_BEFORE_RESEND)
    for kind in releasable:
        assert cat.RELEASE_REF in cat.action_for(kind)[1], kind
    for kind in hand_exit:
        text = cat.action_for(kind)[1]
        assert cat.ATTRIBUTE_IDEA in text, kind
    for kind, (_, text) in cat.EXCEPTION_ACTIONS.items():
        assert "safe to sell" not in text.replace("not safe to sell", ""), kind
        if kind in releasable and "by hand" in text and kind != C.OPERATOR_SETTLEMENT_UNVERIFIED:
            assert "short" in text, kind  # what a hand sale beside the order risks
    found = cat.action_for(C.EXIT_FOUND_BEFORE_RESEND)[1]
    assert "replacement" in found and "it is not sent again: exit by hand" not in found


# ================================================ seam 10: what the hand-backs left to the merge
#
# The releases' guard against an exit whose fills the ledger already applied (their mutant B10,
# "kept as a guard for the states rule R may create, not proven unreachable") is reachable under
# rule R: case D flattened by an attribution, the broker no longer reporting the order's
# executions (at IBKR they age out with the day). The release is refused on it; its record keeps
# saying the release does not apply.


def test_seam10_case_d_once_its_executions_age_out_is_refused_by_the_applied_fills_guard(
        tmp_path):
    h, _w = _case_d(tmp_path)
    assert attribute(h, hand_sale(h, 1)).status == "APPLIED"
    cycle(h)
    ex = SimBroker.executions
    h.broker.executions = lambda since=None: [f for f in ex(h.broker, since)
                                              if f.order_ref != REF]
    res = release(h)
    assert res.status == "REFUSED"
    assert res.reasons == ["RELEASE_NOT_APPLICABLE:LEDGER_HAS_FILLS_OF_THIS_ORDER:1"]
    cycle(h)
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT]
    assert "does not apply" in rec.detail
    h.coord.close()


# ================================================ seam 9: the docs as one document
#
# docs/EXECUTION_CORE.md and docs/OPERATIONS.md were rewritten by the two halves apart. Neither
# may describe the other half as absent, future or different from the code: the state machine
# shows the release and the takeover, every record kind rule R adds has its row in the runbook,
# and the statements the join made false are gone.


def test_seam9_the_docs_describe_the_joined_code():
    docs = SRC.parents[1] / "docs"
    core = (docs / "EXECUTION_CORE.md").read_text(encoding="utf-8")
    ops = (docs / "OPERATIONS.md").read_text(encoding="utf-8")
    machine = core[core.index("## Intent state machine"):core.index("## The never-resend rule")]
    for word in ("release_exit_absent", "attribute_executions", "ATTESTED_EXIT_RELEASED",
                 "OPERATOR_TOOK_OVER", "OPERATOR_SATISFIED", "EXIT_REPLACEMENT_RECORDED"):
        assert word in machine, word
    for kind in (C.HELD_WITHOUT_WORKING_STOP, C.EXIT_REPLACEMENT_NOT_SENT,
                 C.EXIT_FOUND_BEFORE_RESEND, C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT,
                 C.STOP_WITHHELD_AFTER_SETTLEMENT, C.EXIT_REFUSED_BESIDE_UNCONFIRMED_EXIT):
        assert f"| `EXECUTION_EXCEPTION` with `{kind}`" in ops, kind
    for stale in ("worker B", "worker A", "no human release", "nothing places it back",
                  "it does not place it back", "exits are, after", "There is no manual release",
                  "It is not sent again: a second order under the same ref",
                  "when the bot sends it again", "The text leads with the shares without the "):
        assert stale not in core and stale not in ops, stale


def test_seam2_a_replacement_settled_before_it_was_sent_is_never_said_to_be_able_to_sell(
        tmp_path, monkeypatch):
    # The replacement is recorded, the process dies before it is sent (attempts 0), and the
    # operator settles it NOT_AT_BROKER: nothing was ever sent under its ref. Its verification
    # record does not say it may still sell; it stops counting in the next sync (journaled once,
    # rule "never submitted"), the stop covers what is held, and the record lifts on its evidence.
    real = ExecutionCoordinator._submit_exit
    armed = {"on": True}

    def submit_exit(self, intent, order):
        if intent.order_ref == RREF and armed["on"]:
            armed["on"] = False
            raise SimulatedCrash("invented: the process dies before the replacement is sent")
        return real(self, intent, order)

    monkeypatch.setattr(ExecutionCoordinator, "_submit_exit", submit_exit)
    h, w = withheld(tmp_path)
    h.broker.cancel(REF)
    with pytest.raises(SimulatedCrash):
        cycle(h)
    w.restart()
    assert settle(h, RREF).status == "APPLIED"
    [rec] = [e for e in h.coord.store.exceptions(open_only=True)
             if e.kind == C.OPERATOR_SETTLEMENT_UNVERIFIED and e.order_ref == RREF]
    assert "may still sell" not in rec.detail and "short by up to" not in rec.detail
    for _ in range(6):
        cycle(h)
    proven = [e for e in h.coord.store.journal(RREF) if e.event == C.SETTLED_EXIT_END_PROVEN]
    assert len(proven) == 1 and proven[0].detail["attempts"] == 0
    assert stop_of(h) == 2 and C.UNPROTECTED_POSITION not in kinds(h)
    assert not [e for e in h.coord.store.exceptions(open_only=True)
                if e.kind == C.OPERATOR_SETTLEMENT_UNVERIFIED]
    h.coord.close()


def test_seam6_the_attribution_opens_no_record_while_shares_are_held_or_for_an_unsent_exit(
        tmp_path):
    # The attribution opens an order's blocking record only for an idea it flattened, and only
    # for an exit that was submitted: (a) a hand sale of 1 of 2 attributed before the bot has held
    # its lost close back leaves the record to rule R's own decision (the idea still holds 1);
    # (b) a close written ahead and never sent (attempts 0) beside a hand exit of everything gets
    # no record "may still execute": nothing was sent, and the recovered send is refused (flat).
    h = harness(tmp_path / "a")
    w = World(h)
    opened(h)
    lost_ack_close(h, w)
    assert attribute(h, hand_sale(h, 1)).status == "APPLIED"
    assert ledger(h) == {"p1:open": 1}
    assert C.UNKNOWN_OUTCOME_EXIT_NOT_RESENT not in kinds(h)
    h.coord.close()
    h = harness(tmp_path / "b")
    World(h)
    opened(h)
    ref = h.record_never_sent("c1", action("close1", Action.CLOSE, idea="p1:open"))
    assert attribute(h, hand_sale(h, 2)).status == "APPLIED"
    assert ledger(h) == {"p1:open": 0}
    assert not [e for e in h.coord.store.exceptions(open_only=True) if e.order_ref == ref]
    for _ in range(3):
        cycle(h)
    assert h.coord.intent(ref).state == IntentState.REFUSED
    assert not [e for e in h.coord.store.exceptions(open_only=True)
                if e.order_ref == ref and e.kind in C.INSTRUMENT_BLOCKING_KINDS]
    h.coord.close()
