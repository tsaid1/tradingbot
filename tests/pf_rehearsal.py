"""OFFLINE REHEARSAL of the paper PORTFOLIO session's first route (``paper-portfolio-1``, phase 1: TLT
shares with a stop held at the broker; DECIDED 80; nothing here is authorized to run against a broker).
Invented posts, invented quotes, a FAKE SDK session and a fake balance of one million: no socket is
opened, no private file is read, no real post is read. It needs the real ``ibapi`` and runs in a
sandbox that denies all network (sockets are patched to raise as well).

    PYTHONPATH=src python tests/pf_rehearsal.py OUT_DIR [--json FILE]

The runtime, built by its own assembly in mode "paper" (``runtime.app.build_service``;
``tests/pf_harness.py``), runs its normal cycle on invented posts appended to its replay file: the
shipped interpreter, the mapping policy (the committed portfolio mapping), the sizer (the broker's
own balance), the gateway, the execution core, the portfolio binding on an order session
(``OfflineTestSession``: the production ``PaperOrderSession`` with the local profile check stubbed)
over the scripted fake TWS (``tests/_ibkr_fake_tws_orders.py``). The steps: idea A opened with
several shares sized from the balance; its stop amended at the broker; an addition; a reduction;
the publisher's late close of A (blocked, A kept and protected at the broker); idea B opened in the
same contract while A is held (two ideas at once); a restart of the process and a reconnect of the
session while both are held; B's stop amended after both; A's stop fires at the broker; the
publisher closes B (its target cancelled first); flat and reconciled; the campaign journal
continuous across the restart and the reconnect; the round-trip count. It prints CODES, COUNTS and
FRAMES (sides, quantities, types, time in force, references), NEVER A LEVEL, a balance or an
account; and the first step that did not do as expected, by its code.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pf_harness as H


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Rehearsal:
    steps: list[Step] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    frames: list[dict] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    sized: list[dict] = field(default_factory=list)
    journal: dict = field(default_factory=dict)
    count: dict = field(default_factory=dict)
    final: dict = field(default_factory=dict)

    @property
    def stopped_at(self) -> Step | None:
        return next((s for s in self.steps if not s.ok), None)


def frames(tws) -> list[dict]:
    """Every PLACE_ORDER and CANCEL_ORDER frame that reached the fake session, in order (no
    price: sides, quantities, types, time in force, parents, references, groups)."""
    out, seen = [], set()
    for name, req in tws.requests:
        if name == "PLACE_ORDER":
            o = req.order
            ref = o.orderRef.split(":", 1)[-1]
            out.append({"frame": "AMEND" if req.orderId in seen else "PLACE",
                        "order_id": req.orderId, "action": o.action,
                        "quantity": int(float(o.totalQuantity)), "type": o.orderType,
                        "tif": o.tif, "parent_id": o.parentId,
                        "transmit": o.transmit if o.HasField("transmit") else None,
                        "role": ref.rsplit(".", 1)[-1] if "." in ref else "ENTRY/EXIT",
                        "group": bool(o.ocaGroup)})
            seen.add(req.orderId)
        elif name == "CANCEL_ORDER":
            out.append({"frame": "CANCEL", "order_id": req.orderId})
    return out


def render_frame(n: int, f: dict) -> str:
    if f["frame"] == "CANCEL":
        return f"FRAME {n}: CANCEL_ORDER id {f['order_id']}"
    return (f"FRAME {n}: {f['frame']} id {f['order_id']} {f['action']} {f['quantity']} shares "
            f"{f['type']} {f['tif']} parent {f['parent_id']} transmit {f['transmit']} "
            f"role {f['role']}" + (" in a one-cancels-all group" if f["group"] else ""))


def rehearse(out_dir: str | Path) -> Rehearsal:
    r = Rehearsal()
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)

    def expect(name: str, ok: bool, detail: str = "") -> bool:
        r.steps.append(Step(name, bool(ok), detail))
        return bool(ok)

    with H.PortfolioRun(root / "run") as run:
        def decision() -> dict:
            d = run.last_decision()
            r.decisions.append(d)
            return d

        def state(label: str) -> None:
            ideas = {k[-6:]: f"{q} held, protection {p}" for k, (q, _, p) in run.ideas().items()}
            r.lines.append(f"  [{label}] ideas: {ideas}; broker holds {run.broker_position()}; "
                           f"working: {[(w[0].rsplit('.', 1)[-1] if '.' in w[0] else 'entry', w[1], w[2], w[3], w[4]) for w in run.working()]}; "
                           f"open exceptions: {run.open_exceptions() or 'none'}")

        def step(text: str, *, age: float = 0.0, cycles: int = 2) -> dict:
            run.post(text, age=age)
            run.cycles(cycles)
            d = decision()
            r.lines.append(f"  POST -> {d['action']} {d['status']} {d['reasons']}")
            return d

        run.cycle()
        jl = run.journal_lines()
        if not expect("the contract confirmed at the broker and recorded in the campaign journal",
                      [x["type"] for x in jl] == ["header", "contract", "start"],
                      f"journal record types {[x['type'] for x in jl]}"):
            return r
        expect("the experiment named by the order config is the portfolio's",
               run.broker.experiment.name == H.EXPERIMENT and run.build_checks == [H.EXPERIMENT])

        d = step(H.OPEN_A)
        ref_a = d["order_ref"]
        a_units = run.ideas()[next(iter(run.ideas()))][0]
        if not expect("idea A opened, several shares sized from the broker's balance",
                      d["status"] == "EXECUTED" and "PROTECTION_CONFIRMED" in d["reasons"]
                      and a_units > 1 and run.broker_position() == a_units, str(d)):
            return r
        state("A opened")
        d = step(H.RAISE_A)
        expect("A's stop amended at the broker", d["status"] == "EXECUTED"
               and "BROKER_APPLIED" in d["reasons"], str(d))
        d = step(H.ADD_A)
        added = run.ideas()[next(iter(run.ideas()))][0] - a_units
        expect("an addition to A, sized from the balance", d["status"] == "EXECUTED"
               and added > 0 and "PROTECTION_CONFIRMED" in d["reasons"], str(d))
        state("A added to")
        held = run.broker_position()
        d = step(H.REDUCE_A, cycles=3)
        expect("a reduction of A", d["status"] == "EXECUTED"
               and run.broker_position() == held // 2, str(d))
        state("A reduced")
        run.cycles(20)  # time passes; the publisher's close of A then arrives late
        d = step(H.CLOSE, age=100)
        expect("the publisher's LATE close of A is blocked; A stays held, protected at the broker",
               d["status"] == "BLOCK" and "SOURCE_STALE_OR_FUTURE" in d["reasons"]
               and run.broker_position() == held // 2, str(d))
        d = step(H.OPEN_B)
        ideas = run.ideas()
        expect("idea B opened in the same contract while A is held: two ideas at once",
               d["status"] == "EXECUTED" and len([1 for q, _, _ in ideas.values() if q > 0]) == 2
               and all(p == "CONFIRMED" for q, _, p in ideas.values() if q > 0), str(ideas))
        ref_b = d["order_ref"]
        state("A and B held")
        n_frames = len(run.tws.placed())
        run.restart()
        run.cycles(2)
        expect("a restart while both are held: nothing sent, both protected",
               len(run.tws.placed()) == n_frames and all(
                   p == "CONFIRMED" for q, _, p in run.ideas().values() if q > 0),
               str(run.ideas()))
        run.drop()
        run.cycles(4)
        events = [e["event"] for e in run.service.store.events()]
        expect("a reconnect of the session while both are held: protection confirmed again",
               run.broker.reconnects == 1 and "BROKER_RECONNECTED" in events
               and all(p == "CONFIRMED" for q, _, p in run.ideas().values() if q > 0),
               f"reconnects {run.broker.reconnects}; {run.ideas()}")
        state("after the restart and the reconnect")
        d = step(H.RAISE_B)
        expect("B's stop amended at the broker after the restart and the reconnect",
               d["status"] == "EXECUTED" and "BROKER_APPLIED" in d["reasons"], str(d))
        stop_a = run.stop_order(ref_a)
        run.tws.fill(stop_a.order_id, stop_a.order.totalQuantity, stop_a.order.auxPrice)
        run.cycles(3)
        ideas = run.ideas()
        expect("A's stop fires at the broker: A flat, B still held and protected",
               ideas[f"{_source(run, ref_a)}"][0] == 0
               and ideas[f"{_source(run, ref_b)}"][2] == "CONFIRMED", str(ideas))
        state("A stopped out")
        before = len(frames(run.tws))
        d = step(H.CLOSE, cycles=3)
        close_frames = frames(run.tws)[before:]
        cancels = [f["order_id"] for f in close_frames if f["frame"] == "CANCEL"]
        roles = {f["order_id"]: f["role"] for f in frames(run.tws) if f["frame"] == "PLACE"}
        expect("the publisher closes B: its target cancelled first, then its stop, then sold",
               d["status"] == "EXECUTED" and [roles.get(c) for c in cancels][:2] == ["TGT", "STP"],
               f"{d}; cancels {[roles.get(c) for c in cancels]}")
        state("B closed")
        rec = run.service.coordinator.reconcile(run.clock())
        r.final = {"ledger": sum(run.ledger().values()), "broker": run.broker_position(),
                   "working": len(run.working()), "reconciliation_clean": rec.clean,
                   "open_exceptions": run.open_exceptions()}
        expect("flat and reconciled: ledger 0, broker 0, no working order, clean, no exception",
               r.final == {"ledger": 0, "broker": 0, "working": 0, "reconciliation_clean": True,
                           "open_exceptions": []}, str(r.final))
        failed = sorted({e.event for e in run.service.coordinator.store.journal()
                         if e.event.endswith("_FAILED")} - {"SYNC_FAILED"})  # SYNC: the drop
        expect("nothing refused along the way (no protective cancel or amendment failed)",
               failed == [], str(failed))
        r.frames = frames(run.tws)
        r.sized = [{k: v for k, v in e["detail"].items() if k in ("units", "binding", "action")}
                   for e in run.service.store.events() if e["event"] == "PAPER_PORTFOLIO_SIZED"]
        jl = run.journal_lines()
        kinds = [x["type"] for x in jl]
        r.journal = {"lines": len(jl), "header": kinds.count("header"),
                     "contract": kinds.count("contract"), "submission": kinds.count("submission"),
                     "fill": kinds.count("fill"), "start": kinds.count("start"),
                     "submissions_used": run.session.submissions_used}
        placed = sum(1 for f in r.frames if f["frame"] in ("PLACE", "AMEND"))
        expect("the campaign journal continuous across the restart and the reconnect: one header, "
               "one contract, every frame journaled, every fill, one start per session",
               r.journal["header"] == 1 and r.journal["contract"] == 1
               and r.journal["submission"] == placed == r.journal["submissions_used"]
               and r.journal["start"] == 3 and _chain_ok(jl), str(r.journal))
    from tradingbot.runtime.portfolio import count_round_trips
    r.count = count_round_trips(root / "run" / "state")
    expect("the round-trip count: two completed, with every one of the owner's four kinds",
           r.count["completed"] == 2 and all(
               sum(row[k] for row in r.count["per_family"].values()) >= 1
               for k in ("overlapping", "reduction", "amendment", "reconnect")), str(r.count))
    return r


def _source(run, ref: str) -> str:
    """The idea id of the entry with the core's reference ``ref``."""
    return run.service.coordinator.store.intent(ref).idea_id


def _chain_ok(lines: list[dict]) -> bool:
    import hashlib
    prev = "0" * 64
    for n, rec in enumerate(lines):
        body = {k: v for k, v in rec.items() if k != "hash"}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"))
                                .encode()).hexdigest()
        if rec.get("seq") != n or rec.get("prev") != prev or rec.get("hash") != digest:
            return False
        prev = rec["hash"]
    return True


def render(r: Rehearsal) -> str:
    from tradingbot.runtime.portfolio import render_count
    # a document rule: never a market's name beside two or more numbers in one sentence, so the
    # route is named once, alone, and every frame says "shares"
    lines = ["OFFLINE REHEARSAL of the paper portfolio session's first route, on the fake SDK session.",
             "The route: the TLT shares, a stop held at the broker."]
    for s in r.steps:
        lines.append(f"  [{'ok' if s.ok else 'STOPPED'}] {s.name}"
                     + ("" if s.ok else f": {s.detail}"))
    lines += r.lines
    for z in r.sized:
        lines.append(f"  sized: {z['action']} {z['units']} units (the binding bound: "
                     f"{z['binding']})")
    for n, f in enumerate(r.frames, 1):
        lines.append("  " + render_frame(n, f))
    if r.journal:
        lines.append(f"  campaign journal: {r.journal}")
    if r.final:
        lines.append(f"  final: {r.final}")
    if r.count:
        lines.append("  ROUND-TRIP COUNT:")
        lines += ["  " + x for x in render_count(r.count).splitlines()]
    stop = r.stopped_at
    lines.append("RESULT: " + ("IT WORKS: the first route rehearsed end to end on the fake session"
                               if stop is None else f"STOPPED at '{stop.name}': {stop.detail}"))
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    r = rehearse(argv[1])
    if "--json" in argv:
        Path(argv[argv.index("--json") + 1]).write_text(json.dumps({
            "steps": [s.__dict__ for s in r.steps], "frames": r.frames, "sized": r.sized,
            "decisions": r.decisions, "journal": r.journal, "final": r.final, "count": r.count},
            indent=1, default=str), encoding="utf-8")
    sys.stdout.write(render(r))
    return 0 if r.stopped_at is None else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
