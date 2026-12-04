"""paper-portfolio-1 (the review's round 5, C12): a shadow-mode lockout never imports the order package."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The owner's C12 added three delegating lines to runtime/service.py: the lockout's reason, the
# text of the core's record and the alert. They run at ANY lockout, in any mode, and the alert's
# every cycle while locked out. Since round 1 runtime/paper.py imports the order package inside its
# functions for paper mode only. This test runs a shadow service in a SUBPROCESS under an import
# hook that refuses (and records) any import of ``tradingbot.ibkr_orders``, as
# tests/test_shadow_no_order_import_sdk.py does for the shadow lifecycle: the session is opened,
# TWS restarts and reports ANOTHER account, the reconnect's identity check fails and the service
# locks itself out, then runs further cycles with the lockout's alert open. Nothing of the order
# package may be imported or loaded. The fake transport only; no socket; invented data.
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("ibapi")

ROOT = Path(__file__).resolve().parents[1]

DRIVER = textwrap.dedent(r'''
    import importlib.abc, json, os, socket, stat, sys, time
    sys.path.insert(0, sys.argv[4])  # this checkout's src/ (the interpreter runs isolated, -I)
    ATTEMPTS = []

    class OrderPackageGuard(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name == "tradingbot.ibkr_orders" or name.startswith("tradingbot.ibkr_orders."):
                ATTEMPTS.append(name)
                raise ImportError(f"order package import refused in shadow mode: {name}")
            return None

    sys.meta_path.insert(0, OrderPackageGuard())

    def no_network(*a, **k):
        raise AssertionError("network access attempted")

    socket.socket.connect = no_network
    socket.create_connection = no_network
    folder, tests = sys.argv[1], sys.argv[2]
    sys.path.insert(0, tests)
    import _ibkr_fake_tws as F  # the fake transport only
    import ibapi.client
    sys.path.remove(tests)

    tws = F.FakeTws()
    ibapi.client.Connection = tws.connection_factory
    tws.on["REQ_MKT_DATA"] = lambda s, c, r: None

    import tradingbot.ibkr.environment as env  # the two local probes: no TWS runs here
    env.confirm_paper_profile = lambda path, user: {"stub": "profile"}
    env.confirm_listener = lambda port, user: {"stub": "listener"}

    from datetime import UTC, datetime
    from tradingbot.execution.sim_broker import SimClock
    from tradingbot.runtime.app import build_service
    from tradingbot.runtime.config import parse_config
    from tradingbot.runtime.operator_actions import OperatorQueue

    d = os.path.join(folder, "private")
    os.makedirs(d, mode=0o700)
    paper = os.path.join(d, "paper.toml")
    with open(paper, "w") as f:
        f.write('mode = "paper"\nhost = "127.0.0.1"\nport = 7497\nclient_id = 7\n'
                f'account = "{F.PAPER}"\ntws_profile_ini = "/Users/someone/Jts/jts.ini"\n'
                'tws_os_user = "someone"\nread_only_check = "config-read"\n')
    os.chmod(paper, stat.S_IRUSR | stat.S_IWUSR)
    posts = os.path.join(folder, "posts.jsonl")
    open(posts, "w").close()
    raw = {
        "mode": "shadow",
        "paths": {"state_dir": os.path.join(folder, "state"),
                  "halt_file": os.path.join(folder, "HALT"),
                  "mapping_file": sys.argv[3]},
        "source": {"kind": "replay", "file": posts, "compression": 1.0},
        "service": {"cadence_seconds": 5, "max_backoff_seconds": 10, "failure_alert_after": 3,
                    "stuck_after_seconds": 60},
        "policy": {"quantity": 1, "quantity_per_add": 1, "max_price_deviation_pct": "1.0",
                   "max_spread_pct": "1.0", "max_notional_usd": "2000",
                   "max_signal_age_seconds": 90, "max_quote_age_seconds": 30,
                   "max_instrument_exposure_usd": "2000", "max_aggregate_exposure_usd": "10000"},
        "execution": {"expected_account": "SIM-SHADOW-0001", "max_submit_attempts": 2,
                      "settle_seconds": 10, "exit_no_trace_lookups": 3,
                      "max_intent_age_seconds": 120, "max_exit_intent_age_seconds": 120,
                      "lookup_horizon_seconds": 21600, "confirm_attempts": 3,
                      "confirm_wait_seconds": 0},
        "shadow": {"paper_config": paper},
    }
    config = parse_config(raw, base=__import__("pathlib").Path(folder))
    OperatorQueue.initialise(config.operator_db)
    clock = SimClock(datetime(2026, 6, 1, 14, 0, tzinfo=UTC))  # Monday, US regular session
    service = build_service(config, clock=clock.now)  # the production session factory
    broker = service.broker
    for _ in range(20):
        service.run_once()
        clock.advance(5)
        if broker.connected():
            break
    connected = broker.connected()
    tws.managed_accounts = F.OTHER_PAPER  # TWS restarts logged in to ANOTHER account
    tws.drop()
    time.sleep(0.2)
    locked = None
    for cycle in range(40):
        service.run_once()
        clock.advance(5)
        if locked is None and any(e["event"] == "BROKER_IDENTITY_LOCKOUT"
                                  for e in service.store.events()):
            locked = cycle
        if locked is not None and cycle - locked >= 4:  # cycles with the lockout's alert open
            break
    events = service.store.events()
    alerts = sorted(a["key"] for a in service.store.alerts(open_only=True))
    service.close()
    print(json.dumps({
        "attempts": ATTEMPTS,
        "loaded": sorted(m for m in sys.modules if m.startswith("tradingbot.ibkr_orders")),
        "connected_first": connected,
        "lockouts": [e["detail"].get("reason") for e in events
                     if e["event"] == "BROKER_IDENTITY_LOCKOUT"],
        "cycles_after": None if locked is None else cycle - locked,
        "alerts": alerts,
    }))
''')


def test_a_shadow_mode_lockout_imports_no_module_of_the_order_package(tmp_path):
    script = tmp_path / "driver.py"
    script.write_text(DRIVER)
    work = tmp_path / "run"
    work.mkdir()
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "HOME": str(tmp_path)}
    env.pop("TRADINGBOT_BLOCK_IBAPI", None)
    r = subprocess.run(
        [sys.executable, "-I", "-B", str(script), str(work), str(ROOT / "tests"),
         str(ROOT / "config" / "instrument_mapping.toml"), str(ROOT / "src")],
        env=env, capture_output=True, text=True, check=False, timeout=300, cwd=tmp_path)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["connected_first"] and out["lockouts"] == ["IDENTITY_CHECK_FAILED"], out
    assert out["cycles_after"] == 4 and "BROKER:IDENTITY" in out["alerts"], out
    assert out["attempts"] == [] and out["loaded"] == [], out
