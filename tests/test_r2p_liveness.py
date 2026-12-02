"""LIVENESS of a paper session (correction round 2, the review of 9b41e1f, before any session item
2), SDK-free, as the owner runs the scripts (subprocess). There is no background thread: the exits
are watched only while ``scripts/run_service.py`` runs its cycles. So paper mode refuses ``--once``
before anything is built, and the runbook runs the heartbeat watchdog (``scripts/tb_watchdog.py``)
as a separate process with its staleness alert in the session's watched channels; this file runs
the watchdog exactly as the runbook gives it, on an INVENTED paper runtime config. No session, no
socket, no private file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from runtime_harness import required_toml

REPO = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
WATCHDOG = ["scripts/tb_watchdog.py", "--max-age", "30"]  # the runbook's command (docs/RUNTIME.md)


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], check=False, capture_output=True, text=True,
                          env=ENV, cwd=REPO, timeout=120)


def paper_config(tmp_path: Path) -> Path:
    """An invented paper runtime config (its order config is never read here)."""
    posts = tmp_path / "posts.jsonl"
    posts.write_text("")
    os.chmod(posts, 0o600)
    p = tmp_path / "paper_runtime.toml"
    p.write_text(
        'mode = "paper"\n[paths]\nstate_dir = "state"\nhalt_file = "HALT"\n'
        f'mapping_file = "{REPO / "config" / "paper_runtime_1_sp500.toml"}"\n'
        f'[source]\nkind = "replay"\nfile = "{posts}"\n'
        f'[paper]\norder_config = "{tmp_path / "paper_orders.toml"}"\n' + required_toml())
    return p


def test_once_is_refused_in_paper_mode_before_anything_is_built(tmp_path):
    out = run("scripts/run_service.py", "--config", str(paper_config(tmp_path)), "--once")
    assert out.returncode == 2 and "--once never runs in paper mode" in out.stderr, out.stderr
    assert not (tmp_path / "state").exists()  # no service, no session, no state


def test_the_watchdog_alerts_a_stale_paper_heartbeat_through_the_sessions_channels(tmp_path):
    cfg = paper_config(tmp_path)
    state = tmp_path / "state"
    missing = run(*WATCHDOG, "--config", str(cfg))
    assert missing.returncode == 1, missing.stderr
    assert json.loads(missing.stdout)["notified"] == "HEARTBEAT_STALE"
    assert "HEARTBEAT_STALE" in (state / "notifications.log").read_text()
    assert "HEARTBEAT_STALE" in (state / "alerts.jsonl").read_text()
    beat = {"at": datetime.now(UTC).isoformat(), "mode": "paper"}
    (state / "heartbeat.json").write_text(json.dumps(beat))
    fresh = run(*WATCHDOG, "--config", str(cfg))
    assert fresh.returncode == 0 and json.loads(fresh.stdout)["notified"] == "HEARTBEAT_RESTORED"
    beat["at"] = (datetime.now(UTC) - timedelta(seconds=31)).isoformat()  # a hung service
    (state / "heartbeat.json").write_text(json.dumps(beat))
    hung = run(*WATCHDOG, "--config", str(cfg))
    assert hung.returncode == 1 and json.loads(hung.stdout)["stale"] is True


def test_the_watchdog_never_loads_the_order_package_or_the_broker_sdk(tmp_path):
    cfg = paper_config(tmp_path)
    code = ("import runpy, sys\n"
            f"sys.argv = ['tb_watchdog.py', '--config', {str(cfg)!r}, '--max-age', '30']\n"
            "try:\n    runpy.run_path('scripts/tb_watchdog.py', run_name='__main__')\n"
            "except SystemExit:\n    pass\n"
            "print(sorted(m for m in sys.modules\n"
            "             if m.startswith(('tradingbot.ibkr_orders', 'ibapi'))))\n")
    out = run("-c", code)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "[]"
