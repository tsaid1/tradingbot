"""TEST-ONLY harness of the runtime's paper PORTFOLIO session (``paper-portfolio-1``, DECIDED 80; nothing
here is authorized to run against a broker) on a FAKE SDK session. Requires the real ``ibapi``.

``PortfolioRun`` builds the runtime exactly as a supervised session would (``runtime.app.build_service``
on a parsed ``mode = "paper"`` config, the committed portfolio mapping, a replay file the run appends
invented posts to, an INVENTED private order config naming ``paper-portfolio-1`` and its campaign
journal created once with an invented campaign balance), with the same two test seams as the
runtime-to-paper harness (``tests/r2p_harness.py``): the order session is ``OfflineTestSession`` over
the scripted fake TWS ``FakeOrderTws`` (one TLT contract, a paper account whose net liquidation is
one million USD), installed as ``ibapi.client.Connection``; and the build record's check is replaced
by one that records each call and passes. Sockets are patched to raise: no network, no broker. Every
wall clock the code under test and the fake read is set to ``start`` and flows from there.

Like the runtime-to-paper harness since its correction 2, nothing here depends on the machine's
load: the order sessions wait the PRODUCT's own request timeout (``PRODUCT_REQUEST_TIMEOUT``), and a
cycle that decides a post is PINNED: from the end of its first read of the execution quote (this
route has no index read) to the end of the cycle every wall clock stands still (``_clock.pause``;
monotonic time and every wait run on, so the quote's ages stay real). No product limit is touched;
``PortfolioRun(pin_decisions=False)`` runs a deciding cycle on the flowing clock.

THE PRODUCT'S TIMINGS (brief PF2, as ``tests/r2p_harness.py`` since the runtime correction 3):
``PortfolioRun(product_timings=True)`` builds the order session with every timing the product's own
(``PRODUCT_TIMINGS``: ``PaperOrderSession``'s defaults, as ``runtime.paper.build_broker`` builds it:
each quote read waits its one-second settle, every acknowledgement, cancel and request wait its
own); with ``pin_decisions=False`` the clock flows through every decision.
"""
from __future__ import annotations

import contextlib
import inspect
import os
import socket
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from typing import Self

import _clock
import ibapi.client
from _ibkr_fake_tws import PAPER
from _ibkr_fake_tws_orders import TLT_CON_ID, FakeOrderTws, all_day_hours
from _ibkr_paper_testing import OfflineTestSession
from ibapi.protobuf.PlaceOrderRequest_pb2 import PlaceOrderRequest

import tradingbot.ibkr_orders.portfolio_binding as PB  # loaded before the clock shim
import tradingbot.runtime.portfolio as RP  # noqa: F401 - loaded before the clock shim
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.portfolio import init_portfolio_journal
from tradingbot.ibkr_orders.session import PaperOrderSession
from tradingbot.runtime import mock_multi_asset as M
from tradingbot.runtime import paper as P
from tradingbot.runtime.app import build_service
from tradingbot.runtime.config import parse_config
from tradingbot.source_events import Provenance, SourcePost

EXPERIMENT = "paper-portfolio-1"
CAMPAIGN_BALANCE = Decimal(1000000)  # invented: the fake's net liquidation
# Wednesday 16 December 2026, 10:00 New York (UTC-5): inside regular hours.
START = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
# The fake quotes TLT at 88.10 / 88.12. Invented posts around it (explicit entries at the ask).
OPEN_A = "We are now long $TLT at 88.12. Stop 85.50."
RAISE_A = "Raising our $TLT stop to 86.40."
ADD_A = "Adding to our $TLT long here at 88.12."
REDUCE_A = "Selling half of our $TLT long at 88.10."
CLOSE = "Closing our $TLT long at 88.10."
OPEN_B = "We are now long $TLT at 88.12. Stop 86.90. Target 92.00."
RAISE_B = "Raising our $TLT stop to 87.10."
# The gateway's own caps are not the size here (the broker's balance is): wide enough that they
# never bind before the experiment's rule (the owner sets these in his runtime config).
POLICY = {**M.POLICY, "quantity": 1, "quantity_per_add": 1, "max_notional_usd": "1000000",
          "max_instrument_exposure_usd": "1000000", "max_aggregate_exposure_usd": "1000000",
          "max_quote_age_seconds": 5}
CYCLE = 5.0
# The order session's own default request timeout (the product's, never widened here; as
# tests/r2p_harness.py since the connection's correction 2)
PRODUCT_REQUEST_TIMEOUT = inspect.signature(PaperOrderSession.__init__).parameters[
    "request_timeout"].default
# EVERY timing of the order session as the product builds it (PaperOrderSession's own defaults)
PRODUCT_TIMINGS = {name: p.default for name, p in inspect.signature(
    PaperOrderSession.__init__).parameters.items() if p.default is not inspect.Parameter.empty}


def _no_network(*args, **kwargs):
    raise AssertionError("network access attempted in an offline paper run")


class PortfolioRun:
    """One run: its own folder, fake TWS, campaign journal, state directory and service."""

    def __init__(self, root: str | Path, *, start: datetime = START, autofill: bool = True,
                 tws: FakeOrderTws | None = None,
                 campaign_balance: Decimal = CAMPAIGN_BALANCE, pin_decisions: bool = True,
                 product_timings: bool = False) -> None:
        self.root = Path(root)
        self.pin_decisions = pin_decisions
        self.product_timings = product_timings  # every order-session timing the product's own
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
            self.tws = tws or FakeOrderTws()
            self.tws.server_version = 226
            self.tws.liquid_hours = all_day_hours(start)
            self.tws.autofill = autofill
            place = self.tws.on["PLACE_ORDER"]

            def place_a_copy(s, conn, req):  # the fake amends its stored order in place: the
                copy = PlaceOrderRequest()  # frame as sent stays in ``tws.requests`` unchanged
                copy.CopyFrom(req)
                place(s, conn, copy)

            self.tws.on["PLACE_ORDER"] = place_a_copy
            self._set(ibapi.client, "Connection", self.tws.connection_factory)
            self.build_checks: list[str] = []  # the build record's check: recorded, passed
            self._set(P, "build_problem", lambda cfg: self.build_checks.append(
                cfg.experiment.name))
            self.posts = self.root / "posts.jsonl"
            self.posts.write_text("", encoding="utf-8")
            os.chmod(self.posts, 0o600)  # the replay file: the user's own, not readable by others
            self.raw = {"mode": "paper",
                        "paths": {"state_dir": str(self.root / "state"),
                                  "halt_file": str(self.root / "HALT"),
                                  "mapping_file": str(P.PORTFOLIO_MAPPING_FILE)},
                        "source": {"kind": "replay", "file": str(self.posts)},
                        "service": dict(M.SERVICE), "policy": dict(POLICY),
                        "execution": {**M.EXECUTION, "expected_account": PAPER},
                        "paper": {"order_config": str(self.order_config())}}
            self.config = parse_config(self.raw, base=self.root)
            cfg = load_order_config(self.config.paper.order_config)
            # what scripts/ibkr_paper_init_journal.py does once, by hand, for the campaign
            init_portfolio_journal(cfg.state_dir, cfg.experiment, cfg.connection.masked_account(),
                                   campaign_balance)
            self.order_state = cfg.state_dir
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
        sid = str(8300 + self._n)
        now = self.clock()
        post = SourcePost(source_id=sid, post_id=sid, revision=1, author_id=M.AUTHOR,
                          verified_author=True, text=text, text_complete=True,
                          published_at=now - timedelta(seconds=age), received_at=now,
                          provenance=Provenance.LIVE_API_USER_CONTEXT)
        with self.posts.open("a", encoding="utf-8") as fh:
            fh.write(post.model_dump_json() + "\n")
        self._posted = True
        return sid

    def cycle(self):
        """One cycle; a cycle that decides a post is pinned (see the module doc)."""
        posted, self._posted = self._posted, False
        if not (posted and self.pin_decisions):
            return self.service.run_once()
        with self.pinned_decision():
            return self.service.run_once()

    @contextlib.contextmanager
    def pinned_decision(self):
        """From the end of the next read of the execution quote to the end of this block, every
        wall clock stands still (the binding's ``quote`` returns, then the clock pauses)."""
        b = self.broker
        read = b.quote

        def read_then_pause(contract):
            try:
                return read(contract)
            finally:
                _clock.pause()

        b.quote = read_then_pause
        try:
            yield
        finally:
            del b.quote  # the binding's own method again
            _clock.resume()

    def cycles(self, n: int, every: float = CYCLE) -> None:
        for _ in range(n):
            self.advance(every)
            self.cycle()

    def restart(self) -> None:
        """The process stops (the order session disconnects; nothing is cancelled) and starts
        again on the same state directory, campaign journal and fake TWS."""
        self.service.close()
        self.service = None
        self.start_service()

    def drop(self) -> None:
        """TWS closes the socket (a daily restart, a network loss): the session is lost."""
        self.tws.drop()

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
    def broker(self) -> PB.PortfolioPaperBroker:
        return self.service.broker

    @property
    def session(self):
        return self.service.broker._s

    def decisions(self) -> list[dict]:
        return [{"action": a["action"], "status": a["status"], "reasons": list(a["reasons"]),
                 "order_ref": a["order_ref"], "mapping_reason": a["mapping_reason"]}
                for a in self.service.store.signal_actions()
                if a["action"] not in (None, "NO_TRADE")]

    def last_decision(self) -> dict:
        return self.decisions()[-1]

    def ledger(self) -> dict[str, int]:
        return {p.idea_id: int(p.quantity) for p in self.service.coordinator.ledger()}

    def ideas(self) -> dict[str, tuple[int, str | None, str | None]]:
        return {p.idea_id: (int(p.quantity), p.stop_price, p.protection)
                for p in self.service.coordinator.store.positions()}

    def broker_position(self) -> int:
        return sum(int(Decimal(q)) for _, _, con, q in self.tws.positions if con == TLT_CON_ID)

    def working(self) -> list[tuple[str, str, str, int, str]]:
        """Every working order at the fake broker: (ref, action, type, quantity, tif)."""
        return sorted((fo.order.orderRef, fo.order.action, fo.order.orderType,
                       int(Decimal(fo.order.totalQuantity)), fo.order.tif)
                      for fo in self.tws.orders.values() if fo.working)

    def open_exceptions(self) -> list[str]:
        return sorted({e.kind for e in self.service.coordinator.store.exceptions(open_only=True)})

    def stop_order(self, entry_ref: str):
        """The fake's working stop child of the entry with the core's reference ``entry_ref``."""
        return next(fo for fo in self.tws.orders.values() if fo.working
                    and fo.order.orderRef.endswith(f"{entry_ref}.STP"))

    def journal_lines(self) -> list[dict]:
        import json

        from tradingbot.ibkr_orders.counter import journal_paths
        path, _ = journal_paths(self.order_state, EXPERIMENT)
        return [json.loads(line) for line in path.read_text().splitlines()]
