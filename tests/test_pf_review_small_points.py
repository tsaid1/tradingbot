"""paper-portfolio-1: the independent review's one-line points C4, C5 and C6, each closed (round 1)."""
# One line only: tests/_decision_corpus.py reads every string literal of a test module as a post.
#
# C4: a held idea whose stop price is None is UNPROTECTED (protection_gaps), never protected.
# C5: every evaluation of the guard in this mode judges the portfolio facts read for it.
# C6: no BUY amendment leaves the binding in this mode. Tests' timings; invented data only.
from __future__ import annotations

import pytest

pytest.importorskip("ibapi")

import pf_harness as H
from test_pf_refused_close import step

from tradingbot.runtime import portfolio as RP


# ---------------------------------------------------------------- C4
def test_a_held_idea_with_no_stop_price_is_unprotected_and_halts_new_exposure(tmp_path,
                                                                             monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        d = step(run, H.OPEN_A)
        assert d["status"] == "EXECUTED", d
        store = run.service.coordinator.store
        assert RP.protection_gaps(run.service) == ([], [])
        real = store.positions
        monkeypatch.setattr(store, "positions",
                            lambda *a, **k: [p.model_copy(update={"stop_price": None})
                                             for p in real(*a, **k)])
        stops, _ = RP.protection_gaps(run.service)
        assert len(stops) == 1 and "no stop price: unprotected" in stops[0], stops
        assert RP.exposure_problem(run.service).startswith(RP.EXPOSURE_HALT)


# ---------------------------------------------------------------- C5
def test_every_evaluation_judges_the_facts_read_for_its_own_operation(tmp_path, monkeypatch):
    # Each read of the balance returns a distinct value, so an evaluation judged on an earlier
    # operation's facts would show it. Paths: a placement (the guard, then the frame re-check), an
    # amendment (the same two), the exit's dry check before a stop's cancel.
    from test_pf_refused_close import two_ideas

    from tradingbot.ibkr_orders import session as S
    with H.PortfolioRun(tmp_path / "run") as run:
        two_ideas(run)
        s, log, n = run.session, [], iter(range(1, 10_000))
        real_balance, real_fresh, real_guard = s.balance, s._fresh_state, S.order_guard

        def balance():
            value, why = real_balance()
            return (None if value is None else value + next(n)), why

        def fresh(*a, **k):
            out = real_fresh(*a, **k)
            log.append(("read", s._portfolio_facts))
            return out

        def guard(p, ctx):
            log.append(("eval", ctx.portfolio))
            return real_guard(p, ctx)

        def wrap(name, real):
            def op(*a, **k):
                log.append(("op", name))
                return real(*a, **k)
            return op

        for name in ("place", "modify", "dry_check_exit"):
            monkeypatch.setattr(s, name, wrap(name, getattr(s, name)))
        monkeypatch.setattr(s, "balance", balance)
        monkeypatch.setattr(s, "_fresh_state", fresh)
        monkeypatch.setattr(S, "order_guard", guard)
        assert step(run, H.RAISE_B)["status"] == "EXECUTED"  # an amendment
        assert step(run, H.CLOSE, cycles=3)["status"] == "EXECUTED"  # a dry check, a placement
        evals: dict[str, int] = {}
        for i, (kind, facts) in enumerate(log):
            if kind != "eval":
                continue
            op_at = max(j for j in range(i) if log[j][0] == "op")
            read_at = max(j for j in range(i) if log[j][0] == "read")
            assert read_at > op_at, log[op_at:i + 1]  # read within this operation
            assert facts is log[read_at][1] and facts.balance is not None
            evals[log[op_at][1]] = evals.get(log[op_at][1], 0) + 1
        assert evals.get("modify", 0) >= 2 and evals.get("place", 0) >= 2, evals  # + re-check
        assert evals.get("dry_check_exit", 0) >= 1, evals
        balances = [f.balance for k, f in log if k == "read"]
        assert len(set(balances)) == len(balances)  # each read its own


def test_a_failed_read_leaves_no_facts_behind(tmp_path, monkeypatch):
    with H.PortfolioRun(tmp_path / "run") as run:
        assert step(run, H.OPEN_A)["status"] == "EXECUTED"
        s = run.session
        s._fresh_state()
        assert s._portfolio_facts is not None

        def broken():
            raise RuntimeError("an invented failure of the positions read")

        monkeypatch.setattr(s, "positions", broken)
        with pytest.raises(RuntimeError):
            s._fresh_state()
        assert s._portfolio_facts is None  # the guard would refuse: CONTRACT_NOT_CONFIRMED


# ---------------------------------------------------------------- C6
@pytest.mark.parametrize("change", ["a raised quantity", "a lower limit", "under the halt"])
def test_no_buy_amendment_leaves_the_binding(tmp_path, change):
    from decimal import Decimal

    from tradingbot.execution.broker import BrokerError
    from tradingbot.ibkr_orders import portfolio_binding as PB
    with H.PortfolioRun(tmp_path / "run", autofill=False) as run:
        run.post(H.OPEN_A)
        run.cycles(1)  # the entry is sent and works, unfilled
        entry = next(f for f in run.tws.orders.values()
                     if f.working and f.order.action == "BUY")
        ref = entry.order.orderRef.split(":", 1)[1]
        if change == "under the halt":
            run.broker.exposure_halt = f"{RP.EXPOSURE_HALT}: invented"
        sent, counted = len(run.tws.placed()), len(run.session.journal_entries())
        with pytest.raises(BrokerError, match=PB.BUY_AMENDMENT):
            if change == "a raised quantity":
                run.broker.modify(ref, quantity=int(Decimal(entry.order.totalQuantity)) + 12)
            else:
                run.broker.modify(ref, limit_price=Decimal("88.00"))
        assert len(run.tws.placed()) == sent  # nothing sent
        assert len(run.session.journal_entries()) == counted  # nothing counted
