"""THE LATENCY CHAIN of the delivery path (C8; ``tests/dlv_latency.py``) at THE TESTS' TIMINGS
ONLY: a stand-in of the collector's poll loop at a short cadence, the paper runtime's real service
loop (``RuntimeService.run_forever``) on the fake SDK session, three invented posts. The run at
the real cadence (the collector's 30 s or 15 s, the runtime's 5 s, the product's session timings)
is the script's, on the lead's word. Offline: no socket, no private folder."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from dlv_latency import REDUCE_TEXT, RULE_SECONDS, first_failing, measure

P = datetime(2026, 12, 16, 15, 0, 1, tzinfo=UTC)


def _sig(seq: int, read: float, decided: float) -> dict:
    return {"seq": seq, "decision_now": (P + timedelta(seconds=read)).isoformat(),
            "decided_at": (P + timedelta(seconds=decided)).isoformat()}


def test_the_chain_is_measured_from_the_publication_and_split_into_its_steps():
    """``measure``: the age the 90-second rule judges is the decision's clock minus the
    PUBLICATION (never the collector's receipt); its three steps add up to it."""
    written = [{"n": 1, "post_id": "a", "published": P, "written": P + timedelta(seconds=29)}]
    actions = {1: [{"action": "OPEN", "status": "EXECUTED", "reasons": [], "order_ref": "R1"}]}
    (row,) = measure(written, {"a": [_sig(1, 33.5, 34.7)]}, actions,
                     {"R1": P + timedelta(seconds=35.0)})
    assert (row["collector_wait_s"], row["runtime_wait_s"], row["decision_work_s"]) == (
        29.0, 4.5, pytest.approx(1.2))
    assert row["age_at_decision_s"] == 33.5 and row["age_when_decided_s"] == pytest.approx(34.7)
    assert row["sent_after_publication_s"] == 35.0
    assert row["decisions"] == [("OPEN", "EXECUTED")] and not row["stale"]


@pytest.mark.parametrize(("case", "expected"), [
    ("never decided", "post 1: never decided"),
    ("decided twice", "post 1: decided 2 times"),
    ("refused as stale", "post 1: refused as stale"),
    ("too old when decided", "post 1: 90.000 s old when decided"),
    ("never written", "1 posts never written"),
])
def test_every_failure_of_the_chain_is_named(case, expected):
    row = {"n": 1, "signals": 1, "stale": False, "age_when_decided_s": 3.0}
    if case == "never decided":
        row["signals"] = 0
    elif case == "decided twice":
        row["signals"] = 2
    elif case == "refused as stale":
        row["stale"] = True
    elif case == "too old when decided":
        row["age_when_decided_s"] = RULE_SECONDS
    assert first_failing([row], 2 if case == "never written" else 1) == expected
    assert first_failing([{**row, "signals": 1, "stale": False, "age_when_decided_s": 3.0}],
                         1) is None


def test_the_latency_chain_script_at_the_tests_timings(tmp_path):
    """The script end to end at the tests' timings: collector cadence 1 s, runtime cadence 0.5 s,
    three posts at random phases. Every post decided once, none stale, each step measured in
    order (published, written, read, decided), every age far under 90 s; only codes, times and
    counts printed."""
    pytest.importorskip("ibapi")
    from dlv_latency import run_chain
    from r2p_harness import ENTRY_TEXT

    printed: list[str] = []
    ev = run_chain(tmp_path / "chain", collector_cadence=1.0, runtime_cadence=0.5, posts=3,
                   spacing=3.0, seed=7, product_timings=False, say=printed.append)
    assert ev["failing"] is None, (ev, printed)
    rows = ev["rows"]
    assert [r["n"] for r in rows] == [1, 2, 3] and all(r["signals"] == 1 for r in rows)
    assert rows[0]["decisions"][0][0] == "OPEN"
    if rows[0]["decisions"][0][1] == "EXECUTED":  # its first order was sent, after publication
        assert rows[0]["sent_after_publication_s"] > rows[0]["age_at_decision_s"]
    assert all(r["decisions"][0][0] == "REDUCE" for r in rows[1:])
    for r in rows:
        assert r["collector_wait_s"] >= 0 and r["runtime_wait_s"] >= 0
        assert r["decision_work_s"] >= 0
        assert r["collector_wait_s"] + r["runtime_wait_s"] + r["decision_work_s"] == \
            pytest.approx(r["age_when_decided_s"], abs=1e-3)
        assert r["age_when_decided_s"] < RULE_SECONDS
    assert ev["polls"] >= 3 and ev["max_age_when_decided_s"] < RULE_SECONDS
    # the real loop: each cycle is followed by its cadence's wait, never more often
    assert 1 <= ev["cycles"] <= ev["loop_seconds"] / 0.5 + 2
    # N8 (the review of d68dd24): the override took effect: every wait the loop computed between
    # two cycles is the runtime cadence asked for (a loop still at the 5 s default would show 5)
    assert ev["loop_delays_s"] == {"count": ev["cycles"], "min": 0.5, "max": 0.5}
    text = "\n".join(printed)
    assert ENTRY_TEXT not in text and REDUCE_TEXT not in text
