"""What-if demonstration of the approved S&P 500 setup (owner, 1 December 2026, DECIDED 64 and 66).
SIMULATION ONLY: invented posts, invented levels, simulated quotes, the simulated broker.

    PYTHONPATH=src python tests/index_last_demo.py OUT_DIR [--json FILE]

Every scenario runs the product's own service path in mock mode, unchanged: invented post ->
interpreter -> mapping policy -> gateway -> execution core -> simulated broker -> reconciliation,
each on its own state directory and clock. The mapping is the what-if fixture
``fixtures/what_if/sp500_approved_setup.toml`` (marked ``what_if``: every service refuses it; only this
offline replay on a replay-file source passes ``allow_what_if_mapping=True``). The index is published
as the read-only adapter delivers it: a LAST price with its own update time, never a bid or an ask.
SPY is published with a bid and an ask, each with its own time. A post is appended to the replay
file at the moment it is fed, under its own publication time, and the service decides it at that
cycle (as the follow harness does), so the signal's age at the decision is exact.

It lives under tests/ (``tests/test_index_last_anchor_demo.py`` asserts every scenario) because
neither the service builder nor the scripts ever load a what-if mapping.

The unfilled-remainder scenarios tell the simulated broker, through its own test control
(``script_next_submit(REST)``), to let the opening order rest, so that the product's own cancel can be
seen. They report when the product cancels; they change nothing.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tradingbot.execution.broker import ContractRef, QuoteQuality
from tradingbot.execution.sim_broker import Behaviour, SimBroker
from tradingbot.models import AssetClass
from tradingbot.runtime import mock_multi_asset as M
from tradingbot.runtime.config import parse_config
from tradingbot.runtime.service import RuntimeService
from tradingbot.runtime.sources import ReplayFileSource
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "fixtures" / "what_if" / "sp500_approved_setup.toml"
# An invented index contract (the identifier is not the broker's).
SPX = ContractRef(symbol="SPX", asset_class=AssetClass.INDEX, sec_type="IND", exchange="CBOE",
                  con_id=9501)
DAY = datetime(2026, 12, 16, tzinfo=UTC)  # a Wednesday; New York is UTC-5 in December
CYCLE = 5.0  # the service cadence of the mock values (seconds)


def ny(h: int, m: int, s: float = 0.0) -> datetime:
    """A New York wall-clock time on DAY, in UTC."""
    return DAY + timedelta(hours=h + 5, minutes=m, seconds=s)


OPEN_AT = ny(10, 0)


def at(seconds: float) -> datetime:
    """``seconds`` after OPEN_AT."""
    return OPEN_AT + timedelta(seconds=seconds)


ENTRY = "We are now long $SPX, 5000 now. Stop 4875. Target 5150."
# Explicit entry prices: the fixture holds them (owner, 1 December 2026, DECIDED 69).
EXPLICIT_AT = "We are now long $SPX at 5000. Stop 4875. Target 5150."
EXPLICIT_BELOW = "We are now long $SPX at 4980. Stop 4875. Target 5150."
EXPLICIT_ABOVE = "We are now long $SPX at 5020. Stop 4875. Target 5150."
EXPLICIT_AND_LEVEL = "We are now long $SPX at 4980, 5000 now. Stop 4875. Target 5150."
EXPLICIT_ADD = "Adding to our $SPX long at 5000."
# The service-wide policy of the follow harness: the product's mock values with a 5 s quote age.
POLICY = {**M.POLICY, "max_quote_age_seconds": 5}


def fixture_text(measure: str | None = "LIVE_REFERENCE", *, hold: bool = True) -> str:
    """The fixture, or the same fixture with the stop measured from the stated level
    (``"STATED_LEVEL"``) or with no measure key at all (``None``: today's behaviour), and with or
    without its explicit-entry hold (``hold=False``: the product without the key)."""
    text = FIXTURE.read_text(encoding="utf-8")
    line = 'max_stop_distance_from = "LIVE_REFERENCE"\n'
    held = 'explicit_entries = "HOLD"\n'
    assert line in text and held in text
    text = text.replace(line, f'max_stop_distance_from = "{measure}"\n' if measure else "")
    return text if hold else text.replace(held, "")


@dataclass(frozen=True)
class Market:
    """One simulated market state, re-published at every cycle: the index's last with its age by
    its own update time, and SPY's bid and ask with each side's age (seconds)."""
    spx_last: str | None = "5000.00"
    spx_age: float = 1.0
    spx_quality: QuoteQuality = QuoteQuality.LIVE
    spy_bid: str = "499.99"
    spy_ask: str = "500.01"
    bid_age: float = 1.0
    ask_age: float = 1.0


class _RestingEntries(SimBroker):
    """The strict SimBroker, unchanged, with one thing scripted through its own test control: an
    opening (not reduce-only) order rests instead of filling at once."""

    def submit(self, order, children=()):
        if not order.reduce_only:
            self.script_next_submit(Behaviour.REST)
        return super().submit(order, children)


class DemoRun:
    """One scenario: its own state directory, clock, simulated broker and service."""

    def __init__(self, folder: Path, *, start: datetime, mapping_text: str | None = None,
                 rest_entries: bool = False):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.posts_file = self.folder / "posts.jsonl"
        self.posts_file.write_text("", encoding="utf-8")
        mapping_file = self.folder / "instrument_mapping.toml"
        mapping_file.write_text(mapping_text or fixture_text(), encoding="utf-8")
        raw = {"mode": "mock",
               "paths": {"state_dir": str(self.folder / "state"),
                         "halt_file": str(self.folder / "HALT"),
                         "mapping_file": str(mapping_file)},
               "source": {"kind": "replay", "file": str(self.posts_file)},
               "service": dict(M.SERVICE), "policy": dict(POLICY),
               "execution": dict(M.EXECUTION)}
        self.config = parse_config(raw, base=self.folder)
        self.now = start
        self.market = Market()
        self.names: dict[str, str] = {}  # post name -> source id
        self.timeline: list[tuple[datetime, str]] = []
        self.store = RuntimeStore(self.config.runtime_db)
        broker_cls = _RestingEntries if rest_entries else SimBroker
        self.broker = broker_cls(self.config.broker_db, clock=self.clock)
        self.broker.register_contract(SPX)
        self.source = ReplayFileSource(self.config.source.file, self.store, clock=self.clock)
        self.notifier = M._Quiet()
        self.service = RuntimeService(self.config, source=self.source, broker=self.broker,
                                      clock=self.clock, store=self.store, notifier=self.notifier,
                                      allow_what_if_mapping=True)

    def clock(self) -> datetime:
        return self.now

    def close(self) -> None:
        self.service.close()

    # ------------------------------------------------------------------ driving
    def publish(self) -> None:
        """SPY first, then the index: an exit the index releases fills at SPY's quote of the same
        moment. The index: a last price and its own update time, no bid or ask."""
        m, t = self.market, self.now
        self.broker.set_quote("SPY", m.spy_bid, m.spy_ask,
                              received_at=t - timedelta(seconds=max(m.bid_age, m.ask_age)),
                              bid_at=t - timedelta(seconds=m.bid_age),
                              ask_at=t - timedelta(seconds=m.ask_age))
        at = t - timedelta(seconds=m.spx_age)
        self.broker.set_quote("SPX", None, None, last=m.spx_last, contract=SPX,
                              quality=m.spx_quality, received_at=at, updated_at=at)

    def feed(self, name: str, text: str, published: datetime, received: datetime) -> None:
        """Append a post under its own publication time, received at ``received`` (the cycle that
        decides it). Delivered as the live timeline delivers a post, so the service decides it on
        its own clock at that cycle (a historical replay would decide it at its publication)."""
        sid = str(7100 + len(self.names))
        post = SourcePost(source_id=sid, post_id=sid, revision=1, author_id=M.AUTHOR,
                          verified_author=True, text=text, text_complete=True,
                          published_at=published, received_at=received,
                          provenance=Provenance.LIVE_API_USER_CONTEXT)
        with self.posts_file.open("a", encoding="utf-8") as fh:
            fh.write(post.model_dump_json() + "\n")
        self.names[name] = sid

    def cycle(self, at: datetime) -> None:
        self.now = at
        self.publish()
        self.service.run_once()
        self.timeline.append((at, self.state_line()))

    def cycles(self, start: datetime, until: datetime) -> None:
        t = start
        while t <= until:
            self.cycle(t)
            t += timedelta(seconds=CYCLE)

    # ------------------------------------------------------------------ reading
    def state_line(self) -> str:
        working = [f"{o.side.value} {int(o.quantity)} {o.contract.symbol} {o.order_type.value}"
                   for o in self.broker.open_orders()]
        return f"SPY position {self.position()}; working {len(working)}"

    def position(self) -> int:
        return sum(int(p.quantity) for p in self.broker.positions())

    def decisions(self) -> dict[str, list[dict]]:
        by_sid = {v: k for k, v in self.names.items()}
        signals = {s["seq"]: s for s in self.store.signals()}
        out: dict[str, list[dict]] = {}
        for a in self.store.signal_actions():
            if a["action"] in (None, "NO_TRADE"):
                continue
            name = by_sid.get(signals[a["seq"]]["source_id"], "?")
            out.setdefault(name, []).append({"action": a["action"], "status": a["status"],
                                             "reasons": list(a["reasons"]),
                                             "order_ref": a["order_ref"]})
        return out

    def orders(self) -> list[dict]:
        out = []
        for o in self.broker.all_orders():
            cond = getattr(o, "condition", None)
            out.append({
                "symbol": o.contract.symbol, "side": o.side.value, "type": o.order_type.value,
                "quantity": int(o.quantity), "filled": int(o.filled_quantity or 0),
                "status": o.status.value,
                "limit": str(o.limit_price) if o.limit_price is not None else None,
                "average_fill": str(o.avg_fill_price) if o.avg_fill_price is not None else None,
                "released_when": (f"SPX last {cond.direction.value} {cond.trigger_price}"
                                  if cond is not None else None)})
        return out

    def plans(self) -> list[dict]:
        out = []
        for i in self.service.coordinator.store.intents():
            if i.plan:
                p = json.loads(i.plan)
                out.append({k: p.get(k) for k in ("entry_reference", "execution_reference",
                                                  "entry_anchor", "anchor_series", "anchor_live",
                                                  "entry_limit", "stop", "target",
                                                  "protection_series", "max_stop_distance",
                                                  "anchor_max_quote_age_seconds",
                                                  "anchor_max_signal_age_seconds")
                            if p.get(k) is not None})
        return out

    def held_records(self) -> list[dict]:
        """What the product keeps of an action held by the explicit-entry hold (DECIDED 69): the
        post's identity and text hash (signals), the action's row (signal_actions), its open
        SIGNAL_HOLD exception (runtime_exceptions), and for an opening the interpreter's view of
        the publisher's idea (the stored context: asset, side, stop, target; it has no entry
        price). No post text and no entry price is stored."""
        signals = {s["seq"]: s for s in self.store.signals()}
        open_exc = {(e["source_id"], e["action_id"]): e
                    for e in self.store.exceptions(open_only=True)}
        ideas = self.store.load_context().ideas  # the interpreter's view of the publisher
        by_sid = {v: k for k, v in self.names.items()}
        out = []
        for a in self.store.signal_actions():
            if a["mapping_reason"] != "MAPPING_EXPLICIT_ENTRY_HELD":
                continue
            sig = signals[a["seq"]]
            exc = open_exc.get((sig["source_id"], a["action_id"]))
            idea = ideas.get(f"{sig['source_id']}:{a['action_id']}")
            out.append({"post": by_sid.get(sig["source_id"], "?"),
                        "idea": None if idea is None else {
                            "asset": idea.asset, "side": getattr(idea.side, "value", idea.side),
                            "stop_price": idea.stop_price, "target_price": idea.target_price,
                            "open": idea.closed_at is None},
                        "signal": {k: sig[k] for k in ("source_id", "revision", "published_at",
                                                       "received_at", "decided_at")}
                        | {"post_hash_len": len(sig["post_hash"])},
                        "action": {k: a[k] for k in ("action", "timing", "asset", "side",
                                                     "mapping_status", "mapping_reason",
                                                     "mapping_family", "status", "order_ref")}
                        | {"reasons": list(a["reasons"])},
                        "exception": None if exc is None else {
                            k: exc[k] for k in ("kind", "action_id", "reasons", "detail",
                                                "resolved_at")}})
        return out

    def journal(self, *events: str) -> list[dict]:
        return [{"at": e.at.isoformat(), "event": e.event, "order_ref": e.order_ref}
                for e in self.service.coordinator.store.journal() if e.event in events]

    def end(self) -> dict:
        rec = self.service.last_reconciliation
        return {"spy_position": self.position(),
                "working_orders": len(self.broker.open_orders()),
                "ledger_quantities": [int(p.quantity) for p in self.service.coordinator.ledger()],
                "reconciliation_clean": bool(rec and rec.clean),
                "unexplained": [d.kind.value for d in (rec.blocking if rec else [])],
                "open_exceptions": sorted({e.kind for e in
                                           self.service.coordinator.store.exceptions(
                                               open_only=True)})}


# ====================================================================== scenarios


@dataclass
class Result:
    name: str
    what: str
    decisions: dict[str, list[dict]]
    orders: list[dict]
    plans: list[dict]
    end: dict
    notes: list[str] = field(default_factory=list)
    timeline: list[tuple[str, str]] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)  # DECIDED 69: what a held entry leaves

    def first(self, post: str = "entry") -> dict:
        rows = self.decisions.get(post, [])
        return rows[0] if rows else {"action": None, "status": None, "reasons": [],
                                     "order_ref": None}


def _result(run: DemoRun, name: str, what: str, notes: list[str] | None = None,
            timeline: bool = False) -> Result:
    return Result(name, what, run.decisions(), run.orders(), run.plans(), run.end(), notes or [],
                  [(t.isoformat(), s) for t, s in run.timeline] if timeline else [],
                  run.held_records())


DEFAULT_MARKET = Market()


def one_entry(root: Path, name: str, what: str, *, market: Market = DEFAULT_MARKET,
              text: str = ENTRY, published: datetime = OPEN_AT, after: float = CYCLE,
              mapping_text: str | None = None, run_for: float = 20.0) -> Result:
    """One opening post, decided ``after`` seconds after its publication, then a few cycles."""
    run = DemoRun(root / name, start=published - timedelta(minutes=1),
                  mapping_text=mapping_text)
    try:
        run.market = market
        run.cycle(published - timedelta(minutes=1))
        decided = published + timedelta(seconds=after)
        run.feed("entry", text, published, decided)
        run.cycle(decided)
        run.cycles(decided + timedelta(seconds=CYCLE), decided + timedelta(seconds=run_for))
        return _result(run, name, what)
    finally:
        run.close()


def lifecycle(root: Path) -> Result:
    """Opening on a last-only index quote, a stop moved up, the publisher's close: flat."""
    name = "LIFECYCLE: OPENING, STOP MOVED, PUBLISHER CLOSE"
    run = DemoRun(root / name, start=OPEN_AT - timedelta(minutes=1))
    try:
        run.cycle(OPEN_AT - timedelta(minutes=1))
        run.feed("entry", ENTRY, OPEN_AT, at(5))
        run.cycles(at(5), at(55))
        run.market = replace(run.market, spx_last="5012.50", spy_bid="501.24", spy_ask="501.26")
        run.feed("stop moved", "Moving our $SPX stop to 4925.", at(60), at(65))
        run.cycles(at(65), at(115))
        run.feed("close", "Closing our $SPX long.", at(120), at(125))
        run.cycles(at(125), at(160))
        return _result(run, name, "the opening executed on the index's last only; the stop moved "
                       "up; the publisher's close; flat and reconciled")
    finally:
        run.close()


def stop_crossed(root: Path) -> Result:
    """Opening on a last-only index quote; the index's last crosses the stop: the released market
    sale fills at SPY's bid; flat."""
    name = "LIFECYCLE: THE INDEX CROSSES THE STOP"
    run = DemoRun(root / name, start=OPEN_AT - timedelta(minutes=1))
    try:
        run.cycle(OPEN_AT - timedelta(minutes=1))
        run.feed("entry", ENTRY, OPEN_AT, at(5))
        run.cycles(at(5), at(55))
        run.market = replace(run.market, spx_last="4874.50", spy_bid="487.44", spy_ask="487.46")
        run.cycles(at(60), at(100))
        return _result(run, name, "the index's last at 4874.50 releases the stop's market sale")
    finally:
        run.close()


def resting(root: Path, name: str, what: str, published: datetime, until: datetime, *,
            text: str = ENTRY, mapping_text: str | None = None) -> Result:
    """An opening that rests unfilled: when does the product cancel it?"""
    run = DemoRun(root / name, start=published - timedelta(minutes=1), rest_entries=True,
                  mapping_text=mapping_text)
    try:
        run.cycle(published - timedelta(minutes=1))
        run.feed("entry", text, published, published + timedelta(seconds=CYCLE))
        run.cycles(published + timedelta(seconds=CYCLE), until)
        cancels = run.journal("ENTRY_EXPIRED_UNFILLED")
        notes = []
        for c in cancels:
            at = datetime.fromisoformat(c["at"])
            notes.append(f"CANCELLED_AT {at.isoformat()} = publication + "
                         f"{(at - published).total_seconds():g} s")
        return _result(run, name, what, notes, timeline=True)
    finally:
        run.close()


def explicit_add(root: Path, name: str, what: str, *, mapping_text: str | None = None
                 ) -> Result:
    """An anchored opening, then an addition that states an explicit price."""
    run = DemoRun(root / name, start=OPEN_AT - timedelta(minutes=1), mapping_text=mapping_text)
    try:
        run.cycle(OPEN_AT - timedelta(minutes=1))
        run.feed("entry", ENTRY, OPEN_AT, at(5))
        run.cycles(at(5), at(55))
        run.feed("add", EXPLICIT_ADD, at(60), at(65))
        run.cycles(at(65), at(80))
        return _result(run, name, what)
    finally:
        run.close()


def held_then_follow_ups(root: Path, name: str, what: str) -> Result:
    """A held explicit entry, then the publisher's stop move and close for that idea."""
    run = DemoRun(root / name, start=OPEN_AT - timedelta(minutes=1))
    try:
        run.cycle(OPEN_AT - timedelta(minutes=1))
        run.feed("entry", EXPLICIT_BELOW, OPEN_AT, at(5))
        run.cycles(at(5), at(55))
        run.feed("stop moved", "Moving our $SPX stop to 4925.", at(60), at(65))
        run.cycles(at(65), at(75))
        run.feed("close", "Closing our $SPX long.", at(80), at(85))
        run.cycles(at(85), at(95))
        return _result(run, name, what)
    finally:
        run.close()


HARNESS_A = {"anchor": "1362.53", "last": "1355.72", "stop": "1320.71", "target": "1391.83"}
HARNESS_B = {"anchor": "1359.38", "last": "1362.10", "stop": "1319.83", "target": "1402.57"}


def _harness_case(root, name, what, case, measure) -> Result:
    text = (f"We are now long $SPX, {case['anchor']} now. Stop {case['stop']}. "
            f"Target {case['target']}.")
    market = Market(spx_last=case["last"], spy_bid="136.18", spy_ask="136.20")
    return one_entry(root, name, what, market=market, text=text,
                     mapping_text=fixture_text(measure))


def scenarios(root: Path) -> list[Result]:
    root = Path(root)
    out = [lifecycle(root), stop_crossed(root)]
    m = Market()
    for name, what, market in (
        ("SPX LAST 5.0 S OLD", "accepted: at the index's own 5 s limit", replace(m, spx_age=5.0)),
        ("SPX LAST 5.1 S OLD", "refused", replace(m, spx_age=5.1)),
        ("SPY ASK 3.0 S OLD", "accepted: at SPY's own 3 s limit per side",
         replace(m, ask_age=3.0)),
        ("SPY ASK 3.1 S OLD", "refused", replace(m, ask_age=3.1)),
        ("SPY BID 3.1 S OLD", "refused", replace(m, bid_age=3.1)),
        ("SPX LAST AT 0.994 R", "accepted: the lower bound, inclusive",
         replace(m, spx_last="4970.00")),
        ("SPX LAST ONE TICK BELOW 0.994 R", "refused", replace(m, spx_last="4969.99")),
        ("SPX LAST AT 1.003 R", "accepted: the upper bound, inclusive",
         replace(m, spx_last="5015.00")),
        ("SPX LAST ONE TICK ABOVE 1.003 R", "refused", replace(m, spx_last="5015.01")),
        ("SPX LAST DELAYED", "refused", replace(m, spx_quality=QuoteQuality.DELAYED)),
        ("SPX WITHOUT A LAST", "refused", replace(m, spx_last=None)),
    ):
        out.append(one_entry(root, name, what, market=market))
    out += [
        _harness_case(root, "STOP 2.58% FROM LIVE, 3.07% FROM R; MEASURED FROM LIVE",
                      "accepted (the fixture's measure)", HARNESS_A, "LIVE_REFERENCE"),
        _harness_case(root, "STOP 2.58% FROM LIVE, 3.07% FROM R; MEASURED FROM R",
                      "refused (STATED_LEVEL)", HARNESS_A, "STATED_LEVEL"),
        _harness_case(root, "STOP 2.58% FROM LIVE, 3.07% FROM R; NO MEASURE KEY",
                      "refused (today's behaviour)", HARNESS_A, None),
        _harness_case(root, "STOP 3.10% FROM LIVE, 2.91% FROM R; MEASURED FROM LIVE",
                      "refused", HARNESS_B, "LIVE_REFERENCE"),
        _harness_case(root, "STOP 3.10% FROM LIVE, 2.91% FROM R; MEASURED FROM R",
                      "refused", HARNESS_B, "STATED_LEVEL"),
        one_entry(root, "SIGNAL 90.0 S OLD AT THE DECISION", "accepted", after=90.0),
        one_entry(root, "SIGNAL 90.1 S OLD AT THE DECISION", "refused", after=90.1),
        one_entry(root, "BEFORE THE OPEN (09:29:59)", "refused", published=ny(9, 29, 54)),
        one_entry(root, "AT THE OPEN (09:30:00)", "accepted", published=ny(9, 29, 55)),
        one_entry(root, "BEFORE THE CLOSE (15:59:59)", "accepted", published=ny(15, 59, 54)),
        one_entry(root, "AT THE CLOSE (16:00:00)", "refused", published=ny(15, 59, 55)),
        one_entry(root, "A SHORT", "refused",
                  text="We are now short $SPX, 5000 now. Stop 5125. Target 4850."),
        resting(root, "UNFILLED: WHEN THE PRODUCT CANCELS",
                "the opening rests; the product cancels the remainder at its first cycle after "
                "publication + 90 s", OPEN_AT, OPEN_AT + timedelta(seconds=110)),
        resting(root, "UNFILLED, PUBLISHED 80 S BEFORE THE CLOSE",
                "no cancel at the close: the product cancels at its first cycle after "
                "publication + 90 s, 15 s after the close", ny(15, 58, 40), ny(16, 0, 30)),
    ]
    # Owner, 1 December 2026 (DECIDED 69): the fixture HOLDS an explicit entry price
    # (explicit_entries = "HOLD", MAPPING_EXPLICIT_ENTRY_HELD at the mapping stage): nothing is
    # approved, priced or sent, wherever the stated price lies against the market.
    out += [
        one_entry(root, "EXPLICIT ENTRY: A LIMIT AT 4980 WITH THE INDEX AT 5000",
                  "HELD: a stated limit below the market never becomes a buy at the ask",
                  text=EXPLICIT_BELOW),
        one_entry(root, "EXPLICIT ENTRY: A LIMIT AT 5020 WITH THE INDEX AT 5000",
                  "HELD: a stated price above the market neither", text=EXPLICIT_ABOVE),
        one_entry(root, "EXPLICIT ENTRY: THE INDEX 0.8% ABOVE THE STATED PRICE", "HELD",
                  text=EXPLICIT_AT, market=replace(m, spx_last="5040.00")),
        one_entry(root, "EXPLICIT ENTRY: A SPY SIDE 4 S OLD", "HELD",
                  text=EXPLICIT_AT, market=replace(m, ask_age=4.0)),
        resting(root, "UNFILLED EXPLICIT ENTRY: WHEN THE PRODUCT CANCELS",
                "HELD: nothing is sent, so nothing rests and nothing is cancelled",
                OPEN_AT, OPEN_AT + timedelta(seconds=140), text=EXPLICIT_AT),
        one_entry(root, "AN EXPLICIT PRICE AND A REFERENCE LEVEL",
                  "HELD: the interpreter reads the explicit price as the entry",
                  text=EXPLICIT_AND_LEVEL),
        explicit_add(root, "AN EXPLICIT ADD AFTER AN ANCHORED OPENING",
                     "the opening executes; the explicit add is HELD"),
        held_then_follow_ups(root, "A HELD EXPLICIT ENTRY, THEN ITS STOP MOVE AND CLOSE",
                             "the follow-ups find no position: nothing is sent"),
        # What the product does WITHOUT the key, under the same terms (the difference stays
        # visible): the explicit entry is sent at once as a SPY limit at the ask.
        one_entry(root, "WITHOUT THE HOLD KEY: A LIMIT AT 4980 WITH THE INDEX AT 5000",
                  "SENT AT ONCE as a SPY limit at the ask: the stated limit is not kept",
                  text=EXPLICIT_BELOW, mapping_text=fixture_text(hold=False)),
    ]
    return out


# ====================================================================== printing


def render(results: list[Result]) -> str:
    lines = [("SIMULATED: what-if fixture of the approved S&P 500 setup (DECIDED 64 and 66); "
              "invented posts, simulated quotes, the simulated broker")]
    for r in results:
        lines.append(f"\n== {r.name}: {r.what}")
        for post, rows in r.decisions.items():
            for x in rows:
                lines.append(f"  {post}: {x['action']} {x['status']} [{', '.join(x['reasons'])}]")
        for p in r.plans:
            lines.append("  plan: " + ", ".join(f"{k} {v}" for k, v in p.items()))
        for o in r.orders:
            lines.append(f"  order: {o['side']} {o['quantity']} {o['symbol']} {o['type']} -> "
                         f"{o['status']}" + (f", limit {o['limit']}" if o["limit"] else "")
                         + (f", filled {o['filled']} at {o['average_fill']}" if o["filled"]
                            else "")
                         + (f" (released when {o['released_when']})" if o["released_when"]
                            else ""))
        for n in r.notes:
            lines.append(f"  {n}")
        for h in r.held:
            a, e = h["action"], h["exception"]
            lines.append(f"  recorded for {h['post']}: signal {h['signal']['source_id']} rev "
                         f"{h['signal']['revision']} published {h['signal']['published_at']} "
                         f"(text hash only); action {a['action']} {a['side']} {a['asset']} "
                         f"{a['status']} mapping {a['mapping_status']} {a['mapping_reason']}; "
                         f"exception {e['kind'] if e else '-'} open {e is not None and not e['resolved_at']}")
        for at, state in r.timeline:
            lines.append(f"    {at} {state}")
        e = r.end
        lines.append(f"  END: SPY position {e['spy_position']}; working orders "
                     f"{e['working_orders']}; ledger {e['ledger_quantities']}; reconciliation "
                     f"clean {e['reconciliation_clean']}; unexplained {e['unexplained'] or 'none'}"
                     f"; open exceptions {e['open_exceptions'] or 'none'}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    results = scenarios(Path(argv[1]))
    if "--json" in argv:
        Path(argv[argv.index("--json") + 1]).write_text(
            json.dumps([r.__dict__ for r in results], indent=1, default=str), encoding="utf-8")
    sys.stdout.write(render(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
