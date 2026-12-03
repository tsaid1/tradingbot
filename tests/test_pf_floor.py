"""THE FLOOR (DECIDED 89, brief PF2; the lead's ruling): in the bounded exit mode, an idea WITH A TARGET gets
its STOP back after an exit that ended without flattening it, exactly as the core's default mode does
(the stop alone, for what is held; the target is not placed again and PROTECTIVE_TARGET_NOT_REPLACED
records it). One additive switch, ``ExecutionConfig.restore_stop_beside_target`` (False by default:
the bounded mode leaves that idea to a human, as before), set ONLY by
``runtime.paper.PORTFOLIO_EXECUTION_OVERRIDES`` (paper-portfolio-1).

The core with the strict SimBroker (``tests/execution_harness.py``), invented data only; and the
switch's reach, mode by mode and experiment by experiment. The end-to-end proofs on the fake SDK
session are ``tests/test_pf_close_proofs.py``."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from execution_harness import Harness, action, open_action

from tradingbot.execution.broker import BrokerError, OrderSide, OrderType
from tradingbot.execution.coordinator import (
    PROTECTIVE_TARGET_NOT_REPLACED,
    UNPROTECTED_POSITION,
    ExecutionConfig,
)
from tradingbot.execution.store import IntentState
from tradingbot.ibkr_orders import caps as C
from tradingbot.models import Action, MockPolicy
from tradingbot.runtime import paper as P

STOP, TARGET = "48.17", "55.31"
BOUNDED = {"exit_price_policy": "TOUCH", "exit_validity_seconds": 10.0}
FLOOR = {**BOUNDED, "restore_stop_beside_target": True}
REPO = Path(__file__).resolve().parent.parent


def two(tmp_path, **config) -> Harness:
    return Harness(tmp_path, policy=MockPolicy(quantity=2, quantity_per_add=2,
                                               max_notional_usd=Decimal(1000)), **config)


def opened(h: Harness, *, target: str | None = TARGET):
    out = h.execute("p1", open_action(entry="50.02", stop=STOP, target=target))
    assert out.filled_quantity == 2
    [pos] = h.coord.ledger()
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    assert len(stops(h)) == 1 and len(targets(h)) == (1 if target else 0)
    return pos


def close(h: Harness, n: int = 1, behaviour: str | None = None, **kw):
    if behaviour:
        h.broker.script_next_submit(behaviour, **kw)
    return h.execute(f"c{n}", action(f"close{n}", Action.CLOSE, idea="p1:open"))


def stops(h: Harness):
    return [o for o in h.broker.open_orders() if o.order_type == OrderType.STP]


def targets(h: Harness):
    """The working target orders (the idea's ``.TGT`` children; never the close itself)."""
    return [o for o in h.broker.open_orders() if ".TGT" in o.order_ref]


def kinds(h: Harness) -> list[str]:
    return [e.kind for e in h.coord.store.exceptions(open_only=True)]


# ---------------------------------------------------------------- the switch on (the floor)


def test_with_the_floor_a_rejected_close_gives_a_target_idea_its_stop_back(tmp_path):
    h = two(tmp_path, **FLOOR)
    pos = opened(h)
    out = close(h, behaviour="REJECT")
    assert out.state == IntentState.REJECTED
    [stop] = stops(h)
    assert stop.order_ref == f"{pos.stop_ref}2" and stop.parent_ref is None
    assert stop.remaining == 2 and stop.stop_price == Decimal(STOP) and stop.reduce_only
    assert targets(h) == []  # the target is NOT placed again
    assert PROTECTIVE_TARGET_NOT_REPLACED in kinds(h) and UNPROTECTED_POSITION not in kinds(h)
    assert "PROTECTIVE_STOP_NOT_REPLACED" not in h.events()
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    [new] = h.coord.ledger()
    assert new.stop_ref == stop.order_ref and new.quantity == 2
    assert h.broker.submit_calls == 3  # the bracket, the rejected close, the stop again
    h.coord.close()


def test_with_the_floor_a_refused_submission_gives_the_stop_back_in_the_same_call(tmp_path):
    h = two(tmp_path, **FLOOR)
    opened(h)
    real = h.broker.submit

    def submit(order, children=()):
        if order.order_type == OrderType.LMT and order.side == OrderSide.SELL \
                and order.parent_ref is None:
            raise BrokerError("invented: the close was refused before it was sent")
        return real(order, children)

    h.broker.submit = submit
    out = close(h)
    assert out.state == IntentState.REJECTED and "SUBMIT_ERROR" in out.reasons
    [stop] = stops(h)
    assert stop.remaining == 2 and out.protection == "CONFIRMED"
    assert PROTECTIVE_TARGET_NOT_REPLACED in kinds(h)
    h.coord.close()


def test_with_the_floor_a_part_filled_close_protects_the_remainder_only(tmp_path):
    h = two(tmp_path, **FLOOR)
    pos = opened(h)
    out = close(h, behaviour="REST")
    assert not stops(h) and not targets(h)
    h.broker.fill(out.order_ref, quantity=1)
    h.coord.sync()
    assert h.coord.ledger()[0].quantity == 1 and not stops(h)  # 1 still committed to the exit
    h.clock.advance(11)  # past the exit's bounded life: cancelled, confirmed, then the stop
    h.coord.sync()
    assert h.coord.intent(out.order_ref).state == IntentState.CANCELLED
    [stop] = stops(h)
    assert stop.remaining == 1 and stop.stop_price == Decimal(STOP)  # never 2
    assert targets(h) == [] and PROTECTIVE_TARGET_NOT_REPLACED in kinds(h)
    assert h.coord._protection(pos.idea_id) == "CONFIRMED"
    h.coord.close()


def test_with_the_floor_an_idea_without_a_target_is_as_before(tmp_path):
    h = two(tmp_path, **FLOOR)
    opened(h, target=None)
    close(h, behaviour="REJECT")
    [stop] = stops(h)
    assert stop.remaining == 2 and kinds(h) == []
    h.coord.close()


# ---------------------------------------------------------------- the switch off (everything else)


def test_the_switch_is_off_by_default_and_the_bounded_mode_skips_as_before(tmp_path):
    """Pinned with the switch named and off: the bounded mode leaves an idea with a target to a
    human (``tests/test_rejected_exit_protection.py`` pins the same without naming it)."""
    assert ExecutionConfig().restore_stop_beside_target is False
    h = two(tmp_path, **BOUNDED, restore_stop_beside_target=False)
    opened(h)
    close(h, behaviour="REJECT")
    assert not stops(h) and UNPROTECTED_POSITION in kinds(h)
    assert PROTECTIVE_TARGET_NOT_REPLACED not in kinds(h)
    assert "PROTECTIVE_STOP_NOT_REPLACED" in h.events()
    h.coord.close()


class _Binding:
    def __init__(self, experiment):
        self.experiment = experiment


@pytest.mark.parametrize("experiment", [C.PAPER_TEST_1, C.PAPER_TEST_2, C.PAPER_TEST_3,
                                        C.PAPER_RUNTIME_1, C.PAPER_PORTFOLIO_1],
                         ids=lambda c: c.name)
def test_the_switch_is_set_for_paper_portfolio_1_only(experiment):
    """Each experiment by name: only paper-portfolio-1's coordinator settings carry the floor.
    paper-runtime-1 runs the bounded mode without it (the skip holds there); the three staged
    experiments never build the execution core (their scripts drive the order session only), and
    mock and shadow modes take no paper overrides at all (``runtime.service.execution_config``)."""
    assert "restore_stop_beside_target" not in P.EXECUTION_OVERRIDES
    if experiment in (C.PAPER_TEST_1, C.PAPER_TEST_2, C.PAPER_TEST_3):
        # not a runtime experiment: no coordinator settings exist for it at all
        assert experiment.name not in P.RUNTIME_EXPERIMENTS
        with pytest.raises(P.PaperStartRefused):
            P.execution_overrides(_Binding(experiment))
        return
    overrides = P.execution_overrides(_Binding(experiment))
    on = overrides.get("restore_stop_beside_target", False)
    assert on is (experiment is C.PAPER_PORTFOLIO_1), experiment.name
    assert ExecutionConfig(**overrides).restore_stop_beside_target is on


def test_no_staged_script_and_no_other_module_sets_the_switch():
    """The switch's one setter is the portfolio's overrides; the core reads it in one place."""
    hits = {}
    for path in [*REPO.joinpath("src").rglob("*.py"), *REPO.joinpath("scripts").rglob("*.py")]:
        n = path.read_text(encoding="utf-8").count("restore_stop_beside_target")
        if n:
            hits[str(path.relative_to(REPO))] = n
    assert hits == {"src/tradingbot/execution/coordinator.py": 2,
                    "src/tradingbot/runtime/paper.py": 1}
