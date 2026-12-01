"""The what-if demonstration of the approved S&P 500 setup (tests/index_last_demo.py), asserted: the
product's whole service path in mock mode on invented posts and simulated quotes, the index
published as a last price only. Simulation only; the fixture is a what-if file no service loads.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from index_last_demo import Result, render, scenarios

LAST = "ENTRY_ANCHOR_REFERENCE_LAST"


@pytest.fixture(scope="module")
def results(tmp_path_factory) -> dict[str, Result]:
    return {r.name: r for r in scenarios(tmp_path_factory.mktemp("index_last_demo"))}


def _executed(r: Result, *, limit: str = "500.01") -> None:
    first = r.first()
    assert (first["action"], first["status"]) == ("OPEN", "EXECUTED"), first
    assert LAST in first["reasons"] and "REFERENCE_AS_COLLAR" in first["reasons"]
    entry = r.orders[0]
    assert (entry["symbol"], entry["side"], entry["type"], entry["quantity"], entry["limit"]) == (
        "SPY", "BUY", "LMT", 2, limit)


def _refused(r: Result, *reasons: str, status: str = "HOLD") -> None:
    first = r.first()
    assert first["status"] == status, first
    assert first["reasons"][:len(reasons)] == list(reasons), first
    assert first["order_ref"] is None and r.orders == [] and r.end["spy_position"] == 0


def test_the_opening_executes_on_a_last_only_index_quote_and_ends_flat(results):
    r = results["LIFECYCLE: OPENING, STOP MOVED, PUBLISHER CLOSE"]
    _executed(r)
    [plan, *_] = r.plans
    assert (plan["anchor_series"], plan["anchor_live"], plan["entry_anchor"],
            plan["entry_limit"]) == ("REFERENCE", "5000.00", "5000", "500.01")
    entry, *children = [o for o in r.orders if o["symbol"] == "SPY"]
    assert entry["filled"] == 2 and entry["status"] == "Filled"
    # The stop's condition was amended in place from 4875 to 4925 by the publisher's move.
    assert {c["released_when"] for c in children if c["released_when"]} == {
        "SPX last BELOW 4925", "SPX last ABOVE 5150"}
    assert r.first("stop moved")["status"] == "EXECUTED"
    assert r.first("close")["status"] == "EXECUTED"
    assert r.end == {"spy_position": 0, "working_orders": 0, "ledger_quantities": [0],
                     "reconciliation_clean": True, "unexplained": [], "open_exceptions": []}


def test_the_index_crossing_the_stop_releases_the_sale_and_ends_flat(results):
    r = results["LIFECYCLE: THE INDEX CROSSES THE STOP"]
    _executed(r)
    sells = [o for o in r.orders if o["side"] == "SELL" and o["filled"]]
    assert len(sells) == 1 and sells[0]["released_when"] == "SPX last BELOW 4875"
    assert Decimal(sells[0]["average_fill"]) == Decimal("487.44")  # SPY's bid (modelled)
    assert r.end["spy_position"] == 0 and r.end["working_orders"] == 0
    assert r.end["reconciliation_clean"] and r.end["unexplained"] == []
    assert r.end["ledger_quantities"] == [0]


@pytest.mark.parametrize("name", ["SPX LAST 5.0 S OLD", "SPY ASK 3.0 S OLD",
                                  "SIGNAL 90.0 S OLD AT THE DECISION", "AT THE OPEN (09:30:00)",
                                  "BEFORE THE CLOSE (15:59:59)"])
def test_each_accepted_bound(results, name):
    _executed(results[name])


@pytest.mark.parametrize("name,live", [("SPX LAST AT 0.994 R", "4970.00"),
                                       ("SPX LAST AT 1.003 R", "5015.00")])
def test_the_range_bounds_are_inclusive(results, name, live):
    r = results[name]
    _executed(r)
    assert r.plans[0]["anchor_live"] == live


@pytest.mark.parametrize("name,reasons", [
    ("SPX LAST 5.1 S OLD", ("ENTRY_ANCHOR_REFERENCE_LAST_STALE", "MAX_AGE:5", "LEG:REFERENCE")),
    ("SPY ASK 3.1 S OLD", ("ENTRY_ANCHOR_QUOTE_SIDE_STALE", "SIDE:ASK", "MAX_AGE:3",
                           "LEG:EXECUTION")),
    ("SPY BID 3.1 S OLD", ("ENTRY_ANCHOR_QUOTE_SIDE_STALE", "SIDE:BID", "MAX_AGE:3",
                           "LEG:EXECUTION")),
    ("SPX LAST ONE TICK BELOW 0.994 R", ("ENTRY_ANCHOR_FAVOURABLE_MOVE",)),
    ("SPX LAST ONE TICK ABOVE 1.003 R", ("ENTRY_ANCHOR_ADVERSE_MOVE",)),
    ("SPX LAST DELAYED", ("ENTRY_ANCHOR_REFERENCE_LAST_NOT_LIVE", "QUALITY:DELAYED",
                          "LEG:REFERENCE")),
    ("SPX WITHOUT A LAST", ("ENTRY_ANCHOR_REFERENCE_LAST_MISSING", "LEG:REFERENCE")),
    ("BEFORE THE OPEN (09:29:59)", ("OUTSIDE_PERMITTED_SESSION",)),
    ("AT THE CLOSE (16:00:00)", ("OUTSIDE_PERMITTED_SESSION",)),
])
def test_each_refusal_with_its_code(results, name, reasons):
    _refused(results[name], *reasons)


def test_the_signal_one_tenth_of_a_second_past_ninety_is_refused(results):
    # The service-wide policy's own 90 s source age acts first (SOURCE_STALE_OR_FUTURE); the
    # family's ENTRY_ANCHOR_SIGNAL_TOO_OLD is pinned at the gateway (test_index_last_anchor.py).
    _refused(results["SIGNAL 90.1 S OLD AT THE DECISION"], "SOURCE_STALE_OR_FUTURE",
             status="BLOCK")


def test_a_short_is_held(results):
    _refused(results["A SHORT"], "SOURCE_AMBIGUITIES", "MAPPING_LONG_ONLY")


def test_the_stop_distance_both_ways_with_the_harness_input(results):
    _executed(results["STOP 2.58% FROM LIVE, 3.07% FROM R; MEASURED FROM LIVE"], limit="136.20")
    for name in ("STOP 2.58% FROM LIVE, 3.07% FROM R; MEASURED FROM R",
                 "STOP 2.58% FROM LIVE, 3.07% FROM R; NO MEASURE KEY"):
        _refused(results[name], "PROTECTIVE_STOP_TOO_FAR_FROM_ENTRY", "MAX:3%")
    _refused(results["STOP 3.10% FROM LIVE, 2.91% FROM R; MEASURED FROM LIVE"],
             "PROTECTIVE_STOP_TOO_FAR_FROM_LIMIT", "MAX:3%", "FROM:LIVE_REFERENCE")
    _refused(results["STOP 3.10% FROM LIVE, 2.91% FROM R; MEASURED FROM R"],
             "PROTECTIVE_STOP_TOO_FAR_FROM_LIMIT", "MAX:3%")


def _cancel_offset(r: Result) -> float:
    [note] = r.notes
    assert note.startswith("CANCELLED_AT ")
    return float(note.rsplit("+ ", 1)[1].removesuffix(" s"))


def test_the_product_cancels_an_unfilled_remainder_at_its_first_cycle_after_ninety_seconds(
        results):
    """Reported, not changed: published at 10:00:00, decided at 10:00:05, cycles every 5 s; still
    working at publication + 90 s; cancelled at the next cycle, publication + 95 s."""
    r = results["UNFILLED: WHEN THE PRODUCT CANCELS"]
    first = r.first()
    assert first["status"] == "CANCELLED" and LAST in first["reasons"]  # sent, rested, cancelled
    assert first["reasons"][-3:] == ["PROTECTION_PENDING", "BROKER_CANCELLED",
                                     "ENTRY_EXPIRED_UNFILLED"]
    assert _cancel_offset(r) == 95.0
    states = dict(r.timeline)
    assert states["2026-12-16T15:01:30+00:00"] == "SPY position 0; working 3"
    assert states["2026-12-16T15:01:35+00:00"] == "SPY position 0; working 0"
    assert r.end["spy_position"] == 0 and r.end["working_orders"] == 0


def test_there_is_no_cancel_at_the_close(results):
    """Published 80 s before the close: still working at 16:00:00 and 16:00:10 (New York);
    cancelled at 16:00:15, 15 s after the close (publication + 95 s)."""
    r = results["UNFILLED, PUBLISHED 80 S BEFORE THE CLOSE"]
    assert _cancel_offset(r) == 95.0
    states = dict(r.timeline)
    for at in ("2026-12-16T21:00:00+00:00", "2026-12-16T21:00:10+00:00"):
        assert states[at] == "SPY position 0; working 3", at
    assert states["2026-12-16T21:00:15+00:00"] == "SPY position 0; working 0"
    cancelled = datetime.fromisoformat(r.notes[0].split()[1])
    assert cancelled.isoformat() == "2026-12-16T21:00:15+00:00"


def test_the_demonstration_prints_every_scenario(results):
    text = render(list(results.values()))
    assert text.startswith("SIMULATED: what-if fixture")
    for name in results:
        assert f"== {name}:" in text


# Owner, 1 December 2026 (DECIDED 69): the fixture holds an explicit entry price.
HELD = ("EXPLICIT ENTRY: A LIMIT AT 4980 WITH THE INDEX AT 5000",
        "EXPLICIT ENTRY: A LIMIT AT 5020 WITH THE INDEX AT 5000",
        "EXPLICIT ENTRY: THE INDEX 0.8% ABOVE THE STATED PRICE",
        "EXPLICIT ENTRY: A SPY SIDE 4 S OLD",
        "UNFILLED EXPLICIT ENTRY: WHEN THE PRODUCT CANCELS",
        "AN EXPLICIT PRICE AND A REFERENCE LEVEL")
HOLD_REASONS = ["SOURCE_AMBIGUITIES", "MAPPING_EXPLICIT_ENTRY_HELD"]


@pytest.mark.parametrize("name", HELD)
def test_an_explicit_entry_under_the_fixture_is_held(results, name):
    """DECIDED 69: a stated entry price is held at the mapping stage, wherever it lies against
    the market (below, at, above), with or without a reference level beside it: nothing is
    approved, priced or sent, nothing rests and nothing is cancelled."""
    r = results[name]
    first = r.first()
    assert (first["action"], first["status"], first["reasons"], first["order_ref"]) == (
        "OPEN", "HOLD", HOLD_REASONS, None)
    assert r.orders == [] and r.plans == [] and r.notes == []
    assert r.end["spy_position"] == 0 and r.end["working_orders"] == 0
    assert r.end["ledger_quantities"] == []


@pytest.mark.parametrize("name", HELD)
def test_what_the_product_keeps_of_a_held_entry(results, name):
    """The instruction is kept as every held action is: the post's identity and text hash, the
    action's row with its reason, and an open SIGNAL_HOLD exception. No text and no price."""
    [h] = results[name].held
    assert h["post"] == "entry" and h["signal"]["revision"] == 1
    assert h["signal"]["post_hash_len"] == 64
    assert h["action"] == {"action": "OPEN", "timing": "CURRENT", "asset": "SPX",
                           "side": "LONG", "mapping_status": "UNRESOLVED",
                           "mapping_reason": "MAPPING_EXPLICIT_ENTRY_HELD",
                           "mapping_family": "SPX", "status": "HOLD", "order_ref": None,
                           "reasons": HOLD_REASONS}
    assert h["exception"] == {"kind": "SIGNAL_HOLD", "action_id": "a1", "reasons": HOLD_REASONS,
                              "detail": "OPEN not traded", "resolved_at": None}
    # The interpreter keeps the publisher's idea (so later follow-ups bind to it): its stop and
    # target, never its entry price.
    assert h["idea"] == {"asset": "SPX", "side": "LONG", "stop_price": "4875",
                         "target_price": "5150", "open": True}


def test_an_explicit_add_after_an_anchored_opening_is_held(results):
    r = results["AN EXPLICIT ADD AFTER AN ANCHORED OPENING"]
    _executed(r)  # the anchored opening, unchanged
    add = r.first("add")
    assert (add["action"], add["status"], add["reasons"], add["order_ref"]) == (
        "ADD", "HOLD", HOLD_REASONS, None)
    assert len([o for o in r.orders if o["side"] == "BUY"]) == 1
    assert r.end["spy_position"] == 2 and r.end["ledger_quantities"] == [2]
    [h] = r.held
    assert h["post"] == "add" and h["action"]["action"] == "ADD" and h["idea"] is None
    assert h["exception"]["detail"] == "ADD not traded"


def test_without_the_hold_key_the_same_entry_is_sent_at_once(results):
    """What the product does WITHOUT explicit_entries = "HOLD", under the same terms: the stated
    limit is not kept; a SPY limit at the ask is sent at once and filled (review B1)."""
    r = results["WITHOUT THE HOLD KEY: A LIMIT AT 4980 WITH THE INDEX AT 5000"]
    first = r.first()
    assert (first["action"], first["status"], first["reasons"]) == (
        "OPEN", "EXECUTED",
        ["PAPER_OPEN", "MAPPING_REFERENCE_TRIGGER", "BROKER_FILLED", "PROTECTION_CONFIRMED"])
    entry = r.orders[0]
    assert (entry["symbol"], entry["side"], entry["type"], entry["quantity"], entry["limit"],
            entry["status"]) == ("SPY", "BUY", "LMT", 2, "500.01", "Filled")
    assert Decimal(entry["average_fill"]) == Decimal("500.01")
    plan = r.plans[0]
    assert (plan["entry_reference"], plan["execution_reference"]) == ("4980", "500.01")
    assert not {"entry_anchor", "anchor_live", "entry_limit", "anchor_series"} & set(plan)
    assert r.held == []


def test_follow_ups_to_a_held_explicit_entry_find_no_position(results):
    r = results["A HELD EXPLICIT ENTRY, THEN ITS STOP MOVE AND CLOSE"]
    assert r.first()["reasons"] == HOLD_REASONS
    for post, kind in (("stop moved", "MODIFY"), ("close", "CLOSE")):
        f = r.first(post)
        assert (f["action"], f["status"], f["reasons"], f["order_ref"]) == (
            kind, "HOLD", ["REFERENCED_ACTIVE_IDEA_NOT_FOUND"], None)
    assert r.orders == [] and r.end["spy_position"] == 0
