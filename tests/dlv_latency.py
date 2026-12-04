"""THE LATENCY CHAIN of the delivery path (C8; the review of 1a02580, section 6), offline: nothing
here is authorized to run against a broker or against the real delivery. Invented posts, a
stand-in of the collector's poll loop, the FAKE SDK session; no socket, no private folder.

    PYTHONPATH=src python tests/dlv_latency.py OUT_DIR [--collector-cadence S] \
        [--runtime-cadence S] [--posts N] [--spacing S] [--seed N] [--product-timings] [--json F]

THE CHAIN, in real time (the wall clock runs through every step; nothing is pinned):

1. the publisher posts at a moment drawn at random (seeded) inside each ``--spacing`` slot, so
   its phase against the collector's polls is random;
2. the collector polls at its configured cadence (``--collector-cadence``) and writes each post
   published since its last poll to its delivery file, in its own line shape
   (``tests/dlv_handoff.py``), its poll time the receipt; between polls it sleeps the cadence, as
   its own loop does (``collect.run``: poll, then ``sleep(delay)``). A STAND-IN of that loop: the
   collector's fake transport serves posts by request count, not by time, so it cannot place a
   publication between two polls. X's own delay before a post appears to a reader is not here;
3. the paper runtime (mode "paper", ``paper-runtime-1``, its own assembly through
   ``tests/r2p_harness.py``, the fake SDK session) runs its REAL service loop,
   ``RuntimeService.run_forever`` with ``time.sleep``, at ``--runtime-cadence`` (the product's
   ``[service] cadence_seconds``, 5 s by default): each cycle, then the paper wait between cycles;
4. each post is decided: the first an opening of the one share, every later one a reduction of
   half of it (one share cannot be halved: the gateway decides and holds it, nothing is sent).

Measured per post (ids, times and counts only; never a post's text): publication P; written by
the collector W (its receipt time); read by the runtime R (the decision's clock, its signal row's
``decision_now``); decided D (``decided_at``); for the opening, its first order sent S (the
execution journal's SUBMIT). The age the 90-second rule judges is R - P (the gateway reads the
post's age at the decision's clock); D - P is also printed against 90 s. Exit 0 and ``RESULT:
THE LATENCY CHAIN`` when every post was decided exactly once, none was refused as stale, and every
age is under 90 s; otherwise ``FIRST FAILING POST``.

THE TESTS' TIMINGS (``tests/test_dlv_latency.py``): short cadences, a few posts, the session's
test timings. THE REAL CADENCE (the collector's configured 30 s or 15 s, the runtime's 5 s, the
product's session timings, ``--product-timings``) runs for many minutes and loads the machine:
only on the lead's word.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

RULE_SECONDS = 90.0  # the gateway's max_signal_age_seconds in the paper experiment's policy
REDUCE_TEXT = "Selling half of our $SPX long here."  # INVENTED (as tests/dlv_proof.py)


def _uptime() -> str:
    try:
        return subprocess.run(["uptime"], capture_output=True, text=True,
                              check=False).stdout.strip()
    except OSError:
        return "(uptime unavailable)"


def _t(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class Collector(threading.Thread):
    """The stand-in of the collector's poll loop: poll, write what was published since, sleep."""

    def __init__(self, handoff, clock, cadence: float, plan: list[tuple[datetime, str]]):
        super().__init__(name="collector-stand-in", daemon=True)
        self.handoff, self.clock, self.cadence = handoff, clock, cadence
        self.plan = plan  # (publication, text) in order
        self.written: list[dict] = []
        self.polls = 0
        self.halt = threading.Event()
        self.error: BaseException | None = None

    def run(self) -> None:
        from dlv_handoff import event_line, iso, post_line, snowflake

        try:
            self.handoff.append(event_line(
                "START", at=iso(self.clock()), cadence_regular_seconds=self.cadence,
                cadence_outside_seconds=self.cadence, test=True))
            while not self.halt.is_set():
                now = self.clock()
                self.polls += 1
                for n, (published, text) in enumerate(self.plan, 1):
                    if n <= len(self.written) or published > now:
                        continue
                    line = post_line(snowflake(published, n), published, now, text=text)
                    self.handoff.append(line)
                    self.written.append({"n": n, "post_id": line["post_id"],
                                         "published": published, "written": now})
                if len(self.written) == len(self.plan):
                    break
                self.halt.wait(self.cadence)
            self.handoff.append(event_line("STOP", at=iso(self.clock()), code="MAX_POLLS"))
        except BaseException as exc:  # noqa: BLE001 - reported by the main thread
            self.error = exc


def run_chain(out: Path, *, collector_cadence: float, runtime_cadence: float, posts: int,
              spacing: float, seed: int, product_timings: bool, say=print) -> dict:
    from dlv_handoff import Handoff, event_line
    from r2p_harness import ENTRY_TEXT, PaperRun

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    handoff = Handoff(out / "collector")
    handoff.append(event_line("START_POINT", at="-", mode="WINDOW_START", since_id_set=False))
    evidence: dict = {"collector_cadence": collector_cadence, "runtime_cadence": runtime_cadence,
                      "posts": posts, "spacing": spacing, "seed": seed,
                      "product_timings": product_timings, "uptime_before": _uptime()}
    say(f"THE LATENCY CHAIN: collector cadence {collector_cadence:g} s (a stand-in of its poll "
        f"loop), runtime cadence {runtime_cadence:g} s (RuntimeService.run_forever, real "
        f"sleeps), {posts} posts, one per {spacing:g} s slot at a random phase (seed {seed}), "
        f"session timings {'the product' if product_timings else 'the tests'}'s; "
        f"{evidence['uptime_before']}")
    # The stand-in writes invented posts as the collector's test mode does (its START says test):
    # the session is a rehearsal (N3; otherwise the source stops at the first of them).
    with PaperRun(out / "runtime", source={**handoff.source_table(), "rehearsal": True},
                  pin_decisions=False, product_timings=product_timings) as run:
        run.config.service.cadence_seconds = runtime_cadence  # the loop's own cadence
        if product_timings:  # the index prints every second, as the connection's proofs
            from _ibkr_fake_tws_spx import ticker
            run.tws.index_ticker = ticker(run.tws, every=1.0, step=0.0,
                                          seconds=posts * spacing + 300.0)
        run.cycle()  # the first start: nothing yet
        rng = random.Random(seed)
        begin = run.clock() + timedelta(seconds=1)
        plan = [(begin + timedelta(seconds=i * spacing + rng.uniform(0, spacing / 2)),
                 ENTRY_TEXT if i == 0 else REDUCE_TEXT) for i in range(posts)]
        collector = Collector(handoff, run.clock, collector_cadence, plan)
        store = run.service.store
        deadline = time.monotonic() + posts * spacing + 3 * collector_cadence \
            + 10 * runtime_cadence + 60.0
        decided: dict[str, list[dict]] = {}

        def done() -> bool:
            for s in store.signals():
                decided.setdefault(s["post_id"], [])
                if s["seq"] not in {x["seq"] for x in decided[s["post_id"]]}:
                    decided[s["post_id"]].append(s)
            return (len(collector.written) == posts
                    and all(decided.get(w["post_id"]) for w in collector.written)) \
                or time.monotonic() > deadline or collector.error is not None

        # N8 (the review of d68dd24): every delay the real loop computes between its cycles, so
        # the evidence shows the cadence override took effect (not only an upper bound on cycles)
        delays: list[float] = []
        computed = run.service.next_delay
        run.service.next_delay = lambda: delays.append(computed()) or delays[-1]
        collector.start()
        cycles, started = run.service.cycles, time.monotonic()
        try:
            run.service.run_forever(stop=done, sleep=time.sleep)
        finally:
            evidence["cycles"] = run.service.cycles - cycles
            evidence["loop_seconds"] = time.monotonic() - started
            evidence["loop_delays_s"] = {"count": len(delays), "min": min(delays, default=None),
                                         "max": max(delays, default=None)}
            collector.halt.set()
            collector.join(timeout=10)
            ticking = getattr(run.tws, "index_ticker", None)
            if ticking is not None:
                run.tws.ticking = False
                ticking.join(timeout=5)
        if collector.error is not None:
            raise collector.error
        submits = {}
        for e in run.service.coordinator.store.journal():
            if e.event == "SUBMIT" and e.order_ref and e.order_ref not in submits:
                submits[e.order_ref] = e.at
        actions = {s["seq"]: store.signal_actions(s["seq"]) for sigs in decided.values()
                   for s in sigs}
        rows = measure(collector.written, decided, actions, submits)
        evidence["rows"] = rows
        evidence["polls"] = collector.polls
    evidence["uptime_after"] = _uptime()
    for x in rows:
        say(f"  POST {x['n']} {x['post_id']}: collector wait {x['collector_wait_s']:.3f} s, "
            f"runtime wait {_fmt(x['runtime_wait_s'])} s, decision {_fmt(x['decision_work_s'])} "
            f"s; AGE AT THE DECISION {_fmt(x['age_at_decision_s'])} s (decided at "
            f"{_fmt(x['age_when_decided_s'])} s) against {RULE_SECONDS:g} s; "
            f"{x['decisions']}" + (f"; first order sent at {x['sent_after_publication_s']:.3f} s"
                                   if x["sent_after_publication_s"] is not None else ""))
    ages = [x["age_when_decided_s"] for x in rows if x["age_when_decided_s"] is not None]
    if ages:
        evidence["max_age_when_decided_s"] = max(ages)
        evidence["slack_s"] = RULE_SECONDS - max(ages)
        say(f"  OLDEST WHEN DECIDED {max(ages):.3f} s: room to the {RULE_SECONDS:g}-second rule "
            f"{RULE_SECONDS - max(ages):.3f} s; collector polls {evidence['polls']}; runtime "
            f"cycles {evidence['cycles']} in {evidence['loop_seconds']:.1f} s; "
            f"{evidence['uptime_after']}")
    evidence["failing"] = first_failing(rows, posts)
    return evidence


def measure(written: list[dict], decided: dict[str, list[dict]],
            actions: dict[int, list[dict]], submits: dict[str, datetime]) -> list[dict]:
    """One row per post the collector wrote: its signal rows, decisions and the chain's times
    (P published, W written, R the decision's clock, D decided, S its first order sent)."""
    rows = []
    for w in written:
        sigs = decided.get(w["post_id"], [])
        sig = sigs[0] if sigs else None
        acts = actions.get(sig["seq"], []) if sig else []
        reasons = {r for a in acts for r in a["reasons"]}
        sent = next((submits[a["order_ref"]] for a in acts if a["order_ref"] in submits), None)
        p, wr = w["published"], w["written"]
        r, d = (_t(sig["decision_now"]), _t(sig["decided_at"])) if sig else (None, None)
        rows.append({
            "n": w["n"], "post_id": w["post_id"], "signals": len(sigs),
            "decisions": [(a["action"], a["status"]) for a in acts
                          if a["action"] not in (None, "NO_TRADE")],
            "stale": "SOURCE_STALE_OR_FUTURE" in reasons,
            "published": p.isoformat(), "collector_wait_s": (wr - p).total_seconds(),
            "runtime_wait_s": (r - wr).total_seconds() if r else None,
            "decision_work_s": (d - r).total_seconds() if d and r else None,
            "age_at_decision_s": (r - p).total_seconds() if r else None,
            "age_when_decided_s": (d - p).total_seconds() if d else None,
            "sent_after_publication_s": (sent - p).total_seconds() if sent else None})
    return rows


def first_failing(rows: list[dict], posts: int) -> str | None:
    """The first post the chain failed, by its reason, or None."""
    for x in rows:
        if x["signals"] == 0:
            return f"post {x['n']}: never decided"
        if x["signals"] > 1:
            return f"post {x['n']}: decided {x['signals']} times"
        if x["stale"]:
            return f"post {x['n']}: refused as stale"
        if x["age_when_decided_s"] >= RULE_SECONDS:
            return f"post {x['n']}: {x['age_when_decided_s']:.3f} s old when decided"
    if len(rows) < posts:
        return f"{posts - len(rows)} posts never written"
    return None


def _fmt(v) -> str:
    return "-" if v is None else f"{v:.3f}"


def _arg(argv: list[str], name: str, default):
    return type(default)(argv[argv.index(name) + 1]) if name in argv else default


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("--"):
        print(__doc__.split("\n\n")[1])
        return 2
    ev = run_chain(Path(argv[0]), collector_cadence=_arg(argv, "--collector-cadence", 1.0),
                   runtime_cadence=_arg(argv, "--runtime-cadence", 0.5),
                   posts=_arg(argv, "--posts", 3), spacing=_arg(argv, "--spacing", 3.0),
                   seed=_arg(argv, "--seed", 7), product_timings="--product-timings" in argv)
    if "--json" in argv:
        Path(argv[argv.index("--json") + 1]).write_text(json.dumps(ev, indent=1, default=str))
    if ev["failing"]:
        print(f"FIRST FAILING POST: {ev['failing']}")
        return 1
    print(f"RESULT: THE LATENCY CHAIN: every post decided once, none refused as stale, the "
          f"oldest {ev['max_age_when_decided_s']:.3f} s old when decided against the "
          f"{RULE_SECONDS:g}-second rule (room {ev['slack_s']:.3f} s)")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.exit(main(sys.argv[1:]))
