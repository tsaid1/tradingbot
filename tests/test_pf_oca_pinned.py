"""paper-portfolio-1: the stop and target pair's one-cancels-all type, pinned, checked, netted (B3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The independent review of 946074b, B3. (1) PINNED: ExperimentCaps.oca_type = 1 (cancel with
# block) for paper-portfolio-1 only; its digest changes, the four others do not. (2) CHECKED AT THE
# WIRE in this mode: a frame with a group only as a SELL child of the pinned type, named
# "<its entry's reference>.OCA" from its own reference; a type only with a group; the check runs
# before the count, so a refused frame is neither counted nor sent. (3) NETTED ONLY ON A CONFIRMED
# GROUP: the session reports a working order's group only when the broker's listing echoed it with
# the pinned type; the guard counts two sells of one entry once only in such a common group. After
# a restart and a reconnect the group and its type come from the broker's echo. Tests' timings.
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import step, two_ideas
from test_pf_rules import CON, DIGESTS, PF1, STAGED, ctx, sell, stop

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders.counter import caps_digest
from tradingbot.ibkr_orders.guard import ALLOW, RefusalReason, WorkingOrder, order_guard
from tradingbot.ibkr_orders.session import _wire_check

PF1_DIGEST_946074B = "129c856fecfeb2463b7603362a058cf02bfc924e8290a322538c05c89646e376"
GROUP = "TB-b.OCA"


# ---------------------------------------------------------------- 1. pinned
def test_the_type_is_pinned_in_this_experiment_s_caps_only():
    assert PF1.oca_type == C.OCA_CANCEL_WITH_BLOCK == 1
    assert {c.name: caps_digest(c) for c in STAGED} == DIGESTS  # the four others unchanged
    assert caps_digest(PF1) != PF1_DIGEST_946074B  # this one changes (no campaign journal yet)
    assert caps_digest(replace(PF1, oca_type=0)) == PF1_DIGEST_946074B  # by the type alone


# ---------------------------------------------------------------- 2. on the wire
def _frames(run):
    return [f for f in run.tws.placed()]


def test_an_entry_with_a_stop_and_a_target_sends_the_group_and_the_type_on_both_children(
        tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        d = step(run, H.OPEN_B)
        assert d["status"] == "EXECUTED", d
        entry, *children = _frames(run)
        assert entry.order.action == "BUY" and not entry.order.ocaGroup
        assert not entry.order.ocaType
        assert sorted(f.order.orderType for f in children) == ["LMT", "STP"]
        for f in children:
            assert f.order.ocaGroup == f"{d['order_ref']}.OCA" and f.order.ocaType == 1
            assert f.order.parentId == entry.orderId and f.order.action == "SELL"


def test_an_entry_with_a_stop_only_sends_no_group(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        d = step(run, H.OPEN_A)
        assert d["status"] == "EXECUTED", d
        entry, child = _frames(run)
        assert child.order.orderType == "STP" and child.order.parentId == entry.orderId
        assert not child.order.ocaGroup and not child.order.ocaType


def _child_frame(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        assert step(run, H.OPEN_B)["status"] == "EXECUTED"
        entry, child, _ = _frames(run)
        policy = (entry.order.account, entry.contract.conId, PF1)
        return entry, child, policy


@pytest.mark.parametrize("case", ["type 0", "type 2", "type 3", "a group on a BUY",
                                  "a group on a parentless SELL", "another group's name",
                                  "a type without a group"])
def test_each_frame_the_wire_refuses(tmp_path, case):
    entry, child, policy = _child_frame(tmp_path)
    assert _wire_check(child, policy) == [] and _wire_check(entry, policy) == []
    req = type(child)()
    req.CopyFrom(entry if case == "a group on a BUY" else child)
    o = req.order
    if case.startswith("type "):
        o.ocaType = int(case[-1])
    elif case == "a group on a BUY":
        o.ocaGroup, o.ocaType = child.order.ocaGroup, 1
    elif case == "a group on a parentless SELL":
        o.parentId = 0
    elif case == "another group's name":
        o.ocaGroup = "TB-other.OCA"
    else:
        o.ClearField("ocaGroup")
    problems = _wire_check(req, policy)
    assert problems and all("one-cancels-all" in p for p in problems), problems
    # the earlier experiments' frames are not judged by this rule (their caps have no portfolio)
    assert "one-cancels-all group" not in _wire_check(req, (policy[0], policy[1], C.PAPER_TEST_1))


def test_a_refused_frame_is_neither_sent_nor_counted(tmp_path, monkeypatch):
    # B's stop raised by the publisher: its amendment frame carries the group; made to carry type
    # 3, the session's check refuses it before the count; nothing reaches the broker.
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        real = run.session._proto

        def type_3(p):
            req = real(p)
            if req.order.ocaGroup:
                req.order.ocaType = 3
            return req

        monkeypatch.setattr(run.session, "_proto", type_3)
        sent, counted = len(run.tws.requests), len(run.session.journal_entries())
        d = step(run, H.RAISE_B)
        assert d["status"] != "EXECUTED", d
        assert [n for n, _ in run.tws.requests[sent:]
                if n in ("PLACE_ORDER", "CANCEL_ORDER")] == []
        assert len(run.session.journal_entries()) == counted
        stop_ = next(f for f in run.tws.orders.values()
                     if f.order.orderRef.endswith(f"{ref_b}.STP"))
        assert stop_.working and stop_.order.ocaType == 1  # the original, untouched


# ---------------------------------------------------------------- 3. the netting
POS = Decimal(2076)  # idea A holds 948 (a stop), idea B 1128 (a stop and a target)


def _working(group_stop=GROUP, group_target=GROUP):
    return [WorkingOrder(order_id=21, con_id=CON, action="SELL", remaining=Decimal(948),
                         parent_id=20),
            WorkingOrder(order_id=31, con_id=CON, action="SELL", remaining=Decimal(1128),
                         parent_id=30, oca_group=group_stop),
            WorkingOrder(order_id=32, con_id=CON, action="SELL", remaining=Decimal(1128),
                         parent_id=30, oca_group=group_target)]


def test_a_pair_in_one_confirmed_group_counts_once():
    # a lone sell beside B's pair: room = held - A's stop - B's pair once = 0; the pair counted
    # once, a lone 0 passes nothing more, so judge a close of A's own size after A's stop is gone
    working = _working()[1:]
    assert order_guard(sell(qty=948), ctx(position=POS, working=working)) is ALLOW
    # an amendment of B's stop: its target is its sibling (the same parent, the same group)
    amend = stop(qty=1128, oid=31, parent=30, oca_group=GROUP, oca_type=1)
    c = ctx(position=POS, working=_working(), original=amend)
    assert order_guard(amend, c) is ALLOW


@pytest.mark.parametrize("groups", [("", ""), (GROUP, ""), ("", GROUP), (GROUP, "TB-c.OCA")],
                         ids=["no group", "the target unconfirmed", "the stop unconfirmed",
                              "two groups"])
def test_without_a_common_confirmed_group_each_counts_and_the_excess_is_refused(groups):
    working = _working(*groups)[1:]
    refusal = order_guard(sell(qty=948), ctx(position=POS, working=working))
    assert refusal.reason == RefusalReason.SELL_EXCEEDS_POSITION, refusal
    amend = stop(qty=1128, oid=31, parent=30, oca_group=groups[0], oca_type=1)
    refusal = order_guard(amend, ctx(position=POS, working=_working(*groups), original=amend))
    assert refusal.reason == RefusalReason.SELL_EXCEEDS_POSITION, refusal


def test_a_lone_stop_is_counted_in_full_as_before():
    working = [WorkingOrder(order_id=41, con_id=CON, action="SELL", remaining=Decimal(948),
                            parent_id=0)]
    assert order_guard(sell(qty=1128), ctx(position=POS, working=working)) is ALLOW
    assert order_guard(sell(qty=1129), ctx(position=POS, working=working)).reason == \
        RefusalReason.SELL_EXCEEDS_POSITION


def test_the_earlier_experiments_still_net_on_the_parent_alone():
    # unchanged for them: a pair of one parent counts once whether or not it shares a group
    caps = C.PAPER_TEST_1
    working = _working("", "")[1:]
    c = ctx(caps, position=POS, working=working)
    assert caps.oca_type == 0 and caps.portfolio is None
    from tradingbot.ibkr_orders.guard import _other_working_sells
    assert _other_working_sells(c, sell(qty=1)) == Decimal(1128)


# ---------------------------------------------------------------- after a restart, a reconnect
def _pair_groups(run, ref) -> list[str]:
    _, _, working = run.session._fresh_state()
    ids = {f.order_id for f in run.tws.orders.values()
           if f.order.orderRef.endswith((f"{ref}.STP", f"{ref}.TGT")) and f.working}
    return sorted(w.oca_group for w in working if w.order_id in ids)


@pytest.mark.parametrize("how", ["restart", "reconnect"])
def test_after_a_restart_or_a_reconnect_the_pair_is_netted_from_the_broker_s_echo(tmp_path, how):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        before = _pair_groups(run, ref_b)
        assert before == [f"{ref_b}.OCA"] * 2
        if how == "restart":
            run.restart()
        else:
            run.drop()
        run.cycles(2)
        assert _pair_groups(run, ref_b) == before  # from the echo: the group and its type 1
        raise_ = step(run, H.RAISE_B)  # a stop amendment still passes
        assert raise_["status"] == "EXECUTED", raise_
        close = step(run, H.CLOSE, cycles=3)  # and the publisher's close of B
        assert close["status"] == "EXECUTED", close


def test_an_echo_of_another_type_is_not_a_confirmed_group(tmp_path):
    # The broker reports B's pair with type 3 (reduce on fill, no block): the two could both
    # fill, so after the restart they count on their own; the stop's raise, which needs the pair
    # netted once, is refused (nothing sent) rather than judged on a group that is not confirmed.
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        for f in run.tws.orders.values():
            if f.order.orderRef.endswith((f"{ref_b}.STP", f"{ref_b}.TGT")):
                f.order.ocaType = 3
        run.restart()
        run.cycles(1)
        assert _pair_groups(run, ref_b) == ["", ""]
        sent = len(run.tws.placed())
        d = step(run, H.RAISE_B)
        assert d["status"] != "EXECUTED", d
        assert len(run.tws.placed()) == sent
        (why,) = [e.detail["detail"] for e in run.service.coordinator.store.journal()
                  if e.event == "MODIFY_NOT_CONFIRMED"]
        assert "SELL_EXCEEDS_POSITION (1128 > 2076 held - working sells = 0)" in why, why


def test_a_group_the_broker_adds_to_a_lone_stop_changes_nothing(tmp_path):
    # The staged experiments saw the broker add its own group of type 3 to a bracket's child sent
    # without one. A lone stop is counted in full either way; its amendment still passes.
    with H.PortfolioRun(tmp_path / "run") as run:
        d = step(run, H.OPEN_A)
        assert d["status"] == "EXECUTED", d
        child = run.stop_order(d["order_ref"])
        child.order.ocaGroup, child.order.ocaType = "BROKER-GROUP-7", 3
        run.tws.announce(child)
        run.cycles(1)
        raise_ = step(run, H.RAISE_A)
        assert raise_["status"] == "EXECUTED", raise_
