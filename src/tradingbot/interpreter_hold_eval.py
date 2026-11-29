"""Baseline-versus-candidate comparison for the narrow HOLD-on-ambiguity candidate (openings and additions
only; invented text).

Every case of ``fixtures/interpreter_hold/cases.json`` runs twice through the runtime service in mock
mode -- ``RuntimeService.run_once``: TklInterpreter -> group_linked_actions -> mapping policy ->
validator gateway -> ExecutionCoordinator -> SimBroker (simulated fills, temporary files) -- once with
``[interpreter] hold_possibly_not_own_entries`` absent (the baseline, today's behaviour) and once with
it set to true (the candidate). Each case gets its own fresh runtime and, when its context says so, an
opening post first (the parked test files' opener: a long or a short at $88.50 with its stop), so that a
later add, exit or stop change has a position and a protective stop to act on.

No network, no real broker, no private data: invented tickers and prices, a SimBroker per run.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tradingbot.execution.sim_broker import SimBroker, SimClock
from tradingbot.runtime.config import parse_config
from tradingbot.runtime.operator_actions import OperatorQueue
from tradingbot.runtime.service import RuntimeService
from tradingbot.runtime.sources import ReplayFileSource
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost

REPO = Path(__file__).resolve().parents[2]
CASES_FILE = REPO / "fixtures" / "interpreter_hold" / "cases.json"
SERVICE_MAPPING = REPO / "fixtures" / "runtime" / "mock_service_mapping.toml"   # test fixture, TLT

START = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)
RECORDED = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
AUTHOR = "4242"
CASE_OFFSET = 60.0   # seconds after the opener

# The parked test files' openers (tests/test_interpreter_negation_and_actor.py on both parked branches).
OPENERS = {
    "long": "We are now long $TLT at $88.50. Stop: $86.00. Target: $95.00.",
    "short": "We are now short $TLT at $88.50. Stop: $91.50. Target: $84.00.",
    "long_qoil": "We are now long $QOIL Jul 2026 at 71.52. Stop 69.80. Target 75.00.",
    "long_zqx": "We are now long $ZQX at $41.20. Stop: $39.80. Target: $45.00.",
}
# One invented market per ETF-like ticker; bid = ask so that both a long and a short opener at the
# stated price fill at once (a buy limit fills at the ask, a sell limit at the bid).
MOCK_QUOTES = {"TLT": ("88.50", "88.50"), "ZQX": ("41.20", "41.20"), "VBN": ("120.50", "120.50"),
               "IEF": ("95.00", "95.00")}
EXTRA_FAMILIES = ("ZQX", "VBN")   # invented tickers of the reviewer's shadow-runner feed

SERVICE = {"cadence_seconds": 5, "max_backoff_seconds": 60, "failure_alert_after": 3,
           "stuck_after_seconds": 60}
POLICY = {"quantity": 2, "quantity_per_add": 2, "max_price_deviation_pct": "1.0", "max_spread_pct": "1.0",
          "max_notional_usd": "2000", "max_signal_age_seconds": 90, "max_quote_age_seconds": 30,
          "max_instrument_exposure_usd": "2000", "max_aggregate_exposure_usd": "10000"}
EXECUTION = {"expected_account": "SIM-PAPER-0001", "max_submit_attempts": 2, "settle_seconds": 10,
             "exit_no_trace_lookups": 3, "max_intent_age_seconds": 120, "max_exit_intent_age_seconds": 120,
             "lookup_horizon_seconds": 21600, "confirm_attempts": 3, "confirm_wait_seconds": 0}

RELEASED_STATUSES = frozenset({"EXECUTED", "SUBMITTED", "WORKING", "PARTIAL", "FILLED", "UNRESOLVED"})


# The parked tests open a SHORT for the covering cases. With no [risk] table the runtime trades a long
# stock or ETF only (docs/RISK_GATES.md, G1), so these runs carry an invented risk table that permits a
# short sale, with limits wide enough never to decide anything here (the invented demo table of
# runtime/mock_multi_asset.py with borrowing permitted), and the matching family funding. The same
# configuration serves the baseline and the candidate; risk gates see OPEN and ADD only.
EVAL_RISK_TABLE = {
    "approved_by": "invented-eval-owner", "approved_at": datetime(2026, 5, 29, 12, tzinfo=UTC),
    "currency": "USD", "environments": ["SIM"],
    "allocated_equity": "100000000", "max_gross_notional_ratio": "1000",
    "max_portfolio_risk": "100000000", "max_margin_utilisation": "1",
    "min_excess_liquidity": "1", "account_values_max_age_seconds": 86400,
    "borrowing": {"permitted": True, "max_borrowed": "100000000", "short_sale_permitted": True},
    "eligibility": {"futures": True, "options": True, "cfd": False},
}
_EVAL_FAMILY_RISK = ('funding = "MARGIN_BORROWING"\n'
                     'risk = { max_risk_per_idea = "100000000", max_stop_distance = "100%" }\n'
                     'entry_collar = "100%"\n')


def _mapping_text() -> str:
    """The service-mechanics fixture's TLT entry with the invented family risk lines, plus copies of
    it for the invented ZQX and VBN."""
    text = SERVICE_MAPPING.read_text(encoding="utf-8").replace("execution = {", _EVAL_FAMILY_RISK + "execution = {")
    entry = text[text.index("[[mapping]]"):]
    for ticker in EXTRA_FAMILIES:
        text += "\n" + entry.replace('"TLT"', f'"{ticker}"').replace("ETF's own share price", "invented ticker")
    return text


def _post(pid: str, offset: float, text: str) -> SourcePost:
    published = RECORDED + timedelta(seconds=offset)
    return SourcePost(source_id=pid, post_id=pid, revision=1, author_id=AUTHOR, verified_author=True, text=text,
                      text_complete=True, published_at=published, received_at=published + timedelta(seconds=2),
                      provenance=Provenance.SYNTHETIC)


@dataclass
class PostOutcome:
    """What the service did with one post: its actions and what reached the simulated broker."""
    actions: list[dict]        # [{action, status, reasons}]
    orders: list[str]          # order signatures released by this post (new broker orders, stop changes)

    @property
    def held(self) -> bool:
        return any(a["status"] == "HOLD" for a in self.actions)


def _order_sig(o) -> str:
    price = o.stop_price if o.order_type.value.startswith("STP") else o.limit_price
    return f"{o.side.value} {o.quantity} {o.order_type.value}" + (f" @{price}" if price is not None else "") \
        + (" reduce-only" if o.reduce_only else "")


def _book(broker) -> tuple[list[str], list[str]]:
    """(positions, protective stops) at the simulated broker, as short strings."""
    positions = [f"{p.contract.symbol} {p.quantity:+d}" for p in broker.positions() if p.quantity]
    stops = [f"{o.contract.symbol} {o.side.value} {o.remaining} STOP {o.stop_price}"
             for o in broker.open_orders() if o.order_type.value.startswith("STP")]
    return sorted(positions), sorted(stops)


class _Quiet:
    def notify(self, kind: str, title: str, message: str) -> None:
        pass


class _Run:
    """One fresh runtime service in mock mode on temporary files."""

    def __init__(self, folder: Path, texts: list[str], *, hold: bool, qoil: bool):
        self.folder = folder
        self.clock = SimClock(START)
        self.posts = [_post(str(9000 + i), CASE_OFFSET * i, t) for i, t in enumerate(texts)]
        posts_file = folder / "posts.jsonl"
        posts_file.write_text("".join(p.model_dump_json() + "\n" for p in self.posts), encoding="utf-8")
        self.qoil = qoil
        if qoil:
            # The invented energy future of runtime/mock_multi_asset.py (DIRECT, strict SimBroker).
            from tradingbot.runtime import mock_multi_asset as mma
            mapping = mma.mapping_toml(approved=True)
            policy, extra = dict(mma.POLICY), {"risk": dict(mma.INVENTED_RISK_TABLE)}
        else:
            mapping = _mapping_text()
            policy = dict(POLICY)
            extra = {"mock": {"quotes": {s: {"bid": b, "ask": a} for s, (b, a) in MOCK_QUOTES.items()}},
                     "risk": dict(EVAL_RISK_TABLE)}
        mapping_file = folder / "instrument_mapping.toml"
        mapping_file.write_text(mapping, encoding="utf-8")
        raw = {
            "mode": "mock",
            "paths": {"state_dir": str(folder / "state"), "halt_file": str(folder / "HALT"),
                      "mapping_file": str(mapping_file)},
            "source": {"kind": "replay", "file": str(posts_file), "compression": 1.0},
            "service": dict(SERVICE), "policy": policy, "execution": dict(EXECUTION), **extra,
        }
        if hold:   # the baseline run leaves the key out: exactly today's configuration
            raw["interpreter"] = {"hold_possibly_not_own_entries": True}
        self.config = parse_config(raw, base=folder)
        OperatorQueue.initialise(self.config.operator_db)
        self.store = RuntimeStore(self.config.runtime_db)
        self.broker = SimBroker(self.config.broker_db, clock=self.clock.now)
        if qoil:
            from tradingbot.runtime import mock_multi_asset as mma
            for c in mma.CONTRACTS:
                self.broker.register_contract(c)
        self.source = ReplayFileSource(self.config.source.file, self.store, clock=self.clock.now, compression=1.0)
        self.service = RuntimeService(self.config, source=self.source, broker=self.broker, clock=self.clock.now,
                                      store=self.store, notifier=_Quiet())
        self.readings: dict[str, object] = {}   # source_id -> InterpretedPost, as the service read it
        interpret = self.service.interpreter.interpret

        def recording(post):
            result = interpret(post)
            self.readings[post.source_id] = result
            return result
        self.service.interpreter.interpret = recording

    def _quotes(self) -> None:
        if self.qoil:
            from tradingbot.runtime import mock_multi_asset as mma
            for contract, (bid, ask, last) in mma.STATIC.items():
                self.broker.set_quote(contract.symbol, bid, ask, last=last, contract=contract,
                                      received_at=self.clock.now())

    def run_until(self, offset: float) -> None:
        while (self.clock.now() - START).total_seconds() <= offset:
            self._quotes()
            self.service.run_once()
            self.clock.advance(5.0)

    def outcome(self, post: SourcePost, before_ids: set[str], before_stops: dict[str, str]) -> PostOutcome:
        seqs = {s["seq"] for s in self.store.signals() if s["source_id"] == post.source_id}
        rows = [a for a in self.store.signal_actions() if a["seq"] in seqs]
        actions = [{"action": a["action"], "status": a["status"], "reasons": list(a["reasons"] or [])}
                   for a in rows]
        orders = []
        if any(a["status"] in RELEASED_STATUSES or (a["order_ref"] and a["status"] not in ("HOLD", "BLOCK"))
               for a in rows):
            for o in self.broker.all_orders():
                if o.broker_order_id not in before_ids and o.parent_ref is None:
                    orders.append(_order_sig(o))
            for o in self.broker.open_orders():
                old = before_stops.get(o.broker_order_id)
                if old is not None and old != str(o.stop_price):
                    orders.append(f"STOP {old} -> {o.stop_price}")
        return PostOutcome(actions=actions, orders=sorted(orders))

    def close(self) -> None:
        self.service.close()


def run_case(case: dict, *, hold: bool, folder: Path | None = None, market: str | None = None) -> dict:
    """One case through the runtime: the opener (if any), then the case post. Returns the record.
    ``market``: the $TLT market (bid = ask) for the case post, after the opener filled at $88.50
    (used only for the collar sensitivity and trace runs; the comparison keeps $88.50)."""
    opener = OPENERS.get(case["context"])   # "none" and "none_qoil": no opener
    texts = ([opener] if opener else []) + [case["text"]]
    with tempfile.TemporaryDirectory(prefix="tb-hold-") as tmp:
        run = _Run(Path(folder or tmp), texts, hold=hold, qoil=case["context"] in ("long_qoil", "none_qoil"))
        try:
            before_ids: set[str] = set()
            before_stops: dict[str, str] = {}
            opener_out = None
            if opener:
                run.run_until(CASE_OFFSET / 2)
                opener_out = run.outcome(run.posts[0], set(), {})
                before_ids = {o.broker_order_id for o in run.broker.all_orders()}
                before_stops = {o.broker_order_id: str(o.stop_price) for o in run.broker.open_orders()
                                if o.order_type.value.startswith("STP")}
                pos_before, stops_before = _book(run.broker)
            else:
                pos_before, stops_before = [], []
            if market is not None:
                from tradingbot.runtime.config import MockQuote
                run.service.config.mock.quotes["TLT"] = MockQuote(bid=market, ask=market)
            run.run_until(CASE_OFFSET * (len(texts) - 1) + 60)
            out = run.outcome(run.posts[-1], before_ids, before_stops)
            pos_after, stops_after = _book(run.broker)
            interpreted = run.readings[run.posts[-1].source_id]
            reading = [f"{c.message_class.value}/{c.underlying.value}" + (f" [{', '.join(c.ambiguities)}]"
                                                                          if c.ambiguities else "")
                       for c in interpreted.classifications]
        finally:
            run.close()
    opener_record = None if opener_out is None else {
        "text": opener, "actions": opener_out.actions, "orders": opener_out.orders, "held": opener_out.held}
    return {"opener_ok": opener_out is None or bool(opener_out.orders), "opener": opener_record, "reading": reading,
            "actions": out.actions, "orders": out.orders, "held": out.held,
            "position_before": pos_before, "stop_before": stops_before,
            "position_after": pos_after, "stop_after": stops_after}


def summary(record: dict) -> str:
    if record["orders"]:
        return "ORDER " + "; ".join(record["orders"])
    held = [a for a in record["actions"] if a["status"] == "HOLD"]
    if held:
        return "HOLD " + "; ".join(f"{a['action']}: {', '.join(a['reasons'])}" for a in held)
    statuses = sorted({a["status"] for a in record["actions"]}) or ["NO ACTION"]
    return "NO TRADE (" + ", ".join(statuses) + ")"


# ----------------------------------------------------------------------------- counts

def _released(r: dict) -> Counter:
    return Counter(r["orders"])


def classify(case: dict, base: dict, cand: dict) -> list[str]:
    """The count buckets (B4 definitions) a case falls into."""
    out = []
    b, c = _released(base), _released(cand)
    cls = case["class"]
    if cls == "NOT_OWN" and b and not c:
        out.append("wrong_prevented")
    if cls == "NOT_OWN" and c:
        out.append("wrong_remaining")
    if c - b:
        out.append("wrong_introduced")
    if cls == "GENUINE" and b:
        if c == b:
            out.append("genuine_executed_both")
        elif cand["held"]:
            out.append("genuine_newly_held")
        else:
            out.append("genuine_lost")
    if not b and not c:
        if base["held"] and cand["held"]:
            out.append("held_both")
        elif not base["held"] and not cand["held"]:
            out.append("no_trade_both")
    return out


DEFINITIONS = {
    "wrong_prevented": "NOT_OWN cases for which the baseline releases an order and the candidate releases none",
    "wrong_remaining": "NOT_OWN cases for which the candidate still releases an order",
    "wrong_introduced": "cases of any class for which the candidate releases an order the baseline does not "
                        "release, or a different order",
    "genuine_newly_held": "GENUINE cases the baseline executes and the candidate holds (releases less, holds)",
    "genuine_lost": "GENUINE cases the baseline executes and the candidate neither executes nor holds",
    "genuine_executed_both": "GENUINE cases for which both release the same orders",
    "held_both": "cases (any class) with no order in either run and a HOLD in both",
    "no_trade_both": "cases (any class) with no order and no HOLD in either run",
}


def load_cases(path: Path = CASES_FILE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def compare(cases: Iterable[dict], *, workers: int = 1) -> list[dict]:
    cases = list(cases)
    if workers > 1:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_compare_one, cases, chunksize=4))
    return [_compare_one(c) for c in cases]


def _compare_one(case: dict) -> dict:
    base = run_case(case, hold=False)
    cand = run_case(case, hold=True)
    return {"id": case["id"], "class": case["class"], "text": case["text"], "context": case["context"],
            "baseline": base, "candidate": cand, "buckets": classify(case, base, cand)}


# ----------------------------------------------------------------------------- sequences of posts

def _full_sig(o) -> str:
    """Order signature with symbol, for parents AND child legs (the independent reviewer's format,
    orchestration/reviews/INTERPRETER_HOLD_probes/hrv_harness.py, with the symbol added)."""
    price = o.stop_price if o.order_type.value.startswith("STP") else o.limit_price
    s = f"{o.contract.symbol} {o.side.value} {o.quantity} {o.order_type.value}" + (
        f" @{price}" if price is not None else "")
    if o.reduce_only:
        s += " RO"
    if o.parent_ref is not None:
        s = "child:" + s
    return s


def run_sequence(job: dict, *, hold: bool) -> dict:
    """A SEQUENCE of posts through one runtime (the context's opener first), recording after EVERY
    post: the reading, the action rows, every new broker order including child legs, every stop or
    limit price change of an open order, the position, the protective stops and the interpreter's
    idea context. ``job``: {"id", "context", "posts": [text or {"text", "market"}]}."""
    from tradingbot.runtime.config import MockQuote
    opener = OPENERS.get(job.get("context", "none"))
    posts = ([{"text": opener}] if opener else []) + [p if isinstance(p, dict) else {"text": p} for p in job["posts"]]
    steps = []
    with tempfile.TemporaryDirectory(prefix="tb-hold-seq-") as tmp:
        run = _Run(Path(tmp), [p["text"] for p in posts], hold=hold,
                   qoil=job.get("context") in ("long_qoil", "none_qoil"))
        try:
            seen: set[str] = set()
            stops: dict[str, str] = {}
            limits: dict[str, str] = {}
            for i, p in enumerate(posts):
                if p.get("market") is not None and not run.qoil:
                    run.service.config.mock.quotes[p.get("symbol", "TLT")] = MockQuote(bid=p["market"], ask=p["market"])
                run.run_until(CASE_OFFSET * i + CASE_OFFSET / 2)
                post = run.posts[i]
                seqs = {s["seq"] for s in run.store.signals() if s["source_id"] == post.source_id}
                rows = [a for a in run.store.signal_actions() if a["seq"] in seqs]
                new_orders = [_full_sig(o) for o in run.broker.all_orders() if o.broker_order_id not in seen]
                changes = []
                for o in run.broker.open_orders():
                    old = stops.get(o.broker_order_id)
                    if old is not None and old != str(o.stop_price):
                        changes.append(f"STOP {o.contract.symbol} {old}->{o.stop_price}")
                    old_l = limits.get(o.broker_order_id)
                    if old_l is not None and old_l != str(o.limit_price):
                        changes.append(f"LMT {o.contract.symbol} {old_l}->{o.limit_price}")
                seen |= {o.broker_order_id for o in run.broker.all_orders()}
                stops = {o.broker_order_id: str(o.stop_price) for o in run.broker.open_orders()
                         if o.order_type.value.startswith("STP")}
                limits = {o.broker_order_id: str(o.limit_price) for o in run.broker.open_orders()
                          if o.order_type.value == "LMT"}
                pos, stp = _book(run.broker)
                rd = run.readings.get(post.source_id)
                reading = [] if rd is None else [
                    f"{c.message_class.value}/{c.underlying.value}" + (f"[{','.join(c.ambiguities)}]" if c.ambiguities else "")
                    for c in rd.classifications]
                ideas = {k: (v.side.value if v.side else None, None if v.closed_at is None else "closed")
                         for k, v in run.service.interpreter.context.ideas.items()}
                steps.append({"text": p["text"], "market": p.get("market"), "reading": reading,
                              "actions": [{"action": a["action"], "status": a["status"],
                                           "reasons": list(a["reasons"] or [])} for a in rows],
                              "orders": sorted(new_orders), "stop_changes": changes,
                              "position": pos, "stops": stp, "ctx_ideas": ideas})
        finally:
            run.close()
    return {"id": job["id"], "context": job.get("context", "none"), "steps": steps}
