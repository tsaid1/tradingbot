"""The experiment script for the repeatable TLT session: its steps offered, its plan required, the
build record REQUIRED before every probe (refused before connecting without a passing check, by
the same mechanism as paper-test-3's order stages), abort routed to today's session, and the
experiments' own path unchanged. Offline: no socket. Invented data only."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("ibapi")

from test_ibkr_paper_build_record import _load, record, repo, runtime  # noqa: F401 - fixture
from test_ibkr_paper_orders_pure import write_cfg

from tradingbot.ibkr_orders import tlt_plan as TP
from tradingbot.ibkr_orders import tlt_session as TS
from tradingbot.ibkr_orders.config import load_order_config


@pytest.fixture
def script(monkeypatch):
    import socket

    def refuse(*a, **k):
        raise AssertionError("no socket in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return _load("ibkr_paper_experiment")


@pytest.fixture
def session_cfg(tmp_path):
    root = tmp_path / "cfg"
    root.mkdir()
    return write_cfg(root, orders="paper-tlt-session")


def today() -> str:
    return TP.new_york_date(datetime.now(UTC)).isoformat()


def test_the_script_offers_the_session_steps_beside_the_stages(script):
    assert script.SESSION_STEPS == ("session-refusal", "session-lookups", "P1", "P2", "P3", "P4",
                                    "P5", "P6", "P7", "P8", "P9")
    assert not set(script.SESSION_STEPS) & set(script.ALL_STAGES)


def test_every_probe_is_build_checked_and_the_session_checks_are_not(script, session_cfg,
                                                                     monkeypatch, tmp_path):
    checked, ran = [], []
    monkeypatch.setattr(script, "session_build_check",
                        lambda cfg: (checked.append(cfg), (None, "build: OK test"))[1])
    monkeypatch.setattr(script.TS, "run_step", lambda step, cfg, **kw: (ran.append(step), (
        {"passed": True, "step": step}, tmp_path / "ev.json"))[1])
    for step in script.SESSION_STEPS:
        checked.clear()
        assert script.main([step, "--config", str(session_cfg), "--session-date", today(),
                            "--probes", "P1"]) == 0
        assert bool(checked) is (step in TP.PROBES), step
    assert ran == list(script.SESSION_STEPS)


def test_a_probe_is_refused_without_a_build_record_before_connecting(script, session_cfg,
                                                                     monkeypatch, capsys):
    monkeypatch.setattr(script.TS, "run_step", lambda *a, **k: pytest.fail("it connected"))
    for probe in TP.PROBES:
        assert script.main([probe, "--config", str(session_cfg), "--session-date", today(),
                            "--probes", "P1"]) == 2
        err = capsys.readouterr().err
        assert "refused (nothing was sent): BUILD REFUSED" in err and "no readable record" in err


def test_a_probe_runs_only_from_the_recorded_build_of_todays_session(script, repo, session_cfg,  # noqa: F811
                                                                    tmp_path, monkeypatch,
                                                                    capsys):
    cfg = load_order_config(session_cfg)
    rec = record(repo, tmp_path, at=datetime.now(UTC) - timedelta(minutes=1))
    folder = TS.evidence_dir(cfg, TP.new_york_date(datetime.now(UTC)))
    folder.mkdir(parents=True)
    (folder / f"build-{rec['commit']}.json").write_text(json.dumps(rec))
    monkeypatch.setattr(script.BUILD, "REPO", repo)
    monkeypatch.setattr(script.BUILD, "session_window", lambda at: (
        datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=1)))
    ran = []
    monkeypatch.setattr(script.TS, "run_step", lambda step, c, **kw: (ran.append(step), (
        {"passed": True, "step": step}, tmp_path / "ev.json"))[1])
    args = ["P1", "--config", str(session_cfg), "--session-date", today(), "--probes", "P1"]
    # this process imports tradingbot from the worktree, not from the recorded checkout
    assert script.main(args) == 2
    assert "tradingbot is imported from" in capsys.readouterr().err and not ran
    monkeypatch.setattr(script.BUILD, "runtime_facts", lambda: runtime(repo))
    assert script.main(args) == 0
    assert capsys.readouterr().out.startswith(f"build: OK {rec['commit']}")
    assert ran == ["P1"]
    # another day's session folder does not hold today's record
    other = TS.evidence_dir(cfg, TP.new_york_date(datetime.now(UTC)) + timedelta(days=1))
    assert not (other / f"build-{rec['commit']}.json").exists()


def test_a_session_step_needs_its_plan_on_the_command_line(script, session_cfg, capsys):
    assert script.main(["session-refusal", "--config", str(session_cfg)]) == 2
    assert "needs --session-date" in capsys.readouterr().err


def test_abort_of_the_session_type_goes_to_todays_session(script, session_cfg, monkeypatch,
                                                         tmp_path):
    called = []
    monkeypatch.setattr(script.TS, "run_abort", lambda cfg: (called.append(cfg), (
        {"passed": True, "step": "abort"}, tmp_path / "ev.json"))[1])
    monkeypatch.setattr(script, "run_stage", lambda *a: pytest.fail("the experiments' abort"))
    assert script.main(["abort", "--config", str(session_cfg)]) == 0 and called


def test_the_experiments_path_is_unchanged(script, tmp_path, monkeypatch, capsys):
    root = tmp_path / "p2"
    root.mkdir()
    p2 = write_cfg(root, orders="paper-test-2")
    ran = []
    monkeypatch.setattr(script, "run_stage", lambda stage, cfg: (ran.append(stage), (
        {"passed": True}, tmp_path / "ev.json"))[1])
    assert script.main(["stage1-lookups", "--config", str(p2), "--probes", "P1"]) == 2
    assert "belong to the steps" in capsys.readouterr().err and not ran
    assert script.main(["stage1-lookups", "--config", str(p2)]) == 0 and ran == ["stage1-lookups"]
    assert script.main(["abort", "--config", str(p2)]) == 0 and ran[-1] == "abort"
    # a session step with an experiment's config: refused by the session runner, nothing sent
    assert script.main(["P1", "--config", str(p2), "--session-date", today(), "--probes",
                        "P1"]) == 2
