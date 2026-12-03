"""paper-portfolio-1, the rehearsal of a sale by hand (PF3 part 2, the lead's item 8), on the fake broker.

    PYTHONPATH=src:tests python tests/pf_hand_rehearsal.py OUT_DIR

Tests' timings, invented data. After every step one row from the fake broker's own record and the
product's: the ledger per idea, the position the campaign journal implies, the broker's position,
each idea's stop and target as the broker holds them, the working sales against the position, the
halts, the open alerts and the operator requests. The main run: two ideas hold the contract; under
the paper HALT a PARTIAL sale by hand of one, its attribution, the HALT removed, the service
stopping between the core's write and the journal's (a restart: the repair); the same request
again; then a FULL sale by hand of the rest; the count. Then the three wrong orders, each a short
run. ``tests/test_pf_manual_sale_rehearsal.py`` runs it and checks every row.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pf_hand as K
import pf_harness as H
from test_pf_refused_close import alerts, two_ideas

from tradingbot.runtime import paper as P
from tradingbot.runtime import portfolio as RP

SOLD = 600


class Crash(BaseException):
    """The process stops here (a kill): nothing after it runs."""


def _row(run, label: str, refs: dict) -> dict:
    r = K.row(run, label, refs)
    open_ = alerts(run)
    r["alerts"] = sorted(k for k in open_ if k in (RP.HAND_ALERT, RP.SELLS_ALERT,
                                                   RP.EXPOSURE_ALERT, RP.TARGET_ALERT))
    try:
        r["requests"] = [q["status"] or "PENDING" for q in K.requests(run)]
    except Exception:  # noqa: BLE001 - no queue yet
        r["requests"] = []
    r["journal_allocations"] = len([x for x in run.journal_lines() if x["type"] == "allocation"])
    return r


def main_run(root: Path) -> tuple[list[dict], str]:
    rows: list[dict] = []
    with H.PortfolioRun(root / "main") as run:
        ref_a, ref_b = two_ideas(run)
        refs = {"A": ref_a, "B": ref_b}
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        rows.append(_row(run, "two ideas hold the contract", refs))
        K.halt_on(run)
        run.cycles(1)
        rows.append(_row(run, "1. he sets the paper HALT (one cycle)", refs))
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        rows.append(_row(run, f"2. he reduces B's stop and target by {SOLD} in TWS", refs))
        ex1 = K.by_hand(run, SOLD)
        rows.append(_row(run, f"3. he sells {SOLD} of B by hand", refs))
        K.queue_attribution(run, idea_b, {ex1: SOLD})
        run.cycles(1)
        rows.append(_row(run, "4. he queues the attribution (a halted cycle)", refs))
        K.halt_off_and_start(run)
        real = P.operator_requests_applied

        def die(service, results):
            raise Crash

        P.operator_requests_applied = die
        try:
            run.cycle()
        except Crash:
            pass
        finally:
            P.operator_requests_applied = real
        rows.append(_row(run, "5. HALT removed; the first cycle stops after the core's write", refs))
        run.restart()
        run.cycles(1)
        rows.append(_row(run, "   restart: the journal's record written (a repair)", refs))
        run.cycles(1)
        rows.append(_row(run, "   one cycle later", refs))
        K.queue_attribution(run, idea_b, {ex1: SOLD})
        run.cycles(1)
        rows.append(_row(run, "6. the same request again", refs))
        # the full sale of B's rest
        K.halt_on(run)
        run.cycles(1)
        rows.append(_row(run, "7. full sale: he sets the HALT", refs))
        b = K.orders_of(run, ref_b)
        for oid in (b["TGT"], b["STP"]):
            if run.tws.orders[oid].working:
                K.cancel_in_tws(run, oid)
        rows.append(_row(run, "   he cancels B's target and stop in TWS", refs))
        rest = int(run.service.coordinator.store.position(idea_b).quantity)
        ex2 = K.by_hand(run, rest)
        rows.append(_row(run, f"   he sells B's rest ({rest}) by hand", refs))
        K.queue_attribution(run, idea_b, {ex2: rest})
        K.halt_off_and_start(run)
        run.cycles(1)
        rows.append(_row(run, "   attribution queued; HALT removed; the first cycle", refs))
        run.cycles(2)
        rows.append(_row(run, "   two cycles later", refs))
        count = RP.render_count(RP.count_round_trips(run.root / "state"))
    return rows, count


def wrong_orders(root: Path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    # (a) he sells before reducing the stop and the target (no HALT; a cycle runs)
    with H.PortfolioRun(root / "a") as run:
        ref_a, ref_b = two_ideas(run)
        refs = {"A": ref_a, "B": ref_b}
        K.by_hand(run, SOLD)
        run.cycles(1)
        out["sells before reducing"] = [_row(run, f"sold {SOLD} of B first; a cycle", refs)]
    # (b) under the HALT he reduces the stop and forgets the target
    with H.PortfolioRun(root / "b") as run:
        ref_a, ref_b = two_ideas(run)
        refs = {"A": ref_a, "B": ref_b}
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        K.halt_on(run)
        run.cycles(1)
        K.amend_in_tws(run, K.orders_of(run, ref_b)["STP"], held_b - SOLD)
        ex = K.by_hand(run, SOLD)
        rows = [_row(run, "HALT; B's stop reduced, its target not; sold", refs)]
        K.queue_attribution(run, idea_b, {ex: SOLD})
        K.halt_off_and_start(run)
        run.cycles(1)
        rows.append(_row(run, "HALT removed: the attribution waits (the target too large)", refs))
        K.amend_in_tws(run, K.orders_of(run, ref_b)["TGT"], held_b - SOLD)
        run.cycles(1)
        rows.append(_row(run, "he reduces the target in TWS; the next cycle applies it", refs))
        out["forgets the target"] = rows
    # (c) no HALT: he reduces both, a cycle runs, he sells
    with H.PortfolioRun(root / "c") as run:
        ref_a, ref_b = two_ideas(run)
        refs = {"A": ref_a, "B": ref_b}
        idea_b = K.idea_id(run, ref_b)
        held_b = int(run.service.coordinator.store.position(idea_b).quantity)
        b = K.orders_of(run, ref_b)
        K.amend_in_tws(run, b["STP"], held_b - SOLD)
        K.amend_in_tws(run, b["TGT"], held_b - SOLD)
        run.cycles(1)
        rows = [_row(run, "no HALT; both reduced; a cycle (the core resizes them back)", refs)]
        K.by_hand(run, SOLD)
        run.cycles(1)
        rows.append(_row(run, f"he sells {SOLD}; a cycle", refs))
        out["reduces and sells with no HALT"] = rows
    return out


def table(rows: list[dict]) -> str:
    head = ("| step | ledger A, B (total) | journal implies | broker | stops A, B | targets A, B | "
            "working sales (excess) | exposure halt | paper HALT | alerts | requests |")
    lines = [head, "|" + "---|" * 11]
    for r in rows:
        lines.append(
            f"| {r['step']} | {r['ledger']['A']}, {r['ledger']['B']} ({r['ledger_total']}) | "
            f"{r['journal_implied']} | {r['broker']} | {r['stops']['A']}, {r['stops']['B']} | "
            f"{r['targets']['A']}, {r['targets']['B']} | {r['working_sells']} ({r['excess']}) | "
            f"{'held' if r['exposure_halt'] else '-'} | {'set' if r['paper_halt'] else '-'} | "
            f"{', '.join(a.split(':', 1)[1] for a in r['alerts']) or '-'} | "
            f"{', '.join(r['requests']) or '-'} |")
    return "\n".join(lines)


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    main_rows, count = main_run(out)
    wrong = wrong_orders(out)
    (out / "rehearsal.json").write_text(json.dumps({"main": main_rows, "count": count,
                                                    "wrong": wrong}, indent=1, default=str))
    print(table(main_rows))
    print()
    print(count)
    for name, rows in wrong.items():
        print()
        print(f"wrong order: {name}")
        print(table(rows))
    print("PF_HAND_REHEARSAL_DONE")
