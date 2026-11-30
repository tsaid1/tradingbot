"""Sequence harness for the confirmed-position tests (invented text and prices only).

A SEQUENCE of invented posts goes through ``RuntimeService.run_once`` in mock mode (interpreter ->
group_linked_actions -> mapping policy -> validator gateway -> ExecutionCoordinator -> SimBroker), on
temporary files. After EVERY post it records: the reading (class, underlying action, ambiguities and
the idea each clause refers to in the publisher's book), the idea each trade action carries to the
gateway, the action rows (status, reasons), every new broker order (parents and child legs), every
change of a working stop, the broker position and protective stops, the bot's confirmed position
(the execution ledger: F) and the publisher's book as read (the interpreter's context: P).

The configuration is the one of the parked comparison builder (``interpreter_hold_eval._Run`` on
branch ``feature/interpreter-hold-ambiguous``), copied here: the service-mechanics TLT mapping
(2 shares per signal, 2 per add), a static invented market (bid = ask = 88.50) and an invented risk
table that permits a short sale (with no ``[risk]`` table the runtime trades a long stock or ETF only),
with limits wide enough never to decide anything here. ``follow=None`` leaves the
``[interpreter] follow_confirmed_positions`` key out (exactly the configuration of ``aa7a902``), so the
same file runs on a checkout without the switch.

Per-post options (a dict instead of the text): ``market`` (bid = ask), ``bid`` / ``ask`` (a spread), ``halt`` (the halt file is
present while the post is processed), ``restart`` (the service is closed and a new one is built on the
same state files before the post; with ``follow`` also present, the new one runs with that switch value),
``submit`` / ``submit_quantity`` (the SimBroker treats the next order submission so: REST, PARTIAL, REJECT),
``stale_quote`` (seconds: the mock market of this post is stamped that much earlier than the decision).

``alerts=True`` (opt-in, so the recorded identity fixtures keep their shape) adds per post: ``open_orders``
(every open broker order with its ref and price), ``alerts`` (the open alerts: key, kind, times notified),
``notified`` (the kinds notified while the post was processed), ``notified_text`` (the messages of
EXIT_REPORTED_POSITION_STILL_HELD notified then), ``alert_details`` (the stored text of each open
EXIT_REPORTED_HELD alert) and ``report_events`` (the EXIT_REPORT_RECORDED journal rows so far).
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tradingbot.execution.sim_broker import SimBroker, SimClock
from tradingbot.runtime.config import MockQuote, parse_config
from tradingbot.runtime.operator_actions import OperatorQueue
from tradingbot.runtime.service import RuntimeService
from tradingbot.runtime.sources import ReplayFileSource
from tradingbot.runtime.store import RuntimeStore
from tradingbot.source_events import Provenance, SourcePost

REPO = Path(__file__).resolve().parents[1]
SERVICE_MAPPING = REPO / "fixtures" / "runtime" / "mock_service_mapping.toml"

START = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)
RECORDED = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
AUTHOR = "4242"
OFFSET = 60.0   # seconds between posts

OPENERS = {
    "long": "We are now long $TLT at $88.50. Stop: $86.00. Target: $95.00.",
    "short": "We are now short $TLT at $88.50. Stop: $91.50. Target: $84.00.",
    # The invented energy future of runtime/mock_multi_asset.py (month-selected family, DIRECT).
    "long_qoil": "We are now long $QOIL Jul 2026 at 71.52. Stop 69.80. Target 75.00.",
}
SERVICE = {"cadence_seconds": 5, "max_backoff_seconds": 60, "failure_alert_after": 3,
           "stuck_after_seconds": 60}
POLICY = {"quantity": 2, "quantity_per_add": 2, "max_price_deviation_pct": "1.0", "max_spread_pct": "1.0",
          "max_notional_usd": "2000", "max_signal_age_seconds": 90, "max_quote_age_seconds": 30,
          "max_instrument_exposure_usd": "2000", "max_aggregate_exposure_usd": "10000"}
EXECUTION = {"expected_account": "SIM-PAPER-0001", "max_submit_attempts": 2, "settle_seconds": 10,
             "exit_no_trace_lookups": 3, "max_intent_age_seconds": 120, "max_exit_intent_age_seconds": 120,
             "lookup_horizon_seconds": 21600, "confirm_attempts": 3, "confirm_wait_seconds": 0}
EVAL_RISK_TABLE = {
    "approved_by": "invented-eval-owner", "approved_at": datetime(2026, 5, 29, 12, tzinfo=UTC),
    "currency": "USD", "environments": ["SIM"],
    "allocated_equity": "100000000", "max_gross_notional_ratio": "1000",
    "max_portfolio_risk": "100000000", "max_margin_utilisation": "1",
    "min_excess_liquidity": "1", "account_values_max_age_seconds": 86400,
    "borrowing": {"permitted": True, "max_borrowed": "100000000", "short_sale_permitted": True},
    "eligibility": {"futures": True, "options": True, "cfd": False},
}
_FAMILY_RISK = ('funding = "MARGIN_BORROWING"\n'
                'risk = { max_risk_per_idea = "100000000", max_stop_distance = "100%" }\n'
                'entry_collar = "100%"\n')
MARKET = "88.50"


def _mapping_text() -> str:
    return SERVICE_MAPPING.read_text(encoding="utf-8").replace("execution = {", _FAMILY_RISK + "execution = {")


def _post(pid: str, offset: float, text: str) -> SourcePost:
    published = RECORDED + timedelta(seconds=offset)
    return SourcePost(source_id=pid, post_id=pid, revision=1, author_id=AUTHOR, verified_author=True, text=text,
                      text_complete=True, published_at=published, received_at=published + timedelta(seconds=2),
                      provenance=Provenance.SYNTHETIC)


class _Quiet:
    def notify(self, kind: str, title: str, message: str) -> None:
        pass


class RecordingNotifier:
    """Accepts every notification and keeps (kind, title, message)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, kind: str, title: str, message: str) -> bool:
        self.sent.append((kind, title, message))
        return True


def _name(contract) -> str:
    """The symbol for a stock or ETF (as before); the contract key for a dated contract."""
    return contract.contract_key if contract.expiry else contract.symbol


def _sig(o) -> str:
    price = o.stop_price if o.order_type.value.startswith("STP") else o.limit_price
    s = f"{o.side.value} {o.quantity} {o.order_type.value}" + (f" @{price}" if price is not None else "")
    if o.reduce_only:
        s += " RO"
    if o.parent_ref is not None:
        s = "child:" + s
    return (f"{_name(o.contract)} " + s) if o.contract.expiry else s


class SequenceRun:
    """One fresh runtime service in mock mode on temporary files."""

    def __init__(self, folder: Path, texts: list[str], *, follow: bool | None, qoil: bool = False,
                 notifier: object | None = None):
        self.notifier = notifier
        self.folder = folder
        self.follow = follow
        self.qoil = qoil
        self.clock = SimClock(START)
        self.posts = [_post(str(9000 + i), OFFSET * i, t) for i, t in enumerate(texts)]
        posts_file = folder / "posts.jsonl"
        posts_file.write_text("".join(p.model_dump_json() + "\n" for p in self.posts), encoding="utf-8")
        mapping_file = folder / "instrument_mapping.toml"
        if qoil:
            from tradingbot.runtime import mock_multi_asset as mma
            mapping_file.write_text(mma.mapping_toml(approved=True), encoding="utf-8")
            policy, extra = dict(mma.POLICY), {"risk": dict(mma.INVENTED_RISK_TABLE)}
        else:
            mapping_file.write_text(_mapping_text(), encoding="utf-8")
            policy = dict(POLICY)
            extra = {"mock": {"quotes": {"TLT": {"bid": MARKET, "ask": MARKET}}}, "risk": dict(EVAL_RISK_TABLE)}
        raw = {
            "mode": "mock",
            "paths": {"state_dir": str(folder / "state"), "halt_file": str(folder / "HALT"),
                      "mapping_file": str(mapping_file)},
            "source": {"kind": "replay", "file": str(posts_file), "compression": 1.0},
            "service": dict(SERVICE), "policy": policy, "execution": dict(EXECUTION), **extra,
        }
        if follow is not None:   # None: the key is absent (the configuration of aa7a902)
            raw["interpreter"] = {"follow_confirmed_positions": follow}
        self.config = parse_config(raw, base=folder)
        OperatorQueue.initialise(self.config.operator_db)
        self.readings: dict[str, object] = {}
        self._build()

    def _build(self) -> None:
        self.store = RuntimeStore(self.config.runtime_db)
        self.broker = SimBroker(self.config.broker_db, clock=self.clock.now)
        if self.qoil:
            from tradingbot.runtime import mock_multi_asset as mma
            for c in mma.CONTRACTS:
                self.broker.register_contract(c)
        self.source = ReplayFileSource(self.config.source.file, self.store, clock=self.clock.now, compression=1.0)
        self.service = RuntimeService(self.config, source=self.source, broker=self.broker, clock=self.clock.now,
                                      store=self.store, notifier=self.notifier or _Quiet())
        interpret = self.service.interpreter.interpret

        def recording(post):
            result = interpret(post)
            self.readings[post.source_id] = result
            return result
        self.service.interpreter.interpret = recording

    def restart(self, follow: object = "keep") -> None:
        """Close the service and build a new one on the same state files (context, ledger, broker)."""
        self.service.close()
        if follow != "keep":
            interpreter = self.config.interpreter.model_copy(update={"follow_confirmed_positions": bool(follow)})
            self.config = self.config.model_copy(update={"interpreter": interpreter})
        self._build()

    def _qoil_quotes(self) -> None:
        from tradingbot.runtime import mock_multi_asset as mma
        for contract, (bid, ask, last) in mma.STATIC.items():
            self.broker.set_quote(contract.symbol, bid, ask, last=last, contract=contract,
                                  received_at=self.clock.now())

    def run_until(self, offset: float) -> None:
        while (self.clock.now() - START).total_seconds() <= offset:
            if self.qoil:
                self._qoil_quotes()
            self.service.run_once()
            self.clock.advance(5.0)

    def close(self) -> None:
        self.service.close()


def book(run: SequenceRun) -> dict:
    broker = run.broker
    positions = sorted(f"{_name(p.contract)} {p.quantity:+d}" for p in broker.positions() if p.quantity)
    stops = sorted(f"{_name(o.contract)} {o.side.value} {o.remaining} STOP {o.stop_price}"
                   for o in broker.open_orders() if o.order_type.value.startswith("STP"))
    working = sorted(f"{_name(o.contract)} {_sig(o)}" for o in broker.open_orders()
                     if not o.order_type.value.startswith("STP"))
    ledger = sorted(f"{p.idea_id} {p.position_side.value} {p.quantity} {p.status}"
                    + (f" stop {p.stop_price}" if p.stop_price else "")
                    for p in run.service.coordinator.ledger() if p.quantity > 0 or p.status in ("OPEN", "PENDING"))
    publisher = sorted(f"{k} {getattr(v.side, 'value', v.side)} " + ("open" if v.closed_at is None else "closed")
                       + (f" stop {v.stop_price}" if v.stop_price else "")
                       for k, v in run.service.interpreter.context.ideas.items())
    return {"position": positions, "stops": stops, "working": working, "ledger": ledger, "publisher": publisher}


def _alert_view(run: SequenceRun, notifier: RecordingNotifier, before: int) -> dict:
    return {
        "open_orders": sorted(f"{o.order_ref} {o.side.value} {o.remaining} {o.order_type.value} "
                              f"{o.stop_price if o.order_type.value.startswith('STP') else o.limit_price}"
                              for o in run.broker.open_orders()),
        "alerts": [f"{a['key']} {a['kind']} n={a['notified'] or 0}" for a in run.store.alerts(open_only=True)],
        "notified": [k for k, _, _ in notifier.sent[before:]],
        "notified_text": [m for k, _, m in notifier.sent[before:] if k == "EXIT_REPORTED_POSITION_STILL_HELD"],
        "alert_details": {a["key"]: a["detail"] for a in run.store.alerts(open_only=True)
                          if a["key"].startswith("EXIT_REPORTED_HELD:")},
        "report_events": [e["detail"] for e in run.store.events() if e["event"] == "EXIT_REPORT_RECORDED"],
    }


def run_sequence(posts: list, *, follow: bool | None, context: str = "long", alerts: bool = False) -> list[dict]:
    """Run the opener for ``context`` (``long``, ``short`` or ``none``) and the posts; one record per post."""
    opener = OPENERS.get(context)
    items = ([{"text": opener}] if opener else []) + [p if isinstance(p, dict) else {"text": p} for p in posts]
    texts = [p["text"] for p in items]
    steps = []
    with tempfile.TemporaryDirectory(prefix="tb-confirmed-") as tmp:
        notifier = RecordingNotifier() if alerts else None
        run = SequenceRun(Path(tmp), texts, follow=follow, qoil=context == "long_qoil", notifier=notifier)
        try:
            seen: set[str] = set()
            stops: dict[str, str] = {}
            for i, p in enumerate(items):
                if p.get("restart"):
                    run.restart(p.get("follow", "keep"))
                bid = p.get("bid", p.get("market"))
                ask = p.get("ask", p.get("market"))
                if bid is not None:
                    run.service.config.mock.quotes["TLT"] = MockQuote(bid=bid, ask=ask)
                if p.get("submit"):
                    run.broker.script_next_submit(p["submit"], quantity=p.get("submit_quantity"))
                if p.get("halt"):
                    run.config.paths.halt_file.write_text("invented halt\n", encoding="utf-8")
                sent_before = len(notifier.sent) if notifier else 0
                publish = run.service._publish_mock_quotes
                if p.get("stale_quote"):
                    age = timedelta(seconds=p["stale_quote"])
                    run.service._publish_mock_quotes = lambda at, _p=publish, _a=age: _p(at - _a)
                run.run_until(OFFSET * i + OFFSET / 2)
                if p.get("stale_quote"):
                    run.service._publish_mock_quotes = publish
                if p.get("halt"):
                    run.config.paths.halt_file.unlink()
                post = run.posts[i]
                seqs = {s["seq"] for s in run.store.signals() if s["source_id"] == post.source_id}
                rows = [a for a in run.store.signal_actions() if a["seq"] in seqs]
                new_orders = [_sig(o) for o in run.broker.all_orders() if o.broker_order_id not in seen]
                changes = []
                for o in run.broker.open_orders():
                    old = stops.get(o.broker_order_id)
                    if old is not None and old != str(o.stop_price):
                        changes.append(f"STOP {old}->{o.stop_price}")
                seen |= {o.broker_order_id for o in run.broker.all_orders()}
                stops = {o.broker_order_id: str(o.stop_price) for o in run.broker.open_orders()
                         if o.order_type.value.startswith("STP")}
                rd = run.readings.get(post.source_id)
                reading = [] if rd is None else [
                    f"{c.message_class.value}/{c.underlying.value}"
                    + (f"[{','.join(c.ambiguities)}]" if c.ambiguities else "")
                    + (f" P:{c.idea_reference}" if c.idea_reference else "")
                    for c in rd.classifications]
                targets = [] if rd is None else [
                    f"{a.action.value}->{a.idea_reference}" for a in rd.parsed.actions if a.idea_reference]
                steps.append({"text": p["text"], "options": {k: v for k, v in p.items() if k != "text"},
                              "reading": reading, "targets": targets,
                              "actions": [{"action": a["action"], "status": a["status"],
                                           "reasons": list(a["reasons"] or [])} for a in rows],
                              "orders": sorted(new_orders), "stop_changes": changes, **book(run),
                              **(_alert_view(run, notifier, sent_before) if notifier else {})})
        finally:
            run.close()
    return steps


def outcome(step: dict) -> str:
    """One cell: the orders released (and stop changes), or the holds with their reasons."""
    parts = list(step["orders"]) + list(step["stop_changes"])
    if parts:
        return "; ".join(parts)
    held = [f"{a['action']} {a['status']} {','.join(a['reasons'])}" for a in step["actions"]
            if a["status"] not in ("NO_TRADE",)]
    return "no order: " + ("; ".join(held) if held else "no trade action")
