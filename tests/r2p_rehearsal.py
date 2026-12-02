"""OFFLINE REHEARSAL of the runtime-to-paper connection (DECIDED 72 / 73; nothing here is authorized
to run against a broker). Invented post, invented quotes, a FAKE SDK session: no socket is opened,
no private file is read, no real post is read.

    PYTHONPATH=src python tests/r2p_rehearsal.py OUT_DIR [--json FILE]

ONE invented post that opens a long in the S&P 500 with a reference level, a stop and a target is
appended to a replay file (the product's SOURCE). The runtime, built by its own assembly in mode
"paper" (``runtime.app.build_service``; ``tests/r2p_harness.py``), runs its normal cycle: the
shipped interpreter, the mapping policy (the committed paper mapping of the named experiment), the
gateway, the execution core, and the paper broker binding on an order session
(``OfflineTestSession``: the production ``PaperOrderSession`` with the local profile check stubbed)
over the scripted fake TWS (``tests/_ibkr_fake_tws_spx.py``). It prints what each stage recorded,
the PLACE_ORDER frames that reached the fake session, in order, with the index condition and the
group of each exit, and the protection the execution core confirmed from the broker's echo; or the
first step that stopped the instruction, by its code and the ``file:line`` it came from.
"""
from __future__ import annotations

import json
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from r2p_harness import ENTRY_TEXT, EXPERIMENT, REPO, PaperRun, render_frame


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""
    where: str = ""  # file:line of the refusal inside src/tradingbot, when it was an exception


@dataclass
class Rehearsal:
    steps: list[Step] = field(default_factory=list)
    frames: list[dict] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    journal: list[dict] = field(default_factory=list)
    session: dict = field(default_factory=dict)
    core_view: list[dict] = field(default_factory=list)  # the binding's open orders, as the core
    stages: list[tuple[str, str]] = field(default_factory=list)  # what each stage left behind
    protection: list[str] = field(default_factory=list)

    @property
    def stopped_at(self) -> Step | None:
        return next((s for s in self.steps if not s.ok), None)


def _where(exc: BaseException) -> str:
    """The innermost frame of the traceback inside src/tradingbot (where the refusal was raised)."""
    src = str(REPO / "src" / "tradingbot")
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename.startswith(src)]
    if not frames:
        return ""
    f = frames[-1]
    return f"{Path(f.filename).relative_to(REPO)}:{f.lineno}"


class _Stop(Exception):
    pass


def rehearse(root: str | Path) -> Rehearsal:
    out = Rehearsal()

    def step(name: str, fn):
        try:
            value = fn()
        except BaseException as exc:
            out.steps.append(Step(name, False, f"{type(exc).__name__}: {exc}", _where(exc)))
            raise _Stop() from exc
        out.steps.append(Step(name, True))
        return value

    run = None
    try:
        run = step("1 the runtime's own assembly in mode \"paper\" (app.build_service: the "
                   f"order session for {EXPERIMENT} on the fake TWS, the binding, the service)",
                   lambda: PaperRun(root))
        step("2 first cycle, no post (broker probe, reconciliation)", run.cycle)
        run.advance(1)
        run.post(ENTRY_TEXT)
        report = step("3 the cycle that reads the post (interpreter, mapping, gateway, core, "
                      "binding)", run.cycle)
        out.steps.append(Step("3a cycle report", not report.faults,
                              f"posts {report.posts_processed}, held {report.held_actions}, "
                              f"faults {report.faults}, skipped {report.skipped}"))
        out.frames = run.frames()
        arrived = len(out.frames) == 3
        out.steps.append(Step("4 the entry and its two index-fired exits reached the fake session",
                              arrived, f"{len(out.frames)} PLACE_ORDER frame(s)"))
        if arrived:
            run.advance(5)
            step("5 a later cycle (sync, protection from the broker's echo, reconciliation)",
                 run.cycle)
            out.protection = run.protection()
            out.steps.append(Step("6 the execution core confirmed the protection from the "
                                  "broker's echo", out.protection == ["CONFIRMED"],
                                  f"protection {out.protection}"))
    except _Stop:
        pass
    finally:
        if run is not None:
            try:
                if run.service is not None:
                    _collect(out, run)
            finally:
                run.close()
    return out


def _collect(out: Rehearsal, run: PaperRun) -> None:
    store, service, broker, session = run.service.store, run.service, run.broker, run.session
    out.decisions = run.decisions()
    out.journal = [{"event": e, "order_ref": r} for e, r in run.journal()]
    out.core_view = [{"order_ref": o.order_ref, "side": o.side.value, "type": o.order_type.value,
                      "status": o.status.value,
                      "condition": None if o.condition is None else
                      f"{o.condition.direction.value} {o.condition.trigger_price}"}
                     for o in broker.open_orders()]
    out.session = {"journal": [f"{e['kind']} {e['action']} {e['order_ref']}"
                               for e in session._counter.entries],
                   "submissions_used": session.submissions_used,
                   "order_frames_sent": session.order_frames_sent,
                   "condition_echoes": len(session.condition_echoes),
                   "market_quote_reads": len(session.market_quote_reads)}
    st = out.stages
    for sig in store.signals():
        st.append(("source", (f"replay file post {sig['source_id']} rev {sig['revision']} "
                   f"provenance {sig['provenance']} published {sig['published_at']} decided "
                   f"{sig['decided_at']} (text hash only)")))
    for idea_id, idea in store.load_context().ideas.items():
        st.append(("interpreter", (f"idea {idea_id}: {idea.asset} "
                   f"{getattr(idea.side, 'value', idea.side)} stop {idea.stop_price} target "
                   f"{idea.target_price}")))
    for a in store.signal_actions():
        st.append(("interpreter/mapping", f"action {a['action']} {a['timing']} {a['side']} "
                   f"{a['asset']}: mapping {a['mapping_status']} family {a['mapping_family']} "
                   f"broker symbol {a['broker_symbol']} {a['mapping_reason'] or ''}".rstrip()))
        st.append(("gateway + core outcome", (f"{a['status']} [{', '.join(a['reasons'])}] "
                   f"ref {a['order_ref']}")))
    for i in service.coordinator.store.intents():
        if i.plan:
            plan = json.loads(i.plan)
            st.append(("gateway plan", ", ".join(
                f"{k} {plan[k]}" for k in ("entry_reference", "entry_anchor", "anchor_series",
                                           "anchor_live", "entry_limit", "stop", "target",
                                           "protection_series", "max_stop_distance")
                if plan.get(k) is not None)))
        st.append(("execution core", (f"intent {i.order_ref} "
                   f"{getattr(i.action, 'value', i.action)} {i.state.value}")))
    for q in getattr(broker, "reference_reports", []):
        if q.get("reused"):  # one index read per reference time (correction round 1)
            st.append(("broker binding: index read", (f"the read at {q['read_at']} REUSED for "
                       "the same reference time: no second request")))
            continue
        st.append(("broker binding: index read", (f"SPX last {q['last']} its own time "
                   f"{q['last_time']} (read at {q['read_at']}, age at its observation "
                   f"{q.get('age_at_observation')} s, adapter {q['adapter_label']}, "
                   f"type {q['market_data_type']}, live {q['live']})")))
    inputs = getattr(service, "paper_inputs", None)
    if inputs:
        st.append(("runtime: session inputs (SHA-256)", ", ".join(
            f"{k} {str(v)[:16] if v else v}" for k, v in sorted(inputs.items()))))
    for q in getattr(broker, "quote_reports", []):
        st.append(("broker binding: SPY read", (f"bid {q.get('bid')} ask {q.get('ask')} label "
                   f"{q.get('label')} ages bid {q.get('bid_age_seconds')} s ask "
                   f"{q.get('ask_age_seconds')} s")))
    for q in session.market_quote_reads:
        st.append(("guard: market quote for the MKT exits", (f"bid {q['bid']} ask {q['ask']} "
                   f"live {q['live']} type {q['market_data_type']}")))
    for v in session.market_values:  # the guard's, then its re-check before the frame
        st.append(("guard: value of the MKT exit", (f"order {v['order_id']} valued at "
                   f"{v['valued_at']} {v['price']}: {v['decision']}")))
    for e in session.order_events:
        if e["event"] == "SENT_PLACE":
            st.append(("guard ALLOW -> journal -> wire permit -> frame",
                       f"order {e['order_id']} {e['kind']} transmit {e['transmit']}"))
    for oid in sorted(session.order_ids()):
        problems = broker.echo_problems(oid) if broker._sent(oid) is not None else ()
        if broker._sent(oid) is not None:
            st.append(("broker echo vs sent", f"order {oid}: "
                       + ("identical (side, type, quantity, parent, condition, flags and group "
                          "as sent)" if not problems
                          else "; ".join(problems))))


def render(r: Rehearsal) -> str:
    lines = [("OFFLINE REHEARSAL (invented post, invented quotes, fake SDK session; no broker): "
             f"{EXPERIMENT}, '{ENTRY_TEXT}'")]
    for s in r.steps:
        lines.append(f"  [{'ok' if s.ok else 'STOPPED'}] {s.name}"
                     + (f": {s.detail}" if s.detail else "") + (f" ({s.where})" if s.where else ""))
    for stage, text in r.stages:
        lines.append(f"  STAGE {stage}: {text}")
    for n, f in enumerate(r.frames, 1):
        lines.append("  " + render_frame(n, f))
    if r.session:
        lines.append(f"  session: {r.session}")
    for o in r.core_view:
        lines.append(f"  core's view of the binding's open order: {o['order_ref']} {o['side']} "
                     f"{o['type']} {o['status']} condition {o['condition']}")
    if r.journal:
        lines.append("  core journal: " + ", ".join(f"{e['event']}" + (
            f"({e['order_ref']})" if e["order_ref"] else "") for e in r.journal))
    stop = r.stopped_at
    lines.append("RESULT: " + ("IT WORKS: the entry and its two index-fired exits reached the "
                               "fake session and the core confirmed the protection from the "
                               "broker's echo" if stop is None else
                               f"STOPPED at '{stop.name}': {stop.detail}"
                               + (f" ({stop.where})" if stop.where else "")))
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    r = rehearse(argv[1])
    if "--json" in argv:
        Path(argv[argv.index("--json") + 1]).write_text(
            json.dumps({"steps": [s.__dict__ for s in r.steps], "frames": r.frames,
                        "core_view": r.core_view, "stages": r.stages, "decisions": r.decisions,
                        "journal": r.journal, "session": r.session, "protection": r.protection},
                       indent=1, default=str), encoding="utf-8")
    sys.stdout.write(render(r))
    return 0 if r.stopped_at is None else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
