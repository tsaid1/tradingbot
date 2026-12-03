"""paper-portfolio-1: the four gated shared lines of the manual-sale settlement (DECIDED 94, PF3)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# Each shared line admits the existing manual-exit allocation (settlement.attribute_executions,
# tb_operator.py attribute) for paper-portfolio-1 only and is inert everywhere else:
# 1. ExecutionConfig.attribution_in_bounded_mode, False by default, set only by the portfolio's
#    overrides; 2. the settlement's bounded-mode refusal kept unless that switch is on; 3. the operator
#    CLI admits init, list, history and attribute in paper mode only when the private order config
#    names paper-portfolio-1 (paper-runtime-1 refused for every action, as before); 4. the service, in
#    paper mode, applies a queue that holds attributions only. Invented data only.
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tradingbot.execution.coordinator import ExecutionConfig
from tradingbot.ibkr_orders import caps as C
from tradingbot.runtime import paper as P

REPO = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- line 1: the switch
def test_the_attribution_switch_is_off_by_default_and_set_only_for_the_portfolio():
    assert ExecutionConfig().attribution_in_bounded_mode is False
    assert "attribution_in_bounded_mode" not in P.EXECUTION_OVERRIDES  # paper-runtime-1
    assert P.PORTFOLIO_EXECUTION_OVERRIDES["attribution_in_bounded_mode"] is True
    hits = {}
    for path in [*REPO.joinpath("src").rglob("*.py"), *REPO.joinpath("scripts").rglob("*.py")]:
        n = path.read_text(encoding="utf-8").count("attribution_in_bounded_mode")
        if n:
            hits[str(path.relative_to(REPO))] = n
    assert set(hits) == {"src/tradingbot/execution/coordinator.py",
                         "src/tradingbot/execution/settlement.py",
                         "src/tradingbot/runtime/paper.py"}, hits


@pytest.mark.parametrize("experiment", [C.PAPER_RUNTIME_1, C.PAPER_PORTFOLIO_1],
                         ids=lambda c: c.name)
def test_each_runtime_experiment_s_coordinator_settings(experiment):
    class _Binding:
        pass
    b = _Binding()
    b.experiment = experiment
    on = ExecutionConfig(**P.execution_overrides(b)).attribution_in_bounded_mode
    assert on is (experiment is C.PAPER_PORTFOLIO_1)


# ---------------------------------------------------------------- line 2: the settlement's refusal
@pytest.mark.parametrize("switch", [False, True], ids=["off", "on"])
def test_the_bounded_mode_refuses_the_attribution_unless_the_switch_is_on(tmp_path, switch):
    """With the switch off, the bounded mode refuses exactly as before (the existing
    tests/test_operator_releases.py::test_b2_bounded_mode_refuses_the_attribution, unmodified); on,
    the same attribution is applied. The release stays default-mode only either way."""
    from test_operator_releases import BOUNDED, World, attribute, hand_sale, harness, ledger, opened
    h = harness(tmp_path, **BOUNDED, attribution_in_bounded_mode=switch)
    try:
        World(h)
        opened(h)
        [ex] = hand_sale(h, 1)
        r = attribute(h, {ex: 1})
        if switch:
            assert r.status == "APPLIED" and ledger(h) == 1
        else:
            assert r.status == "REFUSED" and r.reasons == ["RELEASE_NOT_APPLICABLE:BOUNDED_MODE"]
            assert ledger(h) == 2
    finally:
        h.coord.close()


# ---------------------------------------------------------------- line 3: the operator CLI
EVERY_ACTION = {
    "init": ["init"], "list": ["list"], "history": ["history"], "apply": ["apply"],
    "settle": ["settle", "TB-x", "NOT_AT_BROKER", "--note", "n", "--confirm", "c"],
    "clear": ["clear", "1", "LEDGER_REVERSAL", "--note", "n", "--confirm", "c"],
    "ack": ["ack", "1", "SIGNAL_HOLD", "--note", "n", "--confirm", "c"],
    "ack-signal": ["ack-signal", "1", "SIGNAL_HOLD", "--note", "n", "--confirm", "c"],
    "clear-lockout": ["clear-lockout", "DU0", "--note", "n", "--confirm", "c"],
    "release": ["release", "TB-x", "--note", "n", "--confirm", "c"],
    "attribute": ["attribute", "8301:a1", "0000e1a2.00000003.01.01=600", "--note",
                  "sold 600 of this idea by hand in TWS", "--confirm",
                  "ATTRIBUTE 8301:a1 0000e1a2.00000003.01.01=600"],
}


def _paper_config(tmp_path, experiment: str):
    from test_r2p_locks import PAPER_MAPPING, _raw
    from test_r2p_operator import toml_file
    raw = _raw(tmp_path, "paper", PAPER_MAPPING if experiment == "paper-runtime-1"
               else P.PORTFOLIO_MAPPING_FILE)
    orders = tmp_path / "paper_orders.toml"
    state = tmp_path / "orders-state"
    state.mkdir(mode=0o700, exist_ok=True)
    orders.write_text("\n".join([
        'mode = "paper"', 'host = "127.0.0.1"', "port = 7497", "client_id = 7",
        f'account = "{raw["execution"]["expected_account"]}"',
        'tws_profile_ini = "/Users/someone/Jts/jts.ini"', 'tws_os_user = "someone"',
        'read_only_check = "config-read"', f'orders = "{experiment}"',
        f'state_dir = "{state}"']) + "\n")
    orders.chmod(0o600)
    return raw, toml_file(raw, tmp_path / "runtime.toml")


@pytest.mark.parametrize("action", sorted(EVERY_ACTION))
def test_paper_runtime_1_still_refuses_every_operator_action(tmp_path, action):
    from test_r2p_operator import operator
    raw, cfg = _paper_config(tmp_path, "paper-runtime-1")
    out = operator(cfg, *EVERY_ACTION[action])
    assert out.returncode == 2 and "does not run in paper mode" in out.stderr, out
    assert not (Path(raw["paths"]["state_dir"]) / "operator.sqlite3").exists()  # no queue


@pytest.mark.parametrize("action", sorted(EVERY_ACTION))
def test_paper_portfolio_1_admits_init_list_history_and_attribute_only(tmp_path, action):
    from test_r2p_operator import operator
    raw, cfg = _paper_config(tmp_path, "paper-portfolio-1")
    out = operator(cfg, *EVERY_ACTION[action])
    queue = Path(raw["paths"]["state_dir"]) / "operator.sqlite3"
    if action not in P.PAPER_OPERATOR_COMMANDS:
        assert out.returncode == 2 and f"{action} is refused" in out.stderr, out
        assert not queue.exists()
        return
    if action == "init":
        assert out.returncode == 0 and queue.exists(), out
    elif action == "attribute":
        assert operator(cfg, "init").returncode == 0
        out = operator(cfg, *EVERY_ACTION[action])
        assert out.returncode == 0 and "queued as request" in out.stdout, out
        assert "the paper service applies it" in out.stdout  # never applied by the CLI
        hist = operator(cfg, "history")
        (req,) = json.loads(hist.stdout)
        assert req["action"] == "ATTRIBUTE" and req["status"] is None  # queued, not applied
    else:  # list, history: read-only (history needs the queue)
        assert out.returncode in (0, 2) and "refusing" not in out.stderr, out


# ---------------------------------------------------------------- line 4: the service's queue
def _queue_with(config, *actions):
    from datetime import UTC, datetime

    from tradingbot.runtime import operator_actions as Q
    queue = Q.OperatorQueue.initialise(config.operator_db)
    for n, action in enumerate(actions):
        if action == Q.ATTRIBUTE:
            queue.enqueue(at=datetime.now(UTC), operator="owner", origin="cli", action=action,
                          target="8301:a1", outcome="0000e1a2.00000009.01.01=12",
                          note="sold 12 of this idea by hand in TWS",
                          confirmation="ATTRIBUTE 8301:a1 0000e1a2.00000009.01.01=12")
        else:
            queue.enqueue(at=datetime.now(UTC), operator="owner", origin="cli", action=action,
                          target=str(n + 1), kind="SIGNAL_HOLD", note="an invented acknowledgement",
                          confirmation=f"ACKNOWLEDGE SIGNAL {n + 1} SIGNAL_HOLD")
    return queue


def test_the_service_of_paper_runtime_1_applies_no_queue_even_if_one_exists(tmp_path):
    pytest.importorskip("ibapi")
    from r2p_harness import PaperRun

    from tradingbot.runtime import operator_actions as Q
    with PaperRun(tmp_path / "run") as run:
        queue = _queue_with(run.service.config, Q.ATTRIBUTE)
        run.cycles(2)
        assert [r["status"] for r in queue.requests()] == [None]  # never applied
        refused = [e for e in run.service.store.events() if e["event"] == P.PAPER_QUEUE_REFUSED]
        assert refused and "has no operator tool" in refused[-1]["detail"]["detail"]


def test_the_portfolio_service_applies_nothing_while_the_queue_holds_another_action(tmp_path):
    pytest.importorskip("ibapi")
    import pf_harness as H

    from tradingbot.runtime import operator_actions as Q
    with H.PortfolioRun(tmp_path / "run") as run:
        queue = _queue_with(run.service.config, Q.ATTRIBUTE, Q.ACKNOWLEDGE_SIGNAL)
        run.cycles(2)
        assert [r["status"] for r in queue.requests()] == [None, None]
        refused = [e for e in run.service.store.events() if e["event"] == P.PAPER_QUEUE_REFUSED]
        assert refused and "only the attribution" in refused[-1]["detail"]["detail"]


def test_the_portfolio_service_applies_a_queue_of_attributions(tmp_path):
    pytest.importorskip("ibapi")
    import pf_harness as H

    from tradingbot.runtime import operator_actions as Q
    with H.PortfolioRun(tmp_path / "run") as run:
        queue = _queue_with(run.service.config, Q.ATTRIBUTE)
        run.cycles(1)
        (req,) = queue.requests()
        assert req["status"] == "REFUSED"  # applied: refused on its merits (no such idea)
        assert not [e for e in run.service.store.events() if e["event"] == P.PAPER_QUEUE_REFUSED]
