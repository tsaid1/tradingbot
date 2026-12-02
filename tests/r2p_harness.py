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
"""
from __future__ import annotations

import contextlib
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
from tradingbot.runtime import mock_multi_asset as M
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


def _no_network(*args, **kwargs):
    raise AssertionError("network access attempted in an offline paper run")


class PaperRun:
    """One run: its own folder, fake TWS, order journal, state directory and service."""

    def __init__(self, root: str | Path, *, start: datetime = START, autofill: bool = True,
                 tws: FakeSpxTws | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._undo: list[tuple[object, str, object]] = []
        self._offset = _clock.ShiftedDatetime.offset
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
                        "source": {"kind": "replay", "file": str(self.posts)},
                        "service": dict(M.SERVICE), "policy": dict(POLICY),
                        "execution": {**M.EXECUTION, "expected_account": PAPER},
                        "paper": {"order_config": str(self.order_config())}}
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
        s = OfflineTestSession(cfg)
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
        return sid

    def cycle(self):
        return self.service.run_once()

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
