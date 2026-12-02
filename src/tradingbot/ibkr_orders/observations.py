"""paper-test-3's four recorded observations (DECIDED 78 and 79), the SDK-free half: pure functions
over what stage 4 recorded (the session's own events, its reads, the evidence). Nothing here reads,
sends or cancels; the flow that makes the one added cancel (C10a) and the reads is in
``paper_test_3``. NOT authorized to run; see docs/IBKR_PAPER_ORDERS.md ("paper-test-3").

* C10a, the cancel of the FILLED entry: ``parent_reply`` (TWS's reply, or none within the wait),
  ``protection_changes`` (the fresh read against the read before it).
* C10b, the entry's cancel while its fill is unknown (the fill-timeout path): ``race_ordering``
  (the callbacks after the cancel, in arrival order, and which ordering they show).
* C11, the send deadline's slack: the runtime's rule restated (``entry_deadline``,
  ``index_seen``, ``spy_seen``) and ``deadline_slack``. A MEASUREMENT: it changes nothing stage 4
  sends.

The clock of each record is named in it. Times are ISO 8601 UTC strings; never an account.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

# --- C11: the runtime's send deadline of an opening, restated -------------------------------------
# The runtime connection (``tradingbot.ibkr_orders.runtime_binding``) is NOT on this branch's main;
# its rule is restated here, never imported, and tests/test_ibkr_paper_test_3_observations.py
# fails when the two drift (skipped while that module is absent). As built
# (``IndexExitPaperBroker.entry_deadline``): the latest moment an opening may leave is the EARLIEST
# of three observations, each plus its age limit; the limits are the committed paper mapping's
# (``config/paper_runtime_1_sp500.toml``, ``[mapping.entry_anchor]``, read by
# ``tradingbot.runtime.paper.anchor_limits``):
SIGNAL_AGE_LIMIT_SECONDS = 90.0  # max_signal_age_seconds: the post's publication
INDEX_AGE_LIMIT_SECONDS = 5.0  # max_reference_last_age_seconds: the index value's own time
QUOTE_AGE_LIMIT_SECONDS = 3.0  # max_quote_age_seconds: the execution quote's older side
PUBLICATION = "the post's publication + its signal-age limit"
INDEX = "the index value's own time + its age limit"
QUOTE = "the execution quote's older side + its age limit"
# The staged runner has no publication. What stands in for it: the moment stage 4's decision began
# (its first read), the latest a publication could have been. It never binds: the two other
# observations are made after it, within the reads' own bounds, with limits of seconds.
PUBLICATION_STAND_IN = ("no publication in the staged runner: the moment stage 4's decision began "
                        "(its first read) stands in for it, the latest a publication could have "
                        "been; it never binds here (the index and quote observations are made "
                        "after it, with limits of seconds)")
FRAME_BEFORE_DEADLINE = "FRAME_BEFORE_DEADLINE"
FRAME_AFTER_DEADLINE = "FRAME_AFTER_DEADLINE"
NO_FRAME = "NO_FRAME"
NOT_MEASURED = "NOT_MEASURED"
# the guard's time rules, re-checked immediately before every frame: the staged runner's only way
# for a time of its own to stop a frame (it has no send deadline)
TIME_REFUSALS = ("OUTSIDE_LIQUID_HOURS", "LIQUID_HOURS_UNKNOWN", "CLOCK_NOT_AWARE")
# --- C10b ------------------------------------------------------------------------------------------
OBSERVED = "OBSERVED"
NOT_OBSERVED_IN_PAPER = "NOT_OBSERVED_IN_PAPER"
FILL_BEFORE_CANCEL_SENT = "FILL_BEFORE_CANCEL_SENT"
FILL_BEFORE_CANCEL_CONFIRMATION = "FILL_BEFORE_CANCEL_CONFIRMATION"
CANCEL_CONFIRMED_THEN_FILL = "CANCEL_CONFIRMED_THEN_FILL"
CANCELLED_UNFILLED = "CANCELLED_UNFILLED"
NO_ANSWER = "NO_ANSWER"
CANCELLED_TEXT = ("Cancelled", "ApiCancelled")
ORDER_CANCELLED_CODE = 202  # mapping.ORDER_CANCELLED_CODE (SDK-free copy: this module has no SDK)


def _known(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _parse(text) -> datetime | None:
    """An aware datetime from an ISO 8601 string (None when absent, unparsable or naive)."""
    try:
        t = datetime.fromisoformat(text or "")
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo is not None and t.utcoffset() is not None else None


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat(timespec="microseconds")


def _ms(a: datetime | None, b: datetime | None) -> float | None:
    """``a - b`` in milliseconds (signed), or None."""
    return None if a is None or b is None else round((a - b).total_seconds() * 1000, 3)


def limits() -> dict[str, float]:
    """The three age limits as the runtime's ``anchor_limits`` names them (read at call time)."""
    return {"signal": SIGNAL_AGE_LIMIT_SECONDS, "index": INDEX_AGE_LIMIT_SECONDS,
            "quote": QUOTE_AGE_LIMIT_SECONDS}


def entry_deadline(published_at: datetime | None, index_at: datetime | None,
                   spy_at: datetime | None,
                   lim: dict[str, float] | None = None) -> tuple[datetime | None, str]:
    """``IndexExitPaperBroker.entry_deadline``, restated: the earliest of the publication plus its
    signal-age limit, the index value's own time plus its age limit, and the execution quote's
    older side plus its age limit. (None, why) when any of them is unknown."""
    lim = limits() if lim is None else lim
    parts = {PUBLICATION: (published_at, lim.get("signal")), INDEX: (index_at, lim.get("index")),
             QUOTE: (spy_at, lim.get("quote"))}
    missing = [k for k, (t, x) in parts.items() if t is None or not x]
    if missing:
        return None, "unknown: " + "; ".join(missing)
    why, (t, x) = min(parts.items(), key=lambda kv: kv[1][0] + timedelta(seconds=kv[1][1]))
    return t + timedelta(seconds=x), why


def index_seen(last_trade_time: str | None, observed_at: str | None) -> datetime | None:
    """When the index value was true, for the send deadline (``reference_quote``'s ``seen``): the
    earlier of its own last-trade time (the exchange's clock) and the read's receipt time (this
    machine's); None when either is unknown."""
    stamp, observed = _parse(last_trade_time), _parse(observed_at)
    if stamp is None or observed is None:
        return None
    return min(stamp, observed)


def price_dated_ages(times: dict) -> tuple[float | None, float | None]:
    """(bid age, ask age) in seconds at the snapshot's observation, each side dated by its PRICE
    (``runtime_binding.price_dated``): the side's latest price change, else the subscription's
    first tick, never later than the adapter's own side time; then ``mono - stamp`` rounded to the
    millisecond, as ``execution.shadow_quotes.map_snapshot`` puts it in its evidence. ``times``
    are the snapshot's own times (``PaperOrderSession.market_quote``'s ``snapshot_times``)."""
    mono, waited, first = (times.get(k) for k in ("observed_at_monotonic", "waited_ms",
                                                   "first_tick_ms"))
    start = (mono - waited / 1000 + first / 1000
             if _known(mono) and _known(waited) and _known(first) else None)

    def dated(price_change, side_time):
        t = price_change if _known(price_change) else start
        return None if t is None or not _known(side_time) else min(t, side_time)

    out = []
    for side in ("bid", "ask"):
        stamp = dated(times.get(f"{side}_price_change_monotonic"), times.get(f"{side}_at_monotonic"))
        out.append(round(mono - stamp, 3) if _known(mono) and stamp is not None else None)
    return out[0], out[1]


def spy_seen(times: dict | None, live: bool) -> datetime | None:
    """When the older side of a LIVE execution quote was true (``runtime_binding._older_side``):
    the snapshot's own receipt time less the older side's price-dated age. None unless LIVE with
    both ages and the receipt time known."""
    if not live or not times:
        return None
    ages = price_dated_ages(times)
    observed = _parse(times.get("received_at"))
    if observed is None or any(a is None for a in ages):
        return None
    return observed - timedelta(seconds=max(ages))


def deadline_slack(*, decision_reads: list[dict], spy_read: dict | None, index_read: dict | None,
                   frames: list[dict], fill_at: str | None, bracket_at: str | None,
                   refusal: str | None) -> dict:
    """C11 for stage 4's entry: the decision's reads in the order they ran with their durations,
    each observation's time, the ACTUAL SEND DEADLINE by the runtime's rule from these reads, the
    outbound frames of the bracket and the SIGNED slack of each (deadline minus frame, in ms:
    positive, the frame left before the deadline), the transmitting frame's slack and its time to
    the fill. ONE clock: this machine's UTC wall clock (``datetime.now(UTC)``, the clock the
    runtime's check before every frame reads). The broker's own times are related to it as stated
    in ``clock``."""
    out: dict = {
        "clock": ("this machine's UTC wall clock (datetime.now(UTC)), the clock the runtime's "
                  "deadline check before every frame reads; every instant below is on it. The "
                  "index's last-trade time is the EXCHANGE's clock (whole seconds), related to "
                  "this one only by the machine's clock synchronisation; SPY's sides are dated "
                  "by this machine's receipt of their latest price (the adapter's monotonic "
                  "stamps, subtracted from the snapshot's own receipt time)"),
        "rule": {"source": "runtime_binding.IndexExitPaperBroker.entry_deadline (restated in "
                           "observations.entry_deadline; the runtime's module is not imported)",
                 "limits_seconds": limits(), "publication": PUBLICATION_STAND_IN},
        "measurement_only": ("a MEASUREMENT: stage 4 sends exactly what it sent before; no "
                             "deadline of its own stops a frame of the staged runner"),
    }
    reads = [dict(r) for r in decision_reads or ()]
    spy = dict(spy_read or {})
    idx = dict((index_read or {}).get("deciding") or {})
    times = spy.get("snapshot_times") or {}
    spy_live = bool(spy.get("usable"))
    bid_age, ask_age = price_dated_ages(times) if times else (None, None)
    received = _parse(times.get("received_at"))
    spy_at = spy_seen(times, spy_live)
    idx_at = index_seen(idx.get("last_trade_time"), idx.get("observed_at"))
    for r in reads:  # each observation's time beside its read
        if r.get("read") == "SPY quote":
            r.update(received_at=_iso(received), bid_price_age_seconds=bid_age,
                     ask_price_age_seconds=ask_age,
                     bid_price_at=_iso(None if received is None or bid_age is None
                                       else received - timedelta(seconds=bid_age)),
                     ask_price_at=_iso(None if received is None or ask_age is None
                                       else received - timedelta(seconds=ask_age)),
                     older_side_at=_iso(spy_at), usable=spy_live)
        elif r.get("read") == "SPX last":
            r.update(last=idx.get("last"), last_trade_time=idx.get("last_trade_time"),
                     observed_at=idx.get("observed_at"), seen_at=_iso(idx_at),
                     usable=bool((index_read or {}).get("usable")))
    started = _parse(reads[0].get("started_at")) if reads else None
    deadline, why = entry_deadline(started, idx_at, spy_at)
    out["reads"] = reads
    out["deadline"] = {"at": _iso(deadline), "binding": why,
                       "parts": {PUBLICATION: _iso(None if started is None else started
                                                   + timedelta(seconds=SIGNAL_AGE_LIMIT_SECONDS)),
                                 INDEX: _iso(None if idx_at is None else idx_at
                                             + timedelta(seconds=INDEX_AGE_LIMIT_SECONDS)),
                                 QUOTE: _iso(None if spy_at is None else spy_at
                                             + timedelta(seconds=QUOTE_AGE_LIMIT_SECONDS))}}
    bracket = _parse(bracket_at)
    sent = []
    for f in frames:
        at = _parse(f.get("at"))
        sent.append({"order_id": f.get("order_id"), "transmit": bool(f.get("transmit")),
                     "at": _iso(at), "ms_after_bracket_call": _ms(at, bracket),
                     "slack_ms": _ms(deadline, at)})
    out["frames"] = sent
    if reads and bracket is not None:  # the session's own reads inside ``place``, untimed singly
        first = _parse(sent[0]["at"]) if sent else None
        out["session_reads_before_the_first_frame"] = {
            "what": ("inside the session's place: the position, the open orders, an order id, "
                     "a SPY quote to value the market exits (and, at the session's first "
                     "submission, its count at the broker); not timed one by one"),
            "started_at": _iso(bracket), "first_frame_at": _iso(first),
            "took_ms": _ms(first, bracket)}
    transmitting = next((f for f in sent if f["transmit"]), None)
    if transmitting is None:
        time_rule = next((c for c in TIME_REFUSALS if refusal and c in refusal), None)
        out.update(result=NO_FRAME, slack_ms=None, transmitting_frame=None, frame_to_fill_ms=None,
                   why=("no transmitting frame left" + (f": {refusal}" if refusal else "")),
                   staged_time_rule_stopped_the_frame=time_rule is not None)
        if time_rule is not None:
            out["why"] = (f"a time rule of the staged runner stopped the frame ({time_rule}, the "
                          f"guard's re-check immediately before it): {refusal}")
        return out
    fill = _parse(fill_at)
    out["transmitting_frame"] = transmitting
    out["slack_ms"] = transmitting["slack_ms"]
    out["frame_to_fill_ms"] = _ms(fill, _parse(transmitting["at"]))
    if deadline is None or transmitting["slack_ms"] is None:
        out.update(result=NOT_MEASURED, why=f"the deadline is {why}")
    elif transmitting["slack_ms"] >= 0:
        out.update(result=FRAME_BEFORE_DEADLINE,
                   why=f"the transmitting frame left {transmitting['slack_ms']} ms before the "
                       f"deadline ({why})")
    else:
        out.update(result=FRAME_AFTER_DEADLINE,
                   why=(f"the runtime's deadline would have prevented this frame, by "
                        f"{-transmitting['slack_ms']} ms ({why}); the staged runner has no "
                        "deadline of its own and sent it"))
    return out


# --- C10a: the cancel of the FILLED entry ----------------------------------------------------------
def parent_reply(events: list[dict], errors: list, *, order_id: int, sent_mono: float,
                 wait_seconds: float, waited_until: float) -> dict:
    """TWS's reply to the cancel of ``order_id`` sent at ``sent_mono`` (the session's monotonic
    clock): the FIRST callback for that order after the send that is not a lookup's answer (an
    error with its code and text as received; a status; an open-order message), or NO_REPLY when
    none came before ``waited_until`` (the session's cancel wait). ``errors``: the order's errors
    received since the send, as the session keeps them ((code, text, class))."""
    mine = [e for e in events if e.get("order_id") == order_id and e.get("mono", 0) > sent_mono
            and e.get("event") in ("error", "orderStatus", "openOrder")]
    first = next((e for e in mine if not e.get("lookup")), None)
    texts = [{"code": c, "text": m, "class": k} for c, m, k in errors]
    if first is None or first["mono"] > waited_until:
        return {"kind": "NO_REPLY", "wait_seconds": wait_seconds,
                "timeout_ms_after_send": round((waited_until - sent_mono) * 1000, 3),
                "errors_received": texts}
    ev = first["event"]
    if ev == "error":
        cls = first.get("cls")
        kind = ("CANCEL_CONFIRMED" if first.get("code") == ORDER_CANCELLED_CODE else
                "REFUSED" if cls == "CANCEL_FAILED" else f"ERROR:{cls}")
    elif ev == "orderStatus":
        status = first.get("status")
        kind = "CANCEL_CONFIRMED" if status in CANCELLED_TEXT else f"STATUS:{status}"
    else:
        kind = f"OPEN_ORDER:{first.get('status')}"
    return {"kind": kind, "event": ev, "code": first.get("code"), "status": first.get("status"),
            "at": first.get("at"), "ms_after_send": round((first["mono"] - sent_mono) * 1000, 3),
            "errors_received": texts}


def callbacks_after(events: list[dict], ids, after_mono: float) -> list[dict]:
    """Every callback for ``ids`` after ``after_mono``, in arrival order, with its delay in ms on
    the session's monotonic clock (lookup answers marked)."""
    out = []
    for e in events:
        if e.get("order_id") in ids and e.get("mono", 0) > after_mono and e.get("event") in (
                "error", "orderStatus", "openOrder", "execDetails"):
            out.append({k: e.get(k) for k in ("order_id", "event", "status", "filled", "shares",
                                              "code", "cls", "lookup", "at")}
                       | {"ms_after": round((e["mono"] - after_mono) * 1000, 3)})
    return out


def protection_changes(before: dict | None, after: dict | None) -> list[str]:
    """How the fresh read of both exits and the position differs from the read before it
    (``_Lifecycle.protection``'s records): an exit missing, changed (status, quantity, parent,
    listed by the broker, its echo) or no longer working; the position. Empty: exactly as
    before."""
    before, after = before or {}, after or {}
    out = []
    for k, b in (before.get("exits") or {}).items():
        a = (after.get("exits") or {}).get(k)
        if a is None:
            out.append(f"exit {k}: not in the fresh read")
            continue
        if not a.get("row_working"):
            out.append(f"exit {k}: not working in the broker's open orders "
                       f"({a.get('row') or 'not listed'})")
        if (a.get("row") or {}) != (b.get("row") or {}):
            out.append(f"exit {k}: changed from {b.get('row')} to {a.get('row')}")
        if not (a.get("echo_in_open_orders") or {}).get("ok"):
            out.append(f"exit {k}: its echo differs "
                       f"({(a.get('echo_in_open_orders') or {}).get('differences')})")
    for name in ("position_read", "own_fills"):
        if before.get(name) != after.get(name):
            out.append(f"{name}: {before.get(name)} before, {after.get(name)} after")
    return out


# --- C10b: the entry's cancel while its fill is unknown ------------------------------------------
def _filled(e: dict) -> bool:
    if e.get("event") == "execDetails":
        return True
    if e.get("event") != "orderStatus":
        return False
    try:
        return e.get("status") == "Filled" or Decimal(str(e.get("filled") or 0)) > 0
    except (InvalidOperation, ValueError):
        return e.get("status") == "Filled"


def _confirmed(e: dict) -> bool:
    return ((e.get("event") == "orderStatus" and e.get("status") in CANCELLED_TEXT)
            or (e.get("event") == "error" and e.get("code") == ORDER_CANCELLED_CODE))


def race_ordering(events: list[dict], *, entry: int, exits: tuple[int, ...],
                  decided_mono: float) -> dict:
    """C10b from the session's own events (one clock: the session's monotonic clock; each event's
    UTC wall time beside it): when the entry's cancel was sent (the first after ``decided_mono``,
    the moment the stage decided to cancel), every callback for the entry and its exits after
    that decision in arrival order, and the ordering they show. OBSERVED: a fill of the entry was
    reported after the cancel was decided (before it was sent; after it was sent and before any
    confirmation of it; or after its confirmation). NOT_OBSERVED_IN_PAPER: no overlap (the cancel
    confirmed and no fill; or no answer). One share: a partial fill cannot occur."""
    sent = next((e for e in events if e.get("order_id") == entry and e.get("event") == "SENT_CANCEL"
                 and e.get("mono", 0) >= decided_mono), None)
    calls = callbacks_after(events, (entry, *exits), decided_mono)
    mine = [e for e in events if e.get("order_id") == entry and e.get("mono", 0) > decided_mono]
    fill = next((e for e in mine if _filled(e)), None)
    conf = next((e for e in mine if _confirmed(e)), None)
    out: dict = {"clock": "the session's monotonic clock (ms after the decision to cancel); each "
                          "event's UTC wall time beside it",
                 "cancel_sent_at": None if sent is None else sent.get("at"),
                 "cancel_sent_ms_after_decision": None if sent is None
                 else round((sent["mono"] - decided_mono) * 1000, 3),
                 "callbacks": calls,
                 "fill_reported_at": None if fill is None else fill.get("at"),
                 "cancel_confirmed_at": None if conf is None else conf.get("at"),
                 "partial_fill": "cannot occur: one share (quantity 1)"}
    if fill is not None:
        if sent is None or fill["mono"] < sent["mono"]:
            ordering = FILL_BEFORE_CANCEL_SENT
        elif conf is None or fill["mono"] < conf["mono"]:
            ordering = FILL_BEFORE_CANCEL_CONFIRMATION
        else:
            ordering = CANCEL_CONFIRMED_THEN_FILL
        out.update(result=OBSERVED, ordering=ordering)
    elif conf is not None:
        out.update(result=NOT_OBSERVED_IN_PAPER, ordering=CANCELLED_UNFILLED)
    else:
        out.update(result=NOT_OBSERVED_IN_PAPER, ordering=NO_ANSWER)
    return out
