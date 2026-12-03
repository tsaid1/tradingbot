"""scripts/run_service.py's running banner names the experiment the paper binding serves (C8)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The review's C8 (round 1): every place on main keyed on paper-runtime-1's binding class or its
# name, with the intended outcome for paper-portfolio-1. The one found wrong: the shared script
# announced "ORDERS on the paper account of experiment paper-runtime-1" for ANY paper session. It
# now names the experiment of the binding the service built (``service.broker.experiment``);
# paper-runtime-1's banner reads byte for byte as before, and the other modes' banners are
# unchanged. Stubs for the three plain cases; one real portfolio session (the fake SDK) shows the
# name is read from what the service already built, nothing built or connected for it.
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tradingbot.ibkr_orders import caps as C

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("run_service_script",
                                                  ROOT / "scripts" / "run_service.py")
    mod = importlib.util.module_from_spec(spec)
    before = sys.dont_write_bytecode  # the script sets it for its own process
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = before
    return mod


def _service(caps):
    return SimpleNamespace(broker=SimpleNamespace(experiment=caps))


def test_paper_runtime_1_s_banner_reads_exactly_as_before():
    banner = _script().running_banner(SimpleNamespace(mode="paper", heartbeat_file="/hb.json"),
                                      _service(C.PAPER_RUNTIME_1))
    assert banner == ("service running (paper mode: ORDERS on the paper account of experiment "
                      "paper-runtime-1); heartbeat at /hb.json")


def test_the_portfolio_s_banner_names_the_portfolio():
    banner = _script().running_banner(SimpleNamespace(mode="paper", heartbeat_file="/hb.json"),
                                      _service(C.PAPER_PORTFOLIO_1))
    assert banner == ("service running (paper mode: ORDERS on the paper account of experiment "
                      "paper-portfolio-1); heartbeat at /hb.json")
    assert "paper-runtime-1" not in banner


@pytest.mark.parametrize(("mode", "what"), [("shadow", "simulated fills at read-only real quotes"),
                                            ("mock", "simulated broker")])
def test_the_other_modes_banners_are_unchanged(mode, what):
    service = SimpleNamespace()  # no broker read in these modes
    assert _script().running_banner(SimpleNamespace(mode=mode, heartbeat_file="/hb.json"),
                                    service) == (f"service running ({mode} mode: {what}); "
                                                 "heartbeat at /hb.json")


def test_a_real_portfolio_session_s_banner(tmp_path):
    pytest.importorskip("ibapi")
    import pf_harness as H
    with H.PortfolioRun(tmp_path / "run") as run:
        config = run.service.config
        banner = _script().running_banner(config, run.service)
        assert banner == ("service running (paper mode: ORDERS on the paper account of experiment "
                          f"paper-portfolio-1); heartbeat at {config.heartbeat_file}")
