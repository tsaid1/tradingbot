"""TEST-ONLY harness of the runtime in mode "paper" on a FAKE SDK session (R2P; nothing here is
authorized to run against a broker). Requires the real ``ibapi``.

``PaperRun`` builds the runtime exactly as a supervised session would (``runtime.app.build_service``
on a parsed ``mode = "paper"`` config, the committed paper mapping, a replay file the run appends
invented posts to), with TWO test seams: the order session is ``OfflineTestSession``
(``tests/_ibkr_paper_testing.py``: the production ``PaperOrderSession`` with the local profile check
stubbed and its clock pinnable) over the scripted fake TWS ``FakeSpxTws``
(``tests/_ibkr_fake_tws_spx.py``), installed as ``ibapi.client.Connection``; and the build record's
check (``runtime.paper.build_problem``, which needs a recorded full suite of a clean checkout) is
replaced by one that records each call and passes (``build_checks``; the check itself is tested in
``tests/test_r2p_build_record.py``). Sockets are patched to
raise: no network, no broker. The order config is INVENTED (never the owner's private file). Every
wall clock the code under test and the fake read is set to ``start`` (``tests/_clock.py``) and
flows from there; ``advance`` jumps it forward.

THE DECISIONS PINNED (correction round 2, section E): in the lead's whole suite on a heavily loaded
machine one opening was REJECTED. The product was right: the process stalled past the opening's
send deadline (the execution quote's older side plus its age limit) between the decision's last
read and the frame, or a read of the order session answered after the tests' short request
timeout; either refuses the opening before any frame. So the session's reads wait the product's
own request timeout (``PRODUCT_REQUEST_TIMEOUT``), and a cycle that decides a post (one ``post``
since the last cycle) is pinned: from the end of its first index read to the end of the cycle
every wall clock stands still (``_clock.pause``; monotonic time and every wait run on). The ages
measured during the reads stay as real as before; the deadline checks after them no longer depend
on the machine's load. No product limit is touched. ``PaperRun(pin_decisions=False)`` runs a
decision unpinned, and ``tests/test_r2p_end_to_end.py`` keeps the rejection with an explicit
stall.

THE PRODUCT'S TIMINGS (correction round 3; the review of e797369, section 7: the pin hides any
check that measures wall time inside a deciding cycle). ``PaperRun(product_timings=True)`` builds
the order session with every timing the product's own (``PRODUCT_TIMINGS``: the session's
defaults, as ``runtime.paper.build_broker`` builds it) and keeps the binding's own index window;
with ``pin_decisions=False`` the clock flows through every decision
(``tests/test_r2p_production_timings.py``).

OPERATOR-AUTHORED LINES (the owner's DECIDED 89 and 91). ``PaperRun(instructions="operator")`` runs
an operator session (``[paper] instructions = "operator"``; the default "live" is as before), and
``write`` appends a line with the ONE writer itself (``runtime.operator_lines.append_line``, the
function ``scripts/paper_operator_line.py`` runs), in this process, so its stamp is the run's
clock (``_clock`` points that module's ``datetime`` at it, as every product module's).
"""
from __future__ import annotations

import contextlib
import inspect
import os
import socket
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from typing import Self

import _clock
import ibapi.client
from _ibkr_fake_tws import PAPER
from _ibkr_fake_tws_orders import all_day_hours
from _ibkr_fake_tws_spx import FakeSpxTws
from _ibkr_paper_testing import FAST, OfflineTestSession

import tradingbot.ibkr_orders.runtime_binding as RB  # loaded before the clock shim
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import init_journal
from tradingbot.ibkr_orders.session import PaperOrderSession
from tradingbot.runtime import mock_multi_asset as M
from tradingbot.runtime import operator_lines as O
from tradingbot.runtime import paper as P
from tradingbot.runtime.app import build_service
from tradingbot.runtime.config import parse_config
from tradingbot.source_events import Provenance, SourcePost

EXPERIMENT = "paper-runtime-1"
# Wednesday 16 December 2026, 10:00 New York (UTC-5): inside the setup's regular hours, after the
# paper mapping's approval time.
START = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
# The fake's index prints 6800.25; SPY 680.10 / 680.12. Invented levels around them.
ENTRY_TEXT = "We are now long $SPX, 6800 now. Stop 6650. Target 6950."
STOP_MOVE_TEXT = "Moving our $SPX stop to 6700."
CLOSE_TEXT = "Closing our $SPX long."
EXPLICIT_TEXT = "We are now long $SPX at 6800. Stop 6650. Target 6950."
POLICY = {**M.POLICY, "quantity": 1, "quantity_per_add": 1, "max_notional_usd": "1000",
          "max_quote_age_seconds": 5}
CYCLE = 5.0  # seconds between cycles, as the mock values' cadence
# The order session's own default request timeout (the product's, never widened here)
PRODUCT_REQUEST_TIMEOUT = inspect.signature(PaperOrderSession.__init__).parameters[
    "request_timeout"].default
# EVERY timing of the order session as the product builds it (``runtime.paper.build_broker``
# passes none: ``PaperOrderSession``'s own defaults): its stream window and settle, its
# acknowledgement, cancel, request, quote, connect, reconcile and shutdown waits
PRODUCT_TIMINGS = {name: p.default for name, p in inspect.signature(
    PaperOrderSession.__init__).parameters.items() if p.default is not inspect.Parameter.empty}


def _no_network(*args, **kwargs):
    raise AssertionError("network access attempted in an offline paper run")


class PaperRun:
    """One run: its own folder, fake TWS, order journal, state directory and service."""

    def __init__(self, root: str | Path, *, start: datetime = START, autofill: bool = True,
                 tws: FakeSpxTws | None = None, pin_decisions: bool = True,
                 product_timings: bool = False, instructions: str = "live",
                 source: dict | None = None) -> None:
        self.root = Path(root)
        self.pin_decisions = pin_decisions
        # correction round 3: every order-session timing the product's own (PRODUCT_TIMINGS) and
        # the binding's index window the product's own (RB.INDEX_STREAM_SECONDS), not the tests'
        self.product_timings = product_timings
        self._posted = False  # a post appended since the last cycle: that cycle decides it
        self.root.mkdir(parents=True, exist_ok=True)
        self._undo: list[tuple[object, str, object]] = []
        self._offset = _clock.ShiftedDatetime.offset
        self._paused = _clock.ShiftedDatetime.paused
        self.sessions: list = []
        self.service = None
        self._n = 0
        try:
            for name in ("connect", "connect_ex"):
                self._set(socket.socket, name, _no_network)
            self._set(socket, "create_connection", _no_network)
            _clock.install()
            _clock.set_now(start)
            self.tws = tws or FakeSpxTws()
            self.tws.server_version = 226
            self.tws.liquid_hours = all_day_hours(start)
            self.tws.autofill = autofill
            self._set(ibapi.client, "Connection", self.tws.connection_factory)
            # the index read's window as the session's own (FAST); the fake prints at once
            if not product_timings:
                self._set(RB, "INDEX_STREAM_SECONDS", FAST["stream_seconds"])
            self.build_checks: list[str] = []  # the build record's check: recorded, passed
            self._set(P, "build_problem", lambda cfg: self.build_checks.append(
                cfg.experiment.name))
            self.posts = self.root / "posts.jsonl"
            self.posts.write_text("", encoding="utf-8")
            os.chmod(self.posts, 0o600)  # the replay file: the user's own, not readable by others
            self.raw = {"mode": "paper",
                        "paths": {"state_dir": str(self.root / "state"),
                                  "halt_file": str(self.root / "HALT"),
                                  "mapping_file": str(REPO / "config" / "paper_runtime_1_sp500.toml")},
                        "source": source or {"kind": "replay", "file": str(self.posts)},
                        "service": dict(M.SERVICE), "policy": dict(POLICY),
                        "execution": {**M.EXECUTION, "expected_account": PAPER},
                        "paper": {"order_config": str(self.order_config())}}
            if instructions != "live":  # the default config is exactly as before
                self.raw["paper"]["instructions"] = instructions
            self.config = parse_config(self.raw, base=self.root)
            cfg = load_order_config(self.config.paper.order_config)
            # what scripts/ibkr_paper_init_journal.py does once, by hand, for the experiment
            init_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account())
            self.start_service()
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------------ set-up
    def _set(self, obj, name: str, value) -> None:
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def order_config(self) -> Path:
        """An INVENTED private order config: it names the experiment only."""
        state = self.root / "orders-state"
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        p = self.root / "paper_orders.toml"
        p.write_text("\n".join([
            'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
            f'account = "{PAPER}"', 'tws_profile_ini = "/Users/someone/Jts/jts.ini"',
            'tws_os_user = "someone"', 'read_only_check = "config-read"',
            f'orders = "{EXPERIMENT}"', f'state_dir = "{state}"']) + "\n")
        os.chmod(p, 0o600)
        return p

    def _session(self, cfg):
        # the session's reads wait the PRODUCT's own request timeout (PaperOrderSession's default),
        # not the tests' shorter one: a read answered late on a loaded machine refused an opening
        # before any frame (section E); every other test timing stays short (FAST)
        s = OfflineTestSession(cfg, **(PRODUCT_TIMINGS if self.product_timings
                                       else {"request_timeout": PRODUCT_REQUEST_TIMEOUT}))
        s.test_clock = self.clock
        self.sessions.append(s)
        return s

    def start_service(self) -> None:
        """The runtime's own assembly in mode "paper" (``runtime.app.build_service``)."""
        self.notifier = M._Quiet()
        self.service = build_service(self.config, clock=self.clock, notifier=self.notifier,
                                     session_factory=self._session)

    # ------------------------------------------------------------------ driving
    @staticmethod
    def clock() -> datetime:
        return _clock.ShiftedDatetime.now(UTC)

    def advance(self, seconds: float) -> None:
        _clock.set_now(self.clock() + timedelta(seconds=seconds))

    def post(self, text: str, *, age: float = 0.0) -> str:
        """Append an invented post, published ``age`` seconds ago, received now (live)."""
        self._n += 1
        sid = str(7300 + self._n)
        now = self.clock()
        post = SourcePost(source_id=sid, post_id=sid, revision=1, author_id=M.AUTHOR,
                          verified_author=True, text=text, text_complete=True,
                          published_at=now - timedelta(seconds=age), received_at=now,
                          provenance=Provenance.LIVE_API_USER_CONTEXT)
        with self.posts.open("a", encoding="utf-8") as fh:
            fh.write(post.model_dump_json() + "\n")
        self._posted = True
        return sid

    def write(self, text: str) -> dict:
        """The owner writes an instruction with the ONE writer (an operator session): the line is
        stamped now, on the run's clock, and chained to the line before it."""
        written = O.append_line(self.posts, text)
        self._posted = True
        return written

    def delivered(self) -> None:
        """A post appended to the source by another writer (the collector's handoff, ``source=``)
        since the last cycle: that cycle decides it, pinned as after ``post``."""
        self._posted = True

    def cycle(self):
        """One cycle; a cycle that decides a post is pinned (see the module doc)."""
        posted, self._posted = self._posted, False
        if not (posted and self.pin_decisions):
            return self.service.run_once()
        with self.pinned_decision():
            return self.service.run_once()

    @contextlib.contextmanager
    def pinned_decision(self):
        """From the end of the next index read to the end of this block, every wall clock stands
        still (the binding's ``reference_quote`` returns, then the clock pauses)."""
        b = self.broker
        read = b.reference_quote

        def read_then_pause(contract):
            try:
                return read(contract)
            finally:
                _clock.pause()

        b.reference_quote = read_then_pause
        try:
            yield
        finally:
            b.reference_quote = read
            _clock.resume()

    def cycles(self, n: int, every: float = CYCLE) -> None:
        for _ in range(n):
            self.advance(every)
            self.cycle()

    def restart(self) -> None:
        """The process stops (the order session disconnects; nothing is cancelled) and starts
        again on the same state directory, journal and fake TWS."""
        self.service.close()
        self.service = None
        self.start_service()

    def close(self) -> None:
        try:
            if self.service is not None:
                self.service.close()
        finally:
            self.service = None
            for s in self.sessions:
                with contextlib.suppress(Exception):  # already disconnected
                    s.disconnect()
            _clock.ShiftedDatetime.offset = self._offset
            _clock.ShiftedDatetime.paused = self._paused
            while self._undo:
                obj, name, value = self._undo.pop()
                setattr(obj, name, value)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ reading
    @property
    def broker(self):
        return self.service.broker

    @property
    def session(self):
        return self.service.broker._s

    def frames(self) -> list[dict]:
        return [frame_record(r) for r in self.tws.placed()]

    def decisions(self) -> list[dict]:
        return [{"action": a["action"], "status": a["status"], "reasons": list(a["reasons"]),
                 "order_ref": a["order_ref"], "mapping_reason": a["mapping_reason"]}
                for a in self.service.store.signal_actions()
                if a["action"] not in (None, "NO_TRADE")]

    def journal(self) -> list[tuple[str, str | None]]:
        return [(e.event, e.order_ref) for e in self.service.coordinator.store.journal()]

    def protection(self) -> list[str]:
        return [p.protection for p in self.service.coordinator.store.positions()]

    def ledger(self) -> list[int]:
        return [int(p.quantity) for p in self.service.coordinator.ledger()]

    def broker_position(self) -> int:
        return sum(int(p.quantity) for p in self.broker.positions())

    def working(self) -> list[tuple[str, str, str | None]]:
        return [(o.order_ref, o.status.value, None if o.condition is None else
                 f"{o.condition.direction.value} {o.condition.trigger_price}")
                for o in self.broker.open_orders()]

    def open_exceptions(self) -> list[str]:
        return sorted({e.kind for e in self.service.coordinator.store.exceptions(open_only=True)})

    def submissions(self) -> int:
        return self.session.submissions_used

    def explain(self) -> str:
        """EVERYTHING about this run's decisions, in full, for an assertion that did not see what it
        expected (pytest cuts a long value; this text is never cut): every decision with every
        reason; the execution core's journal lines of its orders (the binding's refusal text in
        full, e.g. a SUBMIT_ERROR's ``error``); the service's failure events; the binding's index
        and execution-quote reads with their ages at observation; the opening's send deadline;
        the frames sent; the order session's own order events with their receipt times."""
        out = []
        decisions = self.decisions() if self.service is not None else []
        for n, d in enumerate(decisions, 1):
            out.append(f"DECISION {n}: {d['action']} {d['status']} ref {d['order_ref']} "
                       f"mapping {d['mapping_reason']}")
            out.append(f"  reasons: {d['reasons']}")
            for e in self.service.coordinator.store.journal():
                if d["order_ref"] and (e.order_ref or "").startswith(d["order_ref"]):
                    out.append(f"  journal {e.event} {e.order_ref}: {e.detail}")
        if self.service is not None:
            for e in self.service.store.events():
                if e["event"].endswith(("_FAILURE", "_FAILED")) or e["event"].startswith("PAPER_"):
                    out.append(f"EVENT {e['event']}: {e['detail']}")
            b = self.broker
            for r in b.reference_reports:
                out.append(f"INDEX READ: {r}")
            for r in b.quote_reports:
                out.append(f"QUOTE READ: {r}")
            out.append(f"OPENING DEADLINE NOW: {b.entry_deadline()}; recorded: {b._deadlines}")
            out.append(f"SUBMISSIONS USED: {self.submissions()}")
        for n, f in enumerate(self.frames(), 1):
            out.append(render_frame(n, f))
        for s in self.sessions:
            for e in s.order_events:
                if e["event"] in ("SENT_PLACE", "SENT_CANCEL", "error"):
                    out.append(f"SESSION {e}")
        return "\n".join(out)


def frame_record(req) -> dict:
    o, c = req.order, req.contract
    rec = {"order_id": req.orderId, "contract": f"{c.symbol} {c.secType} conId {c.conId}",
           "action": o.action, "quantity": o.totalQuantity, "type": o.orderType,
           "limit": o.lmtPrice if o.HasField("lmtPrice") else None, "tif": o.tif,
           "parent_id": o.parentId, "transmit": o.transmit if o.HasField("transmit") else None,
           "order_ref": o.orderRef, "oca_group": o.ocaGroup or None,
           "oca_type": o.ocaType if o.ocaGroup else None, "outside_rth": o.outsideRth,
           "conditions": [{"type": x.type, "index_con_id": x.conId, "exchange": x.exchange,
                           "is_more": x.isMore if x.HasField("isMore") else None,
                           "level": x.price, "trigger_method": x.triggerMethod}
                          for x in o.conditions]}
    if len(o.conditions):
        rec["conditions_cancel_order"] = o.conditionsCancelOrder
        rec["conditions_ignore_rth"] = o.conditionsIgnoreRth
    return rec


def render_frame(n: int, f: dict) -> str:
    cond = "; ".join(f"index conId {c['index_con_id']} {c['exchange']} "
                     f"{'>=' if c['is_more'] else '<='} {c['level']} "
                     f"(trigger method {c['trigger_method']})" for c in f["conditions"])
    return (f"FRAME {n}: PLACE_ORDER id {f['order_id']} {f['action']} {f['quantity']} "
            f"{f['contract']} {f['type']}"
            + (f" limit {f['limit']}" if f["limit"] is not None else "")
            + f" {f['tif']} parent {f['parent_id']} transmit {f['transmit']} ref {f['order_ref']}"
            + (f" group {f['oca_group']} type {f['oca_type']}" if f["oca_group"] else "")
            + (f" WHEN {cond}" if cond else "")
            + (f" conditionsCancelOrder {f['conditions_cancel_order']} "
               f"conditionsIgnoreRth {f['conditions_ignore_rth']}" if cond else ""))
