"""Journals written by MAIN's code (c8df521), for the upgrade tests of correction 1, item 4.

Not collected by pytest. Regenerate from a scratch export of main's source, outside this repo:
  git archive c8df521 src tests | tar -x -C <export>
  PYTHONPATH=<export>/src python make_fixtures.py <export>/tests <this folder>
Each class is played on main's own code (its store, coordinator and settlement), the process is
stopped, and the execution store and the simulated broker's file are dumped as SQL text.
Invented sequences, the simulated broker, the invented ticker of the test harness only.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, sys.argv[1])
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)

from execution_harness import Harness, action, open_action

import tradingbot
from tradingbot.execution import operator_catalog as cat
from tradingbot.execution import settlement as S
from tradingbot.execution.broker import BrokerError
from tradingbot.execution.coordinator import order_ref_for
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.execution.store import UNRESOLVED_STATES
from tradingbot.models import Action, MockPolicy

# The journals must be written by main's code, never by this checkout's.
assert Path(tradingbot.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve().parent), \
    tradingbot.__file__
XREF = order_ref_for("c1", 1, "x1")
P1 = "p1:open"
THIRD = "0.33333333333333333333333333333333"
NOTE = "invented: checked every client at the alder desk"
OP = "inv-op-alder"


class Unseen:
    def __init__(self, h, ref):
        self.h, self.ref = h, ref
        self.rows, self.execs, self.shown = True, False, set()
        b = h.broker
        oo, co, ex, cancel = b.open_orders, b.completed_orders, b.executions, b.cancel
        b.open_orders = lambda: [o for o in oo() if not (self.rows and o.order_ref == self.ref)]
        b.completed_orders = lambda since=None: [o for o in co(since)
                                                 if not (self.rows and o.order_ref == self.ref)]
        b.executions = lambda since=None: [f for f in ex(since) if f.order_ref != self.ref
                                           or self.execs or f.exec_id in self.shown]

        def cancel_(r):
            if r == self.ref and self.rows:
                raise BrokerError("invented: the cancel request of the alder desk failed")
            return cancel(r)
        b.cancel = cancel_


def harness(d, shares):
    h = Harness(Path(d), policy=MockPolicy(quantity=shares, quantity_per_add=2,
                                           max_notional_usd=Decimal(1000)))
    assert h.execute("p1", open_action(entry="50.02", stop="47.29", target=None)
                     ).filled_quantity == shares
    return h


def cyc(h, n=1):
    for _ in range(n):
        h.clock.advance(5)
        h.broker.set_quote("ZZQ", "49.98", "50.02")
        h.coord.recover()
        S.lift_verified_blocks(h.coord)


def unseen_exit(h, kind, fraction=None):
    v = Unseen(h, XREF)
    h.broker.script_next_submit("LOST_ACK_PLACED_RESTING")
    assert h.execute("c1", action("x1", kind, idea=P1, fraction=fraction)).order_ref == XREF
    cyc(h)
    assert h.coord.intent(XREF).state in UNRESOLVED_STATES
    return v


def declare(h, q, price):
    res = S.settle_intent(h.coord, request_id="inv-rq-main", order_ref=XREF, outcome="FILLED",
                          quantity=q, avg_price=str(price),
                          confirmation=cat.settle_phrase(XREF, "FILLED", q, str(price)),
                          note=NOTE, operator=OP)
    assert res.status == "APPLIED", res.reasons


def execs(h):
    return [f for f in SimBroker.executions(h.broker) if f.order_ref == XREF]


def dump(h, name, d):
    h.coord.close()
    for db in ("exec", "broker"):
        src = sqlite3.connect(str(Path(d) / f"{db}.sqlite3"))
        text = "\n".join(src.iterdump()) + "\n"
        src.close()
        (OUT / f"{name}_{db}.sql").write_text(text)
    pos = None
    src = sqlite3.connect(str(Path(d) / "exec.sqlite3"))
    src.row_factory = sqlite3.Row
    pos = dict(src.execute("SELECT quantity, status FROM exec_positions").fetchone())
    rows = [dict(r) for r in src.execute(
        "SELECT exec_id, quantity, declared_quantity, declared_state FROM exec_fills "
        "WHERE order_ref=? ORDER BY rowid", (XREF,))]
    src.close()
    broker = sum(p.quantity for p in SimBroker(Path(d) / "broker.sqlite3",
                                               clock=h.clock.now).positions())
    print(f"{name}: ledger {pos['quantity']} {pos['status']}, broker {broker}, rows {rows}")


def class1(d, finish=False):
    # A reduce of 1 of 3 fills unseen; the operator settles it FILLED 1 (DECLARED: no execution
    # of the order applied before). finish: main then applies the report (class 4, REPLACED).
    h = harness(d, 3)
    v = unseen_exit(h, Action.REDUCE, THIRD)
    SimBroker.fill(h.broker, XREF)
    cyc(h, 2)
    [f] = execs(h)
    declare(h, 1, f.price)
    cyc(h, 2)
    if finish:
        v.rows, v.execs = False, True
        cyc(h, 3)
    return h


def class2(d, processed=False):
    # A reduce of 3 of 4; one execution reported before the declaration; the operator settles
    # the total 3 (main stores the declared PART, 2). processed: main's next sync then marks it
    # PARTIAL and moves the remainder with an entry's sign.
    h = harness(d, 4)
    v = unseen_exit(h, Action.REDUCE, "0.75")
    for _ in range(3):
        SimBroker.fill(h.broker, XREF, quantity=1)
    first = execs(h)[0]
    v.shown = {first.exec_id}
    cyc(h, 2)
    declare(h, 3, first.price)
    if processed:
        cyc(h, 1)
    return h


def class3(d):
    # A reduce of 2 of 4 settled FILLED 2 (both executed); then one execution reported: main
    # applies it on top and marks the declaration PARTIAL with an entry's sign.
    h = harness(d, 4)
    v = unseen_exit(h, Action.REDUCE, "0.5")
    SimBroker.fill(h.broker, XREF, quantity=1)
    SimBroker.fill(h.broker, XREF, quantity=1)
    first, _second = execs(h)
    cyc(h, 2)
    declare(h, 2, first.price)
    cyc(h, 2)
    v.shown = {first.exec_id}
    cyc(h, 2)
    return h


for name, play in (("class1", class1), ("class2a", class2),
                   ("class2b", lambda d: class2(d, processed=True)), ("class3", class3),
                   ("class4", lambda d: class1(d, finish=True))):
    with tempfile.TemporaryDirectory() as d:
        dump(play(d), name, d)
print("written by", tradingbot.__file__)
