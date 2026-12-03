"""paper-portfolio-1: the review's round-2 items on the confirmed-group netting (before a campaign)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The independent review's round 2, section 2 (b), "before the campaign, not before the draft":
# (i) when an amendment is judged, the order's OWN group counts only as the broker's listing
# confirmed it (the same echoed-type filter as the others), so a stop echoed with type 3 beside a
# target echoed with type 1 in one group never nets; (ii) a confirmed group counts at its LARGER
# member; (iii) a publisher's reduction of an idea with a stop and a target while another idea is
# held: the two members are unequal for a moment (one resized before the other), nothing that
# must pass is refused, and the working sales never exceed the position. Tests' timings.
from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import step, two_ideas
from test_pf_rules import CON, ctx, sell, stop

from tradingbot.ibkr_orders.guard import (
    ALLOW,
    RefusalReason,
    WorkingOrder,
    _other_working_sells,
    order_guard,
)

POS = Decimal(2076)  # idea A holds 948 (a stop), idea B 1128 (a stop and a target)
GROUP = "TB-b.OCA"


def _w(oid, qty, parent, group=""):
    return WorkingOrder(order_id=oid, con_id=CON, action="SELL", remaining=Decimal(qty),
                        parent_id=parent, oca_group=group)


# ---------------------------------------------------------------- (i)
@pytest.mark.parametrize(("stop_group", "allowed"), [(GROUP, True), ("", False)],
                         ids=["both confirmed", "the stop echoed with another type"])
def test_an_amended_order_s_own_group_counts_only_as_the_broker_confirmed_it(stop_group,
                                                                            allowed):
    # The session reports B's stop without its group when the broker echoed it with type 3; its
    # target with type 1 keeps the group. The stop's amendment carries the group from its track.
    working = [_w(21, 948, 20), _w(31, 1128, 30, stop_group), _w(32, 1128, 30, GROUP)]
    amend = stop(qty=1128, oid=31, parent=30, oca_group=GROUP, oca_type=1)
    decision = order_guard(amend, ctx(position=POS, working=working, original=amend))
    if allowed:
        assert decision is ALLOW
    else:
        assert decision.reason == RefusalReason.SELL_EXCEEDS_POSITION, decision


# ---------------------------------------------------------------- (ii)
@pytest.mark.parametrize(("stop_qty", "target_qty"), [(528, 1128), (1128, 528)])
def test_a_confirmed_group_counts_at_its_larger_member(stop_qty, target_qty):
    working = [_w(31, stop_qty, 30, GROUP), _w(32, target_qty, 30, GROUP)]
    assert _other_working_sells(ctx(position=POS, working=working), sell(qty=1)) == Decimal(1128)
    assert order_guard(sell(qty=948), ctx(position=POS, working=working)) is ALLOW
    assert order_guard(sell(qty=949), ctx(position=POS, working=working)).reason == \
        RefusalReason.SELL_EXCEEDS_POSITION


# ---------------------------------------------------------------- (iii)
def test_a_reduction_beside_another_idea_never_sells_more_than_is_held(tmp_path):
    with H.PortfolioRun(tmp_path / "run") as run:
        _, ref_b = two_ideas(run)
        tws, rows = run.tws, []

        def record(why):
            groups, loose = {}, 0
            for fo in tws.orders.values():
                if not (fo.working and fo.order.action == "SELL"):
                    continue
                left = int(Decimal(fo.order.totalQuantity) - fo.filled)
                if fo.order.ocaGroup and fo.order.ocaType == 1:  # the broker's own group, type 1
                    key = (fo.order.parentId, fo.order.ocaGroup)
                    groups[key] = max(groups.get(key, 0), left)
                else:
                    loose += left
            pair = sorted((fo.order.orderType, int(Decimal(fo.order.totalQuantity) - fo.filled))
                          for fo in tws.orders.values() if fo.working
                          and fo.order.orderRef.endswith((f"{ref_b}.STP", f"{ref_b}.TGT")))
            rows.append((why, sum(groups.values()) + loose, run.broker_position(), pair))

        real_set, place = tws._set, tws.on["PLACE_ORDER"]

        def set_(fo, status, *a, **k):
            out = real_set(fo, status, *a, **k)
            record(f"status {fo.order_id} {status}")
            return out

        def place_(s, conn, req):
            out = place(s, conn, req)
            record(f"place {req.orderId} {req.order.orderType} {req.order.totalQuantity}")
            return out

        tws._set, tws.on["PLACE_ORDER"] = set_, place_
        held_b = run.ideas()
        d = step(run, H.REDUCE_A, cycles=3)  # "selling half": the publisher's reduction of B
        assert d["action"] == "REDUCE" and d["status"] == "EXECUTED", d
        assert rows and all(sells <= pos for _, sells, pos, _ in rows), rows
        # the moment the two members differ (the stop resized before the target)
        assert any(len({q for _, q in pair}) == 2 for _, _, _, pair in rows), rows
        after = run.ideas()
        assert sorted(q for q, _, _ in after.values()) != sorted(q for q, _, _ in held_b.values())
        assert all(p == "CONFIRMED" for _, _, p in after.values())
