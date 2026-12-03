"""THE OWNER'S THREE REHEARSALS (DECIDED 91) of paper-portfolio-1's close on the FAKE SDK session, with
how long the shares lacked a confirmed stop. TEST-ONLY: nothing here is authorized to run against a
broker; ``tests/pf_harness.py`` patches every socket. Requires the real ``ibapi``. Not collected by
the suite (no ``test_`` prefix); the proofs that assert the same outcomes are
``tests/test_pf_close_proofs.py``.

    PYTHONPATH=src:tests python tests/pf_close_rehearsals.py OUT_DIR [--runs N] [--timings T]

His words: "Show me the stale-quote, partial-fill and fill-during-cancel rehearsals, including how
long shares lacked a confirmed stop." Each rehearsal holds a SECOND idea (a stop only) in the same
contract before the idea it closes (a stop and a target), and checks that the second idea's orders
are never touched. ``--timings product`` builds the order session with every timing the product's
own and lets the clock flow through the close; ``--timings tests`` uses the tests' short reads and
pins the deciding cycle; ``both`` (the default) runs each.

What each rehearsal records, from the fake broker's own record (its handlers, wrapped): every
placement and cancel it received and every status it set, in order, with the moment on the
monotonic clock and on the session's clock; every open-orders listing it answered and the orders it
listed working. From these:

* ``lacked_stop_from_broker_cancel``: from the moment the broker set the idea's ORIGINAL stop
  Cancelled to the first listing that shows the RESTORED stop working (the session's confirmation
  read: the core confirms protection from that listing);
* ``lacked_stop_from_last_listing``: from the last listing that showed the original stop working to
  that same first listing of the restored one (the longer, the stricter reading);

each on the session's clock (in production the wall clock; here it also counts the harness's
advance of five seconds per cycle, which stands for the service's own cycle wait) and on the
monotonic clock (the real time the code took). When the original stop never left the broker, both
are zero; when the idea was sold while its stop still worked, there is nothing to protect.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pf_harness as H
from test_pf_close_proofs import RestingSale
from test_pf_refused_close import (
    BadQuotes,
    close_cycle,
    held,
    idea_of,
    protective,
    sells,
)

CASES = ("stale before the cancels", "stale after the cancels", "partial fill",
         "the target fills during its cancel", "the stop fills during its cancel",
         "not live between the two cancels", "stale between the two cancels")
PRODUCT_ONLY = {"stale between the two cancels"}  # a stale read needs the product's 8 s window


class Timeline:
    """The fake broker's own record, with its moments."""

    def __init__(self, run) -> None:
        self.run, self.rows = run, []
        tws, on = run.tws, run.tws.on
        place, cancel, listing, set_status = (on["PLACE_ORDER"], on["CANCEL_ORDER"],
                                              on["REQ_ALL_OPEN_ORDERS"], tws._set)

        def placed(s, conn, req):
            o = req.order
            what = (f"{o.action} {o.orderType} {Decimal(o.totalQuantity):f}"
                    f"{' parent ' + str(o.parentId) if o.parentId else ''}"
                    f"{' (amendment)' if req.orderId in s.orders else ''}")
            self.mark("PLACE", req.orderId, what)
            return place(s, conn, req)

        def cancelled(s, conn, req):
            fo = s.orders.get(req.orderId)
            self.mark("CANCEL", req.orderId, fo.order.orderType if fo else "?")
            return cancel(s, conn, req)

        def listed(s, conn, req):
            out = listing(s, conn, req)
            self.mark("LISTED", None, sorted(fo.order_id for fo in s.orders.values()
                                             if fo.working))
            return out

        def status(fo, value):
            set_status(fo, value)
            self.mark("STATUS", fo.order_id, value)

        fill = tws.fill

        def filled(order_id, qty=1, price=None):
            self.mark("FILL", order_id, f"{Decimal(str(qty)):f}")
            return fill(order_id, qty, price)

        on["PLACE_ORDER"], on["CANCEL_ORDER"], on["REQ_ALL_OPEN_ORDERS"] = placed, cancelled, listed
        tws._set, tws.fill = status, filled

    def mark(self, kind: str, order_id, what) -> None:
        self.rows.append({"kind": kind, "order": order_id, "what": what,
                          "mono": time.monotonic(), "clock": self.run.clock()})

    def sequence(self) -> list[str]:
        """Placements, cancels and status changes, in order (the listings left out)."""
        return [f"{r['kind']} {r['order']} {r['what']}" for r in self.rows if r["kind"] != "LISTED"]

    def lacked_stop(self, original: int) -> dict:
        rows = self.rows
        end = next((r for r in rows if r["kind"] == "STATUS" and r["order"] == original
                    and r["what"] in ("Cancelled", "Filled")), None)
        if end is None:
            return {"original_stop": "never left the broker", "from_broker_cancel_s": 0.0,
                    "from_last_listing_s": 0.0}
        if end["what"] == "Filled":
            return {"original_stop": "filled: the shares it protected were sold"}
        i = rows.index(end)
        last = next((r for r in reversed(rows[:i]) if r["kind"] == "LISTED"
                     and original in r["what"]), None)
        new = next((r for r in rows[i:] if r["kind"] == "PLACE" and r["what"].startswith(
            "SELL STP") and "parent" not in r["what"] and "amendment" not in r["what"]), None)
        if new is None:
            return {"original_stop": "cancelled", "restored_stop": None}
        j = rows.index(new)
        seen = next((r for r in rows[j:] if r["kind"] == "LISTED" and new["order"] in r["what"]),
                    None)
        if seen is None:
            return {"original_stop": "cancelled", "restored_stop": new["order"],
                    "restored_listed": False}

        def gap(a, b) -> dict:
            return {"session_clock_s": round((b["clock"] - a["clock"]).total_seconds(), 3),
                    "monotonic_s": round(b["mono"] - a["mono"], 3)}

        return {"original_stop": "cancelled", "restored_stop": new["order"],
                "restored_listed": True, "from_broker_cancel": gap(end, seen),
                "from_last_listing": gap(last, seen) if last else None}


def _fills_first(run, order_id: int) -> list:
    """The order fills at the broker just before its cancel arrives."""
    cancel, fired = run.tws.on["CANCEL_ORDER"], []

    def handler(s, conn, req):
        if req.orderId == order_id and not fired:
            fired.append(order_id)
            fo = s.orders[order_id]
            s.fill(order_id, fo.order.totalQuantity,
                   fo.order.auxPrice if fo.order.orderType == "STP" else fo.order.lmtPrice)
        return cancel(s, conn, req)

    run.tws.on["CANCEL_ORDER"] = handler
    return fired


def rehearse(root: Path, case: str, timings: str) -> dict:
    with H.PortfolioRun(root, product_timings=timings == "product") as run:
        ref, other = held(run, "target", second=True)
        mine = protective(run, ref)
        stop = next(p for p in mine if p[0] == "STP")
        target = next(p for p in mine if p[0] == "LMT")
        other_before = protective(run, other)
        before = {"broker": run.broker_position(), "idea": idea_of(run, ref)[0],
                  "other_idea": idea_of(run, other)[0]}
        line = Timeline(run)
        product = timings == "product"
        bad = sale = None
        fired: list = []
        # what "bad" is: with the product's timings a stale quote (no last, so the read waits its
        # whole eight-second window); with the tests' one-second window, a quote that is not live
        kind = ("as usual (not made bad in this rehearsal)" if "stale" not in case
                and "not live" not in case
                else "not live (delayed data)" if "not live" in case or not product
                else "stale (each side older than the limit at its observation)")
        if case == "stale before the cancels":
            bad = BadQuotes(run, product=product)
            bad.after_first_read()
        elif case in ("stale after the cancels", "not live between the two cancels",
                      "stale between the two cancels"):
            bad = BadQuotes(run, product=product and "stale" in case)
            on_id = stop[3] if case == "stale after the cancels" else target[3]
            cancel = run.session.cancel

            def then_bad(order_id, *a, **k):
                if order_id == on_id:
                    bad.on = True
                return cancel(order_id, *a, **k)
            run.session.cancel = then_bad
        elif case == "partial fill":
            sale = RestingSale(run)
        elif case == "the target fills during its cancel":
            fired = _fills_first(run, target[3])
        elif case == "the stop fills during its cancel":
            fired = _fills_first(run, stop[3])
        d = close_cycle(run, timings)
        if case == "partial fill":
            run.tws.fill(sale.order_id, before["idea"] // 2, run.tws.bid)
        if bad is not None:
            bad.off()
        run.cycles(4)
        after = {"broker": run.broker_position(), "idea": idea_of(run, ref)[0],
                 "other_idea": idea_of(run, other)[0]}
        restored = [p for p in protective(run, ref) if p[0] == "STP"]
        checks = {
            "the other idea untouched": protective(run, other) == other_before,
            "never more sold than held": run.broker_position() == after["idea"]
            + after["other_idea"],
            "at most one sale": len(sells(run)) <= 1,
            "every share held has exactly one stop for it": after["idea"] == 0 or (
                len(restored) == 1 and restored[0][1] == after["idea"]),
            "no target placed again": not [p for p in protective(run, ref) if p[0] == "LMT"
                                           and p[3] != target[3]],
            "no halt left": run.broker.exposure_halt is None,
        }
        if case == "stale before the cancels":
            checks["nothing cancelled"] = not [r for r in line.rows if r["kind"] == "CANCEL"]
        if "fills during" in case:
            checks["the fill came before the cancel"] = bool(fired)
            checks["the idea is flat"] = after["idea"] == 0
        lacked = line.lacked_stop(stop[3])
        if after["idea"] == 0:  # every share was sold while protected: nothing was left to cover
            lacked = {**lacked, "shares_left": 0,
                      "note": "the idea was flat: its shares were sold while its stop still "
                              "worked or by the stop itself; none lacked a stop"}
        return {"case": case, "timings": timings, "quote": kind, "decision": d["status"],
                "reasons": d["reasons"][-3:], "before": before, "after": after,
                "sequence": line.sequence(), "lacked_stop": lacked,
                "checks": checks, "ok": all(checks.values())}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--timings", choices=("product", "tests", "both"), default="both")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    kinds = ("tests", "product") if args.timings == "both" else (args.timings,)
    ok = True
    for timings in kinds:
        for case in CASES:
            if case in PRODUCT_ONLY and timings != "product":
                continue
            for n in range(args.runs):
                load = os.getloadavg()
                r = rehearse(out / f"{timings}-{CASES.index(case)}-{n}", case, timings)
                r["run"], r["load_before"] = n, [round(x, 2) for x in load]
                ok &= r["ok"]
                print(json.dumps(r, default=str), flush=True)
    print(f"REHEARSALS {'ALL OK' if ok else 'NOT ALL OK'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
