"""paper-test-3's four recorded observations, the SDK-free half (``ibkr_orders.observations``):
C11's restated send-deadline rule and its slack, C10a's reply and comparison, C10b's orderings;
and the test that fails when the restated rule drifts from the runtime's own (skipped while the
runtime's module is not in this checkout). Invented data only; no socket, no SDK."""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tradingbot.ibkr_orders import observations as O

T0 = datetime(2026, 11, 11, 17, 0, 0, tzinfo=UTC)  # invented


def iso(t: datetime) -> str:
    return t.isoformat(timespec="microseconds")


# --- C11: the rule ----------------------------------------------------------------------------------
def test_the_deadline_is_the_earliest_observation_plus_its_limit():
    pub, idx, spy = T0, T0 + timedelta(seconds=1), T0 + timedelta(seconds=2)
    at, why = O.entry_deadline(pub, idx, spy)
    assert (at, why) == (spy + timedelta(seconds=3), O.QUOTE)  # 2 + 3 < 1 + 5 < 0 + 90
    at, why = O.entry_deadline(pub, T0 - timedelta(seconds=1), spy)
    assert (at, why) == (T0 + timedelta(seconds=4), O.INDEX)
    at, why = O.entry_deadline(T0 - timedelta(seconds=88), idx, spy)
    assert (at, why) == (T0 + timedelta(seconds=2), O.PUBLICATION)


def test_an_unknown_observation_leaves_no_deadline():
    at, why = O.entry_deadline(T0, None, T0)
    assert at is None and why == f"unknown: {O.INDEX}"
    at, why = O.entry_deadline(T0, T0, T0, {"signal": 90.0, "index": 5.0, "quote": 0})
    assert at is None and O.QUOTE in why


def test_the_limits_are_the_mappings_constants():
    assert O.limits() == {"signal": 90.0, "index": 5.0, "quote": 3.0}


def test_the_index_is_seen_at_the_earlier_of_its_own_time_and_the_receipt():
    assert O.index_seen(iso(T0), iso(T0 + timedelta(seconds=2))) == T0
    assert O.index_seen(iso(T0 + timedelta(seconds=1)), iso(T0)) == T0  # a stamp ahead: receipt
    assert O.index_seen(None, iso(T0)) is None
    assert O.index_seen("2026-11-11T17:00:00", iso(T0)) is None  # naive: unknown


def _times(**kw) -> dict:
    base = {"received_at": iso(T0), "observed_at_monotonic": 100.0, "waited_ms": 500,
            "first_tick_ms": 100, "bid_at_monotonic": 99.9, "ask_at_monotonic": 99.8,
            "bid_price_change_monotonic": 99.7, "ask_price_change_monotonic": None}
    return {**base, **kw}


def test_each_side_is_dated_by_its_price_never_later_than_its_side_time():
    # bid: its price changed at 99.7 (before its side time 99.9): 0.3 s old
    # ask: no price change: the subscription's first tick, 100 - 0.5 + 0.1 = 99.6: 0.4 s old
    assert O.price_dated_ages(_times()) == (0.3, 0.4)
    # a price change later than the side time is capped by the side time
    assert O.price_dated_ages(_times(bid_price_change_monotonic=99.95))[0] == 0.1
    assert O.price_dated_ages(_times(ask_at_monotonic=None))[1] is None
    assert O.price_dated_ages(_times(observed_at_monotonic=None)) == (None, None)


def test_spy_is_seen_at_its_receipt_less_its_older_side():
    assert O.spy_seen(_times(), True) == T0 - timedelta(seconds=0.4)
    assert O.spy_seen(_times(), False) is None  # not LIVE
    assert O.spy_seen(_times(ask_at_monotonic=None), True) is None
    assert O.spy_seen(None, True) is None


def _reads(start: datetime) -> list[dict]:
    names = ("SPX contract lookup", "SPX quote stream opened", "SPY quote", "SPX last")
    return [{"read": n, "started_at": iso(start + timedelta(milliseconds=10 * i)),
             "ended_at": iso(start + timedelta(milliseconds=10 * i + 5)), "took_ms": 5.0}
            for i, n in enumerate(names)]


def _slack(frame_at: datetime, **kw):
    args = {"decision_reads": _reads(T0 - timedelta(seconds=1)),
            "spy_read": {"usable": True, "snapshot_times": _times()},
            "index_read": {"usable": True, "deciding": {
                "last": 6800.25, "last_trade_time": iso(T0 - timedelta(seconds=1)),
                "observed_at": iso(T0)}},
            "frames": [{"order_id": 104, "transmit": False, "at": iso(frame_at)},
                       {"order_id": 105, "transmit": False, "at": iso(frame_at)},
                       {"order_id": 106, "transmit": True, "at": iso(frame_at)}],
            "fill_at": iso(frame_at + timedelta(milliseconds=250)),
            "bracket_at": iso(frame_at - timedelta(milliseconds=100)), "refusal": None}
    return O.deadline_slack(**{**args, **kw})


def test_the_slack_is_signed_deadline_minus_frame():
    # SPY seen at T0 - 0.4 s: + 3 s = T0 + 2.6 s; the index at T0 - 1 s: + 5 s = T0 + 4 s
    rec = _slack(T0 + timedelta(seconds=1))
    assert rec["deadline"]["at"] == iso(T0 + timedelta(seconds=2.6))
    assert rec["deadline"]["binding"] == O.QUOTE
    assert rec["slack_ms"] == 1600.0 and rec["result"] == O.FRAME_BEFORE_DEADLINE
    assert rec["frame_to_fill_ms"] == 250.0
    assert [f["slack_ms"] for f in rec["frames"]] == [1600.0] * 3
    late = _slack(T0 + timedelta(seconds=3))
    assert late["slack_ms"] == -400.0 and late["result"] == O.FRAME_AFTER_DEADLINE
    assert late["why"].startswith("the runtime's deadline would have prevented this frame, by "
                                  "400.0 ms")


def test_the_reads_are_annotated_with_their_observations():
    rec = _slack(T0 + timedelta(seconds=1))
    spy = next(r for r in rec["reads"] if r["read"] == "SPY quote")
    assert spy["bid_price_at"] == iso(T0 - timedelta(seconds=0.3))
    assert spy["ask_price_at"] == iso(T0 - timedelta(seconds=0.4))
    assert spy["older_side_at"] == spy["ask_price_at"] and spy["usable"]
    idx = next(r for r in rec["reads"] if r["read"] == "SPX last")
    assert idx["seen_at"] == iso(T0 - timedelta(seconds=1)) and idx["last"] == 6800.25
    assert rec["session_reads_before_the_first_frame"]["took_ms"] == 100.0
    assert "UTC wall clock" in rec["clock"] and "EXCHANGE" in rec["clock"]
    assert "never binds" in rec["rule"]["publication"] and "MEASUREMENT" in \
        rec["measurement_only"]


def test_no_transmitting_frame_is_recorded_and_a_time_rule_is_named():
    rec = _slack(T0, frames=[], refusal="STAGE4_ENTRY_REFUSED: order refused by the pre-trade "
                                        "guard: NOTIONAL_CAP")
    assert rec["result"] == O.NO_FRAME and not rec["staged_time_rule_stopped_the_frame"]
    rec = _slack(T0, frames=[], refusal="order refused by the pre-trade guard: "
                                        "OUTSIDE_LIQUID_HOURS (...)")
    assert rec["result"] == O.NO_FRAME and rec["staged_time_rule_stopped_the_frame"]
    assert rec["why"].startswith("a time rule of the staged runner stopped the frame "
                                 "(OUTSIDE_LIQUID_HOURS")


def test_an_unknown_quote_time_is_not_measured():
    rec = _slack(T0, spy_read={"usable": False, "snapshot_times": _times()})
    assert rec["result"] == O.NOT_MEASURED and rec["slack_ms"] is None


# --- C10a ---------------------------------------------------------------------------------------
def _ev(event, mono, **kw):
    return {"event": event, "order_id": kw.pop("order_id", 104), "mono": mono,
            "at": iso(T0 + timedelta(seconds=mono)), **kw}


def test_the_reply_is_the_first_unsolicited_callback_after_the_send():
    events = [_ev("orderStatus", 0.5, status="Filled"),  # before the send: not the reply
              _ev("orderStatus", 1.05, status="Submitted", lookup=True),  # a lookup's answer
              _ev("error", 1.1, code=161, cls="CANCEL_FAILED")]
    r = O.parent_reply(events, [(161, "Cancel attempted", "CANCEL_FAILED")], order_id=104,
                       sent_mono=1.0, wait_seconds=3.0, waited_until=1.2)
    assert r["kind"] == "REFUSED" and r["code"] == 161 and r["ms_after_send"] == 100.0
    assert r["errors_received"] == [{"code": 161, "text": "Cancel attempted",
                                     "class": "CANCEL_FAILED"}]
    assert O.parent_reply([_ev("error", 1.1, code=202, cls="CANCELLED")], [], order_id=104,
                          sent_mono=1.0, wait_seconds=3.0, waited_until=2)["kind"] == \
        "CANCEL_CONFIRMED"
    assert O.parent_reply([_ev("orderStatus", 1.1, status="Cancelled")], [], order_id=104,
                          sent_mono=1.0, wait_seconds=3.0, waited_until=2)["kind"] == \
        "CANCEL_CONFIRMED"
    assert O.parent_reply([_ev("orderStatus", 1.1, status="Filled")], [], order_id=104,
                          sent_mono=1.0, wait_seconds=3.0, waited_until=2)["kind"] == \
        "STATUS:Filled"
    none = O.parent_reply([_ev("error", 5.0, code=161, cls="CANCEL_FAILED")], [], order_id=104,
                          sent_mono=1.0, wait_seconds=3.0, waited_until=4.0)
    assert none["kind"] == "NO_REPLY" and none["timeout_ms_after_send"] == 3000.0


def _read(**rows):
    return {"exits": {k: {"row": r, "row_working": r is not None and r.get("status") in (
        "PreSubmitted", "Submitted"), "echo_in_open_orders": {"ok": r is not None}}
        for k, r in rows.items()}, "position_read": "1", "own_fills": "1"}


def test_the_fresh_read_is_compared_with_the_one_before_it():
    row = {"status": "PreSubmitted", "quantity": "1", "parent_id": 104, "from_broker": True}
    before = _read(**{"105": row, "106": row})
    assert O.protection_changes(before, _read(**{"105": row, "106": row})) == []
    gone = O.protection_changes(before, _read(**{"105": None, "106": row}))
    assert any(c.startswith("exit 105: not working") for c in gone)
    assert any(c.startswith("exit 105: changed") for c in gone)
    moved = O.protection_changes(before, _read(**{"105": {**row, "parent_id": 0}, "106": row}))
    assert moved == [f"exit 105: changed from {row} to {({**row, 'parent_id': 0})}"]
    pos = O.protection_changes(before, {**_read(**{"105": row, "106": row}),
                                        "position_read": "0"})
    assert pos == ["position_read: 1 before, 0 after"]


# --- C10b ------------------------------------------------------------------------------------------
def _race(*events):
    return O.race_ordering([_ev("SENT_CANCEL", 1.0), *events], entry=104, exits=(105, 106),
                           decided_mono=0.9)


def test_the_two_orderings_and_today_s_path():
    fill = _ev("execDetails", 1.2, shares="1")
    conf = _ev("orderStatus", 1.1, status="Cancelled")
    assert _race(fill, _ev("error", 1.3, code=161, cls="CANCEL_FAILED"))["ordering"] == \
        O.FILL_BEFORE_CANCEL_CONFIRMATION
    r = _race(conf, fill)
    assert (r["result"], r["ordering"]) == (O.OBSERVED, O.CANCEL_CONFIRMED_THEN_FILL)
    assert r["cancel_sent_ms_after_decision"] == 100.0
    assert [c["event"] for c in r["callbacks"]] == ["orderStatus", "execDetails"]
    r = _race(conf)
    assert (r["result"], r["ordering"]) == (O.NOT_OBSERVED_IN_PAPER, O.CANCELLED_UNFILLED)
    assert _race()["ordering"] == O.NO_ANSWER
    before_send = O.race_ordering([_ev("execDetails", 0.95), _ev("SENT_CANCEL", 1.0)], entry=104,
                                  exits=(105, 106), decided_mono=0.9)
    assert before_send["ordering"] == O.FILL_BEFORE_CANCEL_SENT
    assert _race(_ev("orderStatus", 1.1, status="Filled", filled="1"))["result"] == O.OBSERVED
    assert _race(_ev("error", 1.1, code=202, cls="CANCELLED"))["ordering"] == O.CANCELLED_UNFILLED
    assert _race()["partial_fill"].startswith("cannot occur: one share")


# --- the restated rule against the runtime's own (skipped while its module is absent) ---------------
ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "src" / "tradingbot" / "ibkr_orders" / "runtime_binding.py"
needs_runtime = pytest.mark.skipif(not RUNTIME.exists(), reason=(
    "the runtime connection (ibkr_orders/runtime_binding.py) is not in this checkout: the "
    "restated rule cannot drift from it yet"))


@needs_runtime
def test_the_restated_limits_are_the_committed_paper_mappings():
    from tradingbot.runtime import paper
    assert paper.anchor_limits(paper.load_mapping(paper.MAPPING_FILE)) == O.limits()


@needs_runtime
def test_the_restated_deadline_is_the_runtimes():
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    cases = [(T0, T0 + timedelta(seconds=1), T0 + timedelta(seconds=2)),
             (T0, T0 - timedelta(seconds=1), T0 + timedelta(seconds=2)),
             (T0 - timedelta(seconds=88), T0, T0), (T0, None, T0), (None, T0, T0)]
    for pub, idx, spy in cases:
        stub = SimpleNamespace(anchor_limits=O.limits(), _reference="R",
                               _index_read=("R", None, None, idx), _published_at=pub,
                               _spy_seen=spy)
        assert IndexExitPaperBroker.entry_deadline(stub) == O.entry_deadline(pub, idx, spy)


@dataclass(frozen=True)
class _Snap:
    received_at: str
    observed_at_monotonic: float | None
    waited_ms: int | None
    first_tick_ms: int | None
    bid_at_monotonic: float | None
    ask_at_monotonic: float | None
    bid_price_change_monotonic: float | None
    ask_price_change_monotonic: float | None


@needs_runtime
def test_the_restated_price_dating_is_the_runtimes():
    from tradingbot.execution.broker import QuoteQuality
    from tradingbot.ibkr_orders import runtime_binding as R
    for kw in ({}, {"bid_price_change_monotonic": 99.95}, {"ask_at_monotonic": None},
               {"first_tick_ms": None}, {"ask_price_change_monotonic": 99.0}):
        times = _times(**kw)
        snap = _Snap(**times)
        dated = R.price_dated(snap)
        mono = snap.observed_at_monotonic
        ages = tuple(None if s is None else round(mono - s, 3)
                     for s in (dated.bid_at_monotonic, dated.ask_at_monotonic))
        assert ages == O.price_dated_ages(times), kw
        if None not in ages:
            seen = R._older_side(snap, SimpleNamespace(bid_age_seconds=ages[0],
                                                       ask_age_seconds=ages[1]),
                                 SimpleNamespace(quality=QuoteQuality.LIVE))
            assert seen == O.spy_seen(times, True), kw


@needs_runtime
def test_the_restated_index_observation_is_the_runtimes():
    from tradingbot.ibkr_orders.runtime_binding import IndexExitPaperBroker
    src = inspect.getsource(IndexExitPaperBroker.reference_quote)
    for line in ("stamp = datetime.fromisoformat(best.last_trade_time",
                 "observed = datetime.fromisoformat(best.received_at",
                 "seen = min(stamp, observed)"):
        assert line in src, line
