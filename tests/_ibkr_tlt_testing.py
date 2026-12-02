"""Shared fixtures of the repeatable TLT session's SDK tests (the fake transport; no socket)."""
from __future__ import annotations

import socket
import threading
import time
from datetime import UTC, date, datetime

import pytest

pytest.importorskip("ibapi")

import _clock
import ibapi.client
from _ibkr_fake_tws_orders import all_day_hours
from _ibkr_fake_tws_tlt import FakeTltTws
from _ibkr_paper_testing import OfflineTestSession
from test_ibkr_paper_orders_pure import PAPER, write_cfg

from tradingbot.ibkr_orders import caps as C
from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders import tlt_session as T
from tradingbot.ibkr_orders.config import load_order_config
from tradingbot.ibkr_orders.counter import init_journal

MIDDAY = datetime(2026, 11, 11, 17, 0, tzinfo=UTC)  # 12:00 New York (EST), invented
DAY = "2026-11-11"
DAY_DATE = date(2026, 11, 11)


def make_tws(monkeypatch) -> FakeTltTws:
    def no_network(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    _clock.install()
    monkeypatch.setattr(_clock.ShiftedDatetime, "offset", _clock.ShiftedDatetime.offset)
    _clock.set_now(MIDDAY)
    server = FakeTltTws()
    server.server_version = 226
    server.liquid_hours = all_day_hours(MIDDAY)
    server.clock = {"now": MIDDAY}  # the runner's wall clock (start rules, P4's hour)
    monkeypatch.setattr(ibapi.client, "Connection", server.connection_factory)
    monkeypatch.setattr(X, "PaperOrderSession", OfflineTestSession)
    # the acknowledgement window: wider than the shared 0.4 s, so that a loaded machine does not
    # turn a pass into "not acknowledged by callback" (seen once in a parallel run)
    import _ibkr_paper_testing
    monkeypatch.setitem(_ibkr_paper_testing.FAST, "ack_timeout", 1.5)
    for name, value in (("READ_BACK_WAIT_SECONDS", 0.05), ("POLL_SECONDS", 0.05),
                        ("FILL_TIMEOUT_SECONDS", 1.5), ("PROTECTION_SETTLE_SECONDS", 2.0),
                        ("POSITION_SETTLE_SECONDS", 1.0), ("RECONCILE_SETTLE_SECONDS", 1.5),
                        ("QUOTE_RETRY_SECONDS", 0.6), ("CLOSE_WAIT_SECONDS", 0.4)):
        monkeypatch.setattr(X, name, value)
    monkeypatch.setattr(X, "_wall_clock", lambda: server.clock["now"])
    for name, value in (("CHILD_OBSERVE_SECONDS", 0.3), ("RECONNECT_PAUSE_SECONDS", 0.05),
                        ("HOLD_SECONDS", 0.8), ("FIRE_WAIT_SECONDS", 1.2),
                        ("P8_INTERVAL_SECONDS", 0.12), ("P8_TOLERANCE_SECONDS", 0.5),
                        ("CANCEL_ANSWER_WAIT_SECONDS", 0.3)):
        monkeypatch.setattr(T, name, value)
    words: list[str] = []
    server.words = words  # the owner's words at the terminal, in order
    server.asked: list[str] = []

    def ask(prompt: str) -> str:
        server.asked.append(prompt)
        hook = getattr(server, "on_ask", None)
        if hook is not None:
            hook(prompt)
        return words.pop(0) if words else ""

    monkeypatch.setattr(T, "_ask", ask)
    return server


def make_cfg(tmp_path) -> str:
    root = tmp_path / "tlt"
    root.mkdir(exist_ok=True)
    return write_cfg(root, orders="paper-tlt-session")


def init(path, plan, day: date = DAY_DATE) -> None:
    cfg = load_order_config(path)
    init_journal(cfg.state_dir, C.daily_caps(cfg.experiment, day),
                 cfg.connection.masked_account(), plan=TP.plan_header(day, plan))


def step(path, name: str, plan, *, day: str = DAY) -> dict:
    ev, file = T.run_step(name, path, session_date=day, probes=",".join(plan))
    text = file.read_text()
    assert PAPER not in text  # masked account only
    return ev


def ready(tws, path, plan) -> None:
    """The journal with its plan; the refusal check (Read-Only ON); the lookups."""
    init(path, plan)
    tws.api_settings["readOnlyApi"] = True
    ev = step(path, "session-refusal", plan)
    assert ev["passed"], ev
    tws.api_settings["readOnlyApi"] = False
    ev = step(path, "session-lookups", plan)
    assert ev["passed"], (ev.get("result"), ev.get("why_failed"))


def placed(tws) -> int:
    return tws.count("PLACE_ORDER")


def later(cond, action, timeout: float = 10.0) -> threading.Thread:
    """Run ``action`` once ``cond()`` holds (a broker event at a moment of the probe)."""
    def run() -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                action()
                return
            time.sleep(0.01)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def evidence(path, name: str) -> dict | None:
    cfg = load_order_config(path)
    return T._read_json(T.evidence_path(cfg, DAY_DATE, name))
