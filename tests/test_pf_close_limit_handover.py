"""paper-portfolio-1: the close's quote-age limit handed to the binding once at start (DECIDED 94)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# The one shared line (runtime/service.py, paper mode only) calls runtime.paper.hand_limits: every
# paper binding receives the opening's send-deadline limits exactly as before; the portfolio's binding
# also the execution core's OWN policy object and clock, never a copy, so the check before the stop's
# cancel and the close's own check judge "old" with the same value and the same clock. paper-runtime-1
# receives exactly what it received before; mock and shadow never reach the line. Invented data only.
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tradingbot.runtime import paper as P


class _Binding:
    """A binding of paper-runtime-1 for the hand-over: no portfolio rules."""


def test_paper_runtime_1_receives_exactly_what_it_received_before():
    mapping = P.load_mapping(P.MAPPING_FILE)
    b = _Binding()
    core = SimpleNamespace(policy=object(), clock=lambda: None)
    P.hand_limits(SimpleNamespace(broker=b, mapping=mapping, coordinator=core))
    # before this change the service assigned broker.anchor_limits = P.anchor_limits(mapping) and
    # nothing else: the same, bit for bit
    assert vars(b) == {"anchor_limits": P.anchor_limits(mapping)}


def test_mock_mode_never_reaches_the_hand_over(tmp_path, monkeypatch):
    from tradingbot.runtime.mock_multi_asset import MockMultiAssetRun, scenarios
    calls = []
    monkeypatch.setattr(P, "hand_limits", lambda service: calls.append(service))
    run = MockMultiAssetRun(tmp_path, scenarios()[0])
    try:
        assert run.service.config.mode == "mock" and calls == []
        assert "anchor_limits" not in vars(run.service.broker)
    finally:
        run.service.close()


def test_the_portfolio_binding_takes_the_core_s_own_policy_and_clock(tmp_path):
    pytest.importorskip("ibapi")
    import pf_harness as H
    with H.PortfolioRun(tmp_path / "run") as run:
        core = run.service.coordinator
        assert run.broker.close_policy is core.policy  # the very object the close's check reads
        assert run.broker.close_clock is core.clock
        assert run.broker.anchor_limits == P.anchor_limits(run.service.mapping)


@pytest.mark.parametrize("limit", [3, 5])
def test_the_config_s_value_is_the_value_both_checks_read(tmp_path, limit):
    """Changing [policy] max_quote_age_seconds changes both checks together: the core's close check
    reads coordinator.policy, the binding reads the same object at the time it checks."""
    pytest.importorskip("ibapi")
    import pf_harness as H
    policy = dict(H.POLICY)
    old = H.POLICY
    H.POLICY = {**policy, "max_quote_age_seconds": limit}
    try:
        with H.PortfolioRun(tmp_path / f"run-{limit}") as run:
            assert run.service.config.policy.max_quote_age_seconds == limit
            assert run.service.coordinator.policy.max_quote_age_seconds == limit
            assert run.broker.close_policy.max_quote_age_seconds == limit
    finally:
        H.POLICY = old


def test_the_runtime_s_binding_of_paper_runtime_1_has_no_portfolio_attribute(tmp_path):
    pytest.importorskip("ibapi")
    from r2p_harness import PaperRun
    with PaperRun(tmp_path / "run") as run:
        assert not {"close_policy", "close_clock"} & set(vars(run.broker))
        assert run.broker.anchor_limits == P.anchor_limits(run.service.mapping)
