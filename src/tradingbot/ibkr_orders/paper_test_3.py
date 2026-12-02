"""paper-test-3: one share of SPY with broker-held protection that the S&P 500 index fires.
CONNECTS to TWS and PLACES PAPER ORDERS; run only one owner-approved stage at a time
(docs/IBKR_PAPER_ORDERS.md, "paper-test-3"). The stage plan is ``experiment.PAPER_TEST_3_PLAN``.

=============================== ============================================== ===========
stage                           what it does                                   submissions
=============================== ============================================== ===========
``stage0-refusal``              Read-Only ON: order mode must refuse to start          0
``stage1-lookups``              reads only: SPY 0, no SPY order, LIVE SPY, LIVE SPX    0
``stage2-conditional-single``   BUY 1 SPY LMT at 80% of the bid, released only when    1
                                SPX <= -10%: acknowledged, echoed, cancelled
``stage3-conditional-bracket``  BUY 1 SPY LMT at 90% of the bid as a parent with two   3
                                index exits in one group (SPX <= -3%, >= +3%);
                                the parent cancelled,
                                5 s of watching what TWS does to the exits
``stage4-index-lifecycle``      BUY 1 at the ask with two index exits (-1.5% / +1.5%), at most 9
                                protection confirmed, the stop exit raised 10 points,
                                then moved 5 points ABOVE the index so that it fires
``abort``                       cancels this client's working orders by id             0
=============================== ============================================== ===========

Stage 4 also records four observations (DECIDED 78 and 79; no submission, each with its own line
in the capability table): C10a ONE cancel of the filled entry once its protection is confirmed
twice (``_Lifecycle.parent_cancel``), C10b its existing entry-timeout path instrumented
(``_Lifecycle.abandon``), C11 the send deadline's slack (``observations.deadline_slack``, a
measurement), and C9 a read-only reconnect after a flat ending (``_reconnect_evidence``).

THE MAIN HAZARD: once one exit has sold the share, the other exit is a market SELL that would open
a short if it ever fired. The two exits are one one-cancels-all group; the moment either reports
any fill, ``_secure_sibling`` confirms the other cancelled (by the broker within
``SIBLING_WAIT_SECONDS``, else by this runner, confirmed by a read) and HALTS with the instruction
to cancel it in TWS at once, naming it, when it cannot. No stage ends passed with a working SPY
order. Halts as in paper-test-2: the first unknown outcome, missing acknowledgement, unconfirmed
cancel, unexpected fill or position disagreement ends the stage; nothing is re-sent.
"""
from __future__ import annotations

import sys
import time
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import pairwise

from tradingbot.execution.broker import OrderStatus
from tradingbot.ibkr.errors import IbkrError, ReadOnlyViolation
from tradingbot.ibkr.redact import redact_accounts
from tradingbot.ibkr_orders import experiment as X
from tradingbot.ibkr_orders import observations as O
from tradingbot.ibkr_orders.conditions import (
    ABOVE,
    BELOW,
    IndexTrigger,
    echo_differences,
    index_exit_spec,
    sent_as_dict,
)
from tradingbot.ibkr_orders.mapping import FINAL_STATUSES
from tradingbot.ibkr_orders.records import (
    AmendRejected,
    OrderOutcomeUnknown,
    OrderRefused,
    OrderSpec,
    PartialBracket,
)

# --- the fixed plan's numbers (Part A of the owner's proposal; code constants) --------------------
# stage 2: the condition "SPX at or below the live last - 10%": as false and as far as "+10%", in
# the direction (isMore false) whose echo TWS might omit, probed here with no exposure because
# stage 3, where it is first needed, cannot be repeated (the lead's change; the owner's to accept)
FAR_BELOW = Decimal("0.90")
# stage 2: the BUY limit a FIFTH under the bid (80%, rounded down to the tick; the independent
# review's recommendation, adopted by the lead; the owner's to accept at merge). Under BELOW the
# index falling would also move SPY towards the limit: a fill would then need a fall beyond the
# level at which trading closes for the day. Stage 3's parent (no condition) stays at
# experiment.UNFILLABLE_FRACTION (a tenth under), which paper-test-2 shares and is not changed.
STAGE2_LIMIT_FRACTION = Decimal("0.80")
BRACKET_DISTANCE = Decimal("0.03")  # stage 3: the exits 3% under and over the live SPX last
LIFECYCLE_DISTANCE = Decimal("0.015")  # stage 4: the exits 1.5% under and over the live SPX last
STOP_RAISE_POINTS = Decimal(10)  # stage 4: the stop exit's level raised by 10 index points
TRIGGER_POINTS = Decimal(5)  # stage 4: the stop exit's level moved 5 points ABOVE the index
TRIGGER_WAIT_SECONDS = 20.0  # stage 4: the release, its fill and the sibling's cancel, from the send
CHILD_OBSERVE_SECONDS = 5.0  # stage 3: after the parent's confirmed cancel, before any child cancel
SIBLING_WAIT_SECONDS = 2.0  # an exit filled: the broker's own cancel of the sibling, before ours
INDEX_MAX_AGE_SECONDS = 5  # the SPX last's own timestamp at most this old (DECIDED 66: 5 s)
INDEX_READ_SECONDS = 20.0  # a bounded index read (reads only)
INDEX_POLL_SECONDS = 0.1
INDEX_CADENCE_SECONDS = 10.0  # stage 1: the index's prints watched this long (evidence only)
WATCH_SECONDS = 0.05  # how often a wait looks at the exits' fills (the hazard)
CLOSE_ATTEMPTS = 2  # the fallback close, as paper-test-2
LIVE = "LIVE"

# Every ending a paper-test-3 stage (or its abort) can report other than a pass. Each message is
# "<RESULT>: <cause>. Now: <state as read>. <what the owner does>".
ENDINGS = frozenset({
    "STAGE1_QUOTE_NOT_USABLE", "STAGE1_INDEX_NOT_RESOLVED", "STAGE1_NOT_FLAT",
    "STAGE2_NO_USABLE_QUOTE", "STAGE2_REFUSED", "STAGE2_ACK_UNKNOWN_HALTED", "STAGE2_REJECTED",
    "STAGE2_UNEXPECTED_FILL", "STAGE2_CANCEL_NOT_CONFIRMED_BY_READ", "STAGE2_ACK_NOT_BY_CALLBACK",
    "STAGE2_ECHO_MISMATCH", "STAGE2_FAILED", "STAGE2_WIRE_REFUSED",
    "STAGE3_NO_USABLE_QUOTE", "STAGE3_REFUSED", "STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED",
    "STAGE3_ACK_UNKNOWN_HALTED", "STAGE3_UNEXPECTED_FILL", "STAGE3_PARENT_NOT_CONFIRMED_CANCELLED",
    "STAGE3_CANCEL_NOT_CONFIRMED_BY_READ", "STAGE3_ACK_NOT_BY_CALLBACK", "STAGE3_ECHO_MISMATCH",
    "STAGE3_FAILED", "STAGE3_BOTH_EXITS_FILLED", "STAGE3_SIBLING_NOT_CONFIRMED_CANCELLED",
    "STAGE4_NO_USABLE_QUOTE", "STAGE4_ENTRY_REFUSED",
    "STAGE4_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "STAGE4_ACK_UNKNOWN_HALTED",
    "STAGE4_ACK_NOT_BY_CALLBACK", "STAGE4_ECHO_MISMATCH", "STAGE4_EXIT_FILLED_UNEXPECTEDLY",
    "STAGE4_ENTRY_NOT_FILLED", "STAGE4_ENTRY_NOT_CONFIRMED_CANCELLED",
    "STAGE4_CANCEL_NOT_CONFIRMED_BY_READ", "STAGE4_PROTECTION_UNCONFIRMED",
    "STAGE4_PROTECTION_LOST", "STAGE4_POSITION_DISAGREEMENT", "STAGE4_RAISE_OUTCOME_UNKNOWN",
    "STAGE4_RAISE_NOT_ECHOED", "STAGE4_TRIGGER_NO_INDEX", "STAGE4_TRIGGER_NOT_SENT",
    "STAGE4_TRIGGER_REJECTED", "STAGE4_TRIGGER_OUTCOME_UNKNOWN", "STAGE4_TRIGGER_NOT_RELEASED",
    "STAGE4_TARGET_EXIT_FILLED", "STAGE4_TRIGGER_LATE", "STAGE4_SIBLING_CANCELLED_BY_RUNNER",
    "STAGE4_NOT_CLEAN", "STAGE4_BOTH_EXITS_FILLED", "STAGE4_SIBLING_NOT_CONFIRMED_CANCELLED",
    "STAGE4_CLOSE_NO_QUOTE", "STAGE4_EXIT_CANCEL_NOT_CONFIRMED",
    "STAGE4_PROTECTION_CANCEL_NOT_CONFIRMED", "STAGE4_CLOSE_REFUSED",
    "STAGE4_CLOSE_OUTCOME_UNKNOWN", "STAGE4_CLOSE_NOT_FILLED", "STAGE4_PROTECTION_NOT_RESTORED",
    "STAGE4_INTERRUPTED", "STAGE4_PROTECTION_LOST_AT_PARENT_CANCEL",
    "ABORT_EXIT_LEFT_WORKING", "ABORT_NOT_FLAT_NO_EXIT", "ABORT_SHORT_POSITION",
    "ABORT_ORDERS_NOT_READ"})


# --- reads ------------------------------------------------------------------------------------------
def _snap(value: Decimal, tick: Decimal, rounding) -> Decimal:
    return (value / tick).to_integral_value(rounding=rounding) * tick


def _spy_quote(s, stop=None) -> tuple[object | None, list[dict]]:
    """READS ONLY, bounded by ``X.QUOTE_RETRY_SECONDS``: the first SPY read that is LIVE (market
    data type 1), two-sided (bid not above ask) with each side at most the caps' age
    (``market_quote_max_age_seconds``, 3 s) old. Returns (that ``MarketQuote`` or None, every
    read as evidence). ``stop`` (stage 4: a protective exit's fill): looked at before every
    read; when it returns something the reads end with no quote."""
    limit = s.caps.market_quote_max_age_seconds
    reads: list[dict] = []
    deadline = time.monotonic() + X.QUOTE_RETRY_SECONDS
    while True:
        hit = stop() if stop is not None else None
        if hit:
            reads.append({"usable": False, "stopped_by": f"order {hit} reported a fill"})
            return None, reads
        mq = None
        try:
            mq, rec = s.market_quote()
            now = s._now()
            ages = [None if at is None else round((now - at).total_seconds(), 3)
                    for at in (mq.bid_at, mq.ask_at)]
            ok = (mq.live and mq.bid is not None and mq.ask is not None and mq.bid > 0
                  and mq.ask > 0 and mq.bid <= mq.ask
                  and all(a is not None and 0 <= a <= limit for a in ages))
            rec = {**rec, "bid_age_seconds": ages[0], "ask_age_seconds": ages[1], "usable": ok}
        except Exception as exc:  # noqa: BLE001 - evidence: the read failed, nothing was sent
            ok, rec = False, {"usable": False,
                              "error": redact_accounts(f"{type(exc).__name__}: {exc}")}
        reads.append(rec)
        if ok or time.monotonic() >= deadline:
            return (mq if ok else None), reads
        time.sleep(X.POLL_SECONDS)


def _index_rec(q) -> dict:
    return {"last": q.last, "last_trade_time": q.last_trade_time,
            "age_seconds": q.quote_age_seconds, "market_data_type": q.market_data_type,
            "quality": getattr(q.quality, "value", q.quality),
            "quality_reason": q.quality_reason, "flags": list(q.flags),
            "last_prints": q.tick_counts.get("LAST", 0), "observed_at": q.received_at}


def _index_ok(q) -> bool:
    age = q.quote_age_seconds
    return (getattr(q.quality, "value", q.quality) == LIVE and q.market_data_type == 1
            and q.last is not None and q.last > 0 and bool(q.last_trade_time)
            and not str(q.last_trade_time).startswith("unparsed")
            and age is not None and 0 <= age <= INDEX_MAX_AGE_SECONDS)


def _index_read(stream, stop=None) -> tuple[Decimal | None, dict]:
    """READS ONLY, bounded by ``INDEX_READ_SECONDS``: the held index stream until its LAST is
    LIVE (type 1) with its own timestamp at most ``INDEX_MAX_AGE_SECONDS`` old. Returns (that
    last or None, the read as evidence: the first and the deciding snapshot and the count).
    ``stop`` (stage 4: an exit's fill): looked at before every poll; when it returns something
    the read ends at once with no last (``stopped_by``)."""
    deadline = time.monotonic() + INDEX_READ_SECONDS
    first, polls = None, 0
    while True:
        hit = stop() if stop is not None else None
        if hit:
            return None, {"usable": False, "reads": polls, "first": first,
                          "deciding": None, "stopped_by": f"exit {hit} reported a fill",
                          "max_age_seconds": INDEX_MAX_AGE_SECONDS}
        polls += 1
        try:
            q = stream.latest()
            rec = _index_rec(q)
            ok = _index_ok(q)
        except Exception as exc:  # noqa: BLE001 - evidence; the read failed
            q, ok, rec = None, False, {"error": redact_accounts(f"{type(exc).__name__}: {exc}")}
        first = first or rec
        if ok or time.monotonic() >= deadline:
            out = {"usable": ok, "reads": polls, "first": first, "deciding": rec,
                   "max_age_seconds": INDEX_MAX_AGE_SECONDS}
            return (Decimal(str(q.last)) if ok else None), out
        time.sleep(INDEX_POLL_SECONDS)


def _index_cadence(stream, seconds: float) -> dict:
    """READS ONLY, for ``seconds``: every new LAST print the held index stream counts, with its
    value, its own exchange time, its age at receipt, its market-data type and when this loop
    saw it; the gaps between them. Evidence only: nothing passes or fails on it (the trigger of
    stage 4 needs prints often enough within its 20 s)."""
    prints: list[dict] = []
    seen, errors = None, []
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        try:
            q = stream.latest()
            n = q.tick_counts.get("LAST", 0)
            if seen is not None and n > seen:
                prints.append({"last": q.last, "last_trade_time": q.last_trade_time,
                               "age_seconds": q.quote_age_seconds,
                               "market_data_type": q.market_data_type, "new_prints": n - seen,
                               "received_at": q.received_at,
                               "seen_seconds": round(time.monotonic() - t0, 3)})
            seen = n
        except Exception as exc:  # noqa: BLE001 - evidence; the watch ends
            errors.append(redact_accounts(f"{type(exc).__name__}: {exc}"))
            break
        time.sleep(INDEX_POLL_SECONDS)
    gaps = [round(b["seen_seconds"] - a["seen_seconds"], 3) for a, b in pairwise(prints)]
    return {"seconds": seconds, "prints_seen": len(prints),
            "distinct_trade_times": len({x["last_trade_time"] for x in prints}),
            "max_gap_seconds": max(gaps, default=None), "gaps_seconds": gaps,
            "prints": prints, "errors": errors}


def _exec_row(e) -> dict:
    """An execution WITH its price (paper-test-2's evidence lacked the fill prices)."""
    return {"order_id": e.order_id, "order_ref": e.order_ref, "experiment_prefix": e.experiment,
            "perm_id_present": e.perm_id > 0, "side": e.side, "shares": str(e.shares),
            "price": str(e.price), "time": e.time, "exec_id": e.exec_id}


def _lookups(s) -> dict:
    return {
        "open_orders": X._lookup("open_orders", s.open_orders, X._row),
        "executions": X._lookup("executions", s.executions, _exec_row),
        "completed_orders": X._lookup("completed_orders", s.completed_orders, X._row),
        "positions": X._lookup("positions", s.positions, lambda r: {
            "con_id": r.con_id, "symbol": r.symbol, "quantity": str(r.quantity)}),
    }


# --- what the reads show, and what the owner does (SPY wording) -----------------------------------
NO_TOUCH_WHILE_RUNNING = ("Never sell, buy or cancel by hand in TWS while this script is still "
                          "running.")
WAIT_FOR_CANCELLED = ("While any closing limit of this experiment shows working or "
                      "PendingCancel in the TWS window (whoever cancelled it), do not sell by hand "
                      "and do nothing more than step (1) says; wait until it shows Cancelled or "
                      "Filled.")
# B4: a market SELL must never be left working on a share that is gone, and nothing may delay
# its cancel: the owner cancels the index exits in TWS the moment a sale shows Filled, and a
# resting closing limit the moment an index exit shows Filled; abort comes after, to check.
MANUAL_SALE = ("The moment your sale shows Filled, cancel every SPY index exit of this "
               "experiment in the TWS window at once (it would sell a share you no longer hold); "
               "if an index exit shows Filled while your sale still rests, cancel your sale at "
               "once.")
TWS_PROCEDURE = (
    NO_TOUCH_WHILE_RUNNING + " In the TWS window: (1) if an index exit of this experiment (a SELL "
    "of the share at market that the index releases) shows Filled while its sibling exit still "
    "shows working, cancel that sibling at once; if an index exit shows Filled while a closing "
    "limit of this experiment (this script's or yours) still rests, cancel that closing limit at "
    "once. (2) Open the Trades panel: if it already shows a sale of this experiment today, do not "
    "sell in step (4). (3) Cancel a resting closing limit of this experiment only if you can see "
    "it working there, never an index exit while TWS shows the share held. " + WAIT_FOR_CANCELLED
    + " (4) Look at the SPY position in the TWS window. If it shows 0: do NOT sell, and cancel "
    "at once every SPY index exit of this experiment still working there. Only if it shows 1 "
    "(and step (2) found no sale): sell 1 there with a limit at the bid (lower it a tick at a "
    "time until it fills). " + MANUAL_SALE + " If it shows -1 (for any reason): cancel every "
    "working order of this experiment there, then buy 1 with a limit at the ask (raise it a tick "
    "at a time until it fills) and wait until it shows 0. (5) Only then run abort, to check: it "
    "re-reads and cancels this client's orders only when it reads the account flat; if it "
    "reports an exit left working while TWS shows 0, cancel that index exit in the TWS window "
    "yourself at once.")
HALT_RECONCILE = (
    "Reconcile by hand in TWS: look at the SPY position and every SPY order of this experiment in "
    "the TWS window and settle them there yourself; this script cancels nothing more. If a SPY "
    "exit shows Filled while its sibling exit still shows working, cancel that sibling at once. "
    "If TWS shows SPY 0 while an index exit of this experiment still works, cancel that exit at "
    "once. If you sell the share there by hand while an index exit works, both of the next two "
    "rules apply. "
    + MANUAL_SALE
    + " Afterwards, only if you choose to, abort can cancel this client's orders that are still "
    "working (it re-reads first and never cancels an index exit while a share is held).")
ABORT_EXIT_NOTE = ("Cancel that SPY exit in the TWS window yourself at once if the TWS window "
                   "shows SPY 0 (for example after your manual sale): it is still working and "
                   "would sell a share you no longer hold. If TWS shows 1, leave it working.")


def _protective(o) -> bool:
    """An index exit (or any protective SELL) of this client."""
    return o.own and o.action == "SELL" and o.order_type in ("MKT", "STP")


def _read_state(s) -> dict:
    """Reads only. ``held`` only when the position read and the experiment's own fills agree;
    an exit counts as working ONLY when the BROKER's open-orders answer shows it PreSubmitted or
    Submitted (never a row the session adds from its own state)."""
    state: dict = {"position_read": None, "own_fills": None, "agree": False, "held": None,
                   "stop_working": False, "stop_status": None, "close_working": False,
                   "own_working": None, "exits_working": [], "exits_not_in_broker_answer": [],
                   "stop_read": "broker answer only", "read_errors": []}
    con_id = s.contract.con_id
    try:
        read = sum((r.quantity for r in s.positions() if r.con_id == con_id), Decimal(0))
        state["position_read"] = str(read)
        implied = s._implied_position(con_id)
        state["own_fills"] = None if implied is None else str(implied)
        if implied is not None and implied == read:
            state["agree"], state["held"] = True, str(read)
    except Exception as exc:  # noqa: BLE001 - evidence: unknown is reported as unknown
        state["read_errors"].append(redact_accounts(f"positions: {exc}"))
    try:
        own = [o for o in s.open_orders() if o.own]
    except Exception as exc:  # noqa: BLE001
        state["read_errors"].append(redact_accounts(f"open orders: {exc}"))
        return state
    exits = [o for o in own if _protective(o)]
    shown = [o for o in exits if o.reason != X.LOCAL_ONLY]
    state["own_working"] = len(own)
    state["exits_not_in_broker_answer"] = [o.order_id for o in exits if o.reason == X.LOCAL_ONLY]
    working = [o for o in shown if o.status in X.STOP_WORKING_STATUSES]
    state["exits_working"] = [o.order_id for o in working]
    state["stop_status"] = ",".join(f"{o.order_id}:{o.status.value}" for o in shown) or None
    state["stop_working"] = bool(working)
    state["close_working"] = any(o.action == "SELL" and o.order_type == "LMT" for o in own)
    return state


def _position_state(s) -> dict:
    deadline = time.monotonic() + X.POSITION_SETTLE_SECONDS
    while True:
        state = _read_state(s)
        if (state["agree"] and state["own_working"] is not None) or time.monotonic() >= deadline:
            return state
        time.sleep(X.POLL_SECONDS)


def _state_text(state: dict) -> tuple[str, str, Decimal | None]:
    read, fills = state.get("position_read"), state.get("own_fills")
    if state.get("agree"):
        held = Decimal(state["held"])
        head = (f"this script reads a SPY position of {held} (the broker's read and the "
                "experiment's own fills agree). ")
    elif read is None:
        head, held = f"the broker's position could not be read: {X.NO_SELL_ON_NUMBERS}. ", None
    else:
        head = (f"the broker's position read {read} and the experiment's own fills "
                f"{fills if fills is not None else 'unknown'} disagree: {X.NO_SELL_ON_NUMBERS}. ")
        held = None
    if state.get("own_working") is None:
        orders = "This client's working orders could not be read: check them in TWS. "
    else:
        orders = (f"Index exit(s) working as the broker shows them ({state['stop_status']}). "
                  if state["stop_working"] else
                  "No index exit of this client is working: if TWS shows 1, the share is "
                  "UNPROTECTED. ")
        if state["close_working"]:
            orders += "A closing limit of this client is resting. "
        if state.get("exits_not_in_broker_answer"):
            orders += (f"Exit order(s) {state['exits_not_in_broker_answer']} of this client are "
                       "not in the broker's open-orders answer: check them in TWS. ")
    return head, orders, held


def _instruction(state: dict) -> str:
    head, orders, held = _state_text(state)
    if held is not None and held == 0 and state.get("own_working") is not None:
        if state["own_working"] and state.get("stop_working"):  # a market SELL on no share
            return (head + orders + "AN INDEX EXIT IS WORKING WHILE NO SHARE IS HELD: cancel "
                    "every SPY index exit of this experiment in the TWS window at once (it would "
                    "sell a share that is not held); only then run abort, to cancel this "
                    "client's other working orders and check, and confirm in TWS that the SPY "
                    "position is 0 and no SPY order is working (if not: the Emergency stop "
                    "section).")
        if state["own_working"]:
            return (head + orders + f"Run abort to cancel this client's {state['own_working']} "
                    "working order(s), then confirm in TWS that the SPY position is 0 and no SPY "
                    "order is working (if not: the Emergency stop section).")
        return (head + orders + "Nothing to do; confirm in TWS that the SPY position is 0 and no "
                "SPY order is working.")
    return head + orders + TWS_PROCEDURE


def _ending(result: str, what: str, state: dict) -> str:
    return f"{result}: {what}. Now: {_instruction(state)}"


def _halt(result: str, what: str, state: dict) -> str:
    head, orders, _ = _state_text(state)
    return f"{result}: {what}. Now: {head}{orders}{HALT_RECONCILE}"


def _fail(s, ev: dict, result: str, what: str, *, halt: bool = False) -> None:
    ev["state"] = state = _position_state(s)
    ev.update(passed=False, result=result,
              why_failed=(_halt if halt else _ending)(result, what, state))


# --- acknowledgements, echoes, fills ------------------------------------------------------------
def _sent_mono(s, oid: int) -> float | None:
    """The time of the latest PLACE_ORDER frame for ``oid`` (an amendment re-places it)."""
    with s._cond:
        return next((e["mono"] for e in reversed(s.order_events)
                     if e["order_id"] == oid and e["event"] == "SENT_PLACE"), None)


def _echo_check(s, oid: int, *, wait: float | None = None) -> dict:
    """The broker's own open-order message for ``oid`` after its latest send, compared with what
    was sent (the condition and the group: contract, level, direction, trigger, the cancel-order
    and outside-hours flags, the group's name and type). The first echo BY CALLBACK (not during a
    lookup) within the acknowledgement wait counts; none is 'missing'. Reads nothing, sends
    nothing."""
    wait = s._ack_timeout if wait is None else wait
    sent_at = _sent_mono(s, oid)
    with s._cond:
        sent = s._tracks[oid].proposed

    def first():
        with s._cond:
            return next((dict(e) for e in s.condition_echoes if e["order_id"] == oid
                         and sent_at is not None and e["mono"] >= sent_at and not e["lookup"]),
                        None)

    deadline = (sent_at or time.monotonic()) + wait
    got = first()
    while got is None and time.monotonic() < deadline:
        time.sleep(WATCH_SECONDS)
        got = first()
    diffs = list(echo_differences(sent, None) if got is None else _differences(sent, got))
    return {"order_id": oid, "sent": sent_as_dict(sent),
            "echoed": None if got is None else got["echo"],
            "echo_at": None if got is None else got["at"],
            "seconds_after_send": None if got is None or sent_at is None
            else round(got["mono"] - sent_at, 3),
            "status_with_echo": None if got is None else got.get("status"),
            "by_callback": got is not None, "differences": diffs, "ok": not diffs}


def _differences(sent, rec: dict) -> tuple[str, ...]:
    """Compare from the echo record (the SDK-decoded order, ``ConditionEcho.as_dict``)."""
    from tradingbot.ibkr_orders.conditions import ConditionEcho, EchoedCondition

    e = rec["echo"]
    echo = ConditionEcho(
        order_id=e["order_id"], order_type=e["order_type"], action=e["action"],
        quantity=e["quantity"], parent_id=e["parent_id"],
        conditions=tuple(EchoedCondition(
            type=c["type"], con_id=c["con_id"], exchange=c["exchange"], is_more=c["is_more"],
            price=None if c["price"] is None else Decimal(c["price"]),
            trigger_method=c["trigger_method"], conjunction=c["conjunction"])
            for c in e["conditions"]),
        cancel_order=e["conditions_cancel_order"], ignore_rth=e["conditions_ignore_rth"],
        include_overnight=e["conditions_include_overnight"], oca_group=e["oca_group"],
        oca_type=e["oca_type"], present=tuple(e["present"]))
    return echo_differences(sent, echo)


def _lookup_echo_check(s, oid: int, since: float) -> dict:
    """The echo carried by a LOOKUP's answer (the broker's open orders) after ``since``."""
    with s._cond:
        sent = s._tracks[oid].proposed
        got = next((dict(e) for e in reversed(s.condition_echoes) if e["order_id"] == oid
                    and e["mono"] >= since and e["lookup"]), None)
    diffs = list(echo_differences(sent, None) if got is None else _differences(sent, got))
    return {"order_id": oid, "echoed": None if got is None else got["echo"],
            "differences": diffs, "ok": not diffs}


def _filled(s, oid: int) -> Decimal:
    """What ``oid`` has filled by any report: its status, or this client's executions."""
    with s._cond:
        t = s._tracks.get(oid)
        by_status = t.filled if t is not None else Decimal(0)
        by_exec = sum((e.shares for e in s._execs.values()
                       if e.order_id == oid and e.client_id == s._cfg.client_id), Decimal(0))
    return max(by_status, by_exec)


def _status(s, oid: int):
    with s._cond:
        t = s._tracks.get(oid)
        return None if t is None else t.status


def _until(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(WATCH_SECONDS)


def _first_event(s, oid: int, names, *, after: float, status: str | None = None) -> dict | None:
    with s._cond:
        return next(({k: v for k, v in e.items()} for e in s.order_events
                     if e["order_id"] == oid and e["event"] in names and e["mono"] >= after
                     and (status is None or e.get("status") == status)), None)


def _cancelled_confirmed(s, oids) -> tuple[bool, dict, dict]:
    """READS ONLY, up to ``X.STAGE2_CONFIRM_READS`` reads: every order gone from the broker's
    open orders and Cancelled in its completed orders."""
    after: dict = {}
    as_read: dict = {}
    for _ in range(X.STAGE2_CONFIRM_READS):
        time.sleep(X.READ_BACK_WAIT_SECONDS)
        after = _lookups(s)
        as_read = X._orders_as_read(after, tuple(oids))
        if all(X._confirmed_cancelled(r) for r in as_read.values()):
            return True, after, as_read
    return False, after, as_read


def _describe_exit(s, oid: int) -> str:
    with s._cond:
        t = s._tracks.get(oid)
        p = t.proposed if t is not None else None
    if p is None or not p.conditions:
        return f"order {oid}"
    c = p.conditions[0]
    return (f"order {oid} ({p.order_ref}: SELL {p.quantity} SPY at market when the S&P 500 index "
            f"trades at or {'above' if c.is_more else 'below'} {c.price})")


def _secure_sibling(s, ev: dict, filled_id: int, sibling_id: int) -> str | None:
    """THE HAZARD. Exit ``filled_id`` reported a fill: confirm its sibling cancelled. First the
    broker's own cancel (one-cancels-all), by callback, within ``SIBLING_WAIT_SECONDS``; else this
    runner cancels it and waits as long again; then a read must show it gone from the open orders
    and Cancelled in the completed orders. Returns None when confirmed, else the halt result
    (the stage HALTS with the instruction to cancel it in TWS at once, naming it). A sibling that
    filled too (a one-share short) is ``STAGE4_BOTH_EXITS_FILLED``."""
    t0 = time.monotonic()
    rec: dict = {"filled_exit": filled_id, "sibling": sibling_id,
                 "fill_seen_at": datetime.now(UTC).isoformat(timespec="microseconds"),
                 "broker_wait_seconds": SIBLING_WAIT_SECONDS}
    ev.setdefault("sibling_hazard", []).append(rec)

    def gone() -> bool:
        return _status(s, sibling_id) in FINAL_STATUSES or _filled(s, sibling_id) > 0

    _until(gone, SIBLING_WAIT_SECONDS)
    runner = False
    if _filled(s, sibling_id) <= 0 and _status(s, sibling_id) not in (
            OrderStatus.CANCELLED, OrderStatus.API_CANCELLED):
        runner = True
        rec["runner_cancel_requested_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
        try:
            s.cancel(sibling_id)
        except Exception as exc:  # noqa: BLE001 - the read decides; recorded
            rec["runner_cancel_error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
        _until(gone, SIBLING_WAIT_SECONDS)
    st = _status(s, sibling_id)
    rec.update(status=None if st is None else st.value,
               cancelled_by=("runner" if runner else "broker")
               if st in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED) else None,
               seconds_to_status=round(time.monotonic() - t0, 3))
    cancel_event = _first_event(s, sibling_id, ("orderStatus",), after=t0 - 3600,
                                status="Cancelled")
    rec["cancel_by_callback"] = cancel_event is not None
    rec["cancel_callback_at"] = None if cancel_event is None else cancel_event["at"]
    if _filled(s, sibling_id) > 0:
        rec["both_filled"] = True
        return "STAGE4_BOTH_EXITS_FILLED"
    confirmed, _, as_read = _cancelled_confirmed(s, (sibling_id,))
    rec.update(confirmed_by_read=confirmed, as_read=as_read.get(sibling_id))
    if _filled(s, sibling_id) > 0:
        rec["both_filled"] = True
        return "STAGE4_BOTH_EXITS_FILLED"
    if not confirmed:
        return "STAGE4_SIBLING_NOT_CONFIRMED_CANCELLED"
    if rec["cancelled_by"] is None:  # no Cancelled status reached this client: only the read
        rec["cancelled_by"] = "unknown (shown only by the read)"
    return None


def _sibling_halt(s, ev: dict, code: str, filled_id: int, sibling_id: int) -> None:
    sib = _describe_exit(s, sibling_id)
    if code.endswith("_BOTH_EXITS_FILLED"):
        what = (f"BOTH index exits sold: {_describe_exit(s, filled_id)} and {sib} each reported a "
                "fill: the account may be SHORT one SPY share; nothing more was sent")
    else:
        what = (f"SIBLING EXIT POSSIBLY STILL WORKING: {_describe_exit(s, filled_id)} sold the "
                f"share, and its sibling {sib} could not be confirmed cancelled (as read: "
                f"{(ev['sibling_hazard'][-1].get('as_read') or {})}). CANCEL ORDER {sibling_id} "
                "IN THE TWS WINDOW AT ONCE: if it fires it sells a share that is no longer held "
                "(a short)")
    _fail(s, ev, code, what, halt=True)


# --- the capabilities table -----------------------------------------------------------------------
CAPABILITIES = {
    "C1": "live SPX last with its own timestamp and a live SPY bid and ask through the API",
    "C2": "a price condition on the INDEX accepted for a stock order, and echoed",
    "C3": "an index-conditioned MARKET order as a bracket child, two of them in one group",
    "C4": "what TWS does to conditional children when their parent is cancelled",
    "C5": "the conditions listed with the working orders after the fill, and a level amended",
    "C6": "the condition FIRES on the index's last price, and how long that takes",
    "C7": "the broker cancels the sibling exit when one fills, and how it reports that",
    "C8": "a market sale of one share fills and is reported like a real fill",
    # DECIDED 78 and 79: four observations stage 4 records, each with its own result code, none of
    # which passes or fails the stage (C10a's recovery, when entered, is the stage's own ending)
    "C9": "after a disconnect and a reconnect the same day, the completed orders list the earlier "
          "Cancelled sibling exit, and the orders' echoes and the executions come back whole",
    "C10a": "what TWS answers to ONE cancel of the filled entry, and what it does to its two "
            "exits",
    "C10b": "the entry's cancel while its fill is unknown: the order of the fill and cancel "
            "callbacks (OBSERVED, or NOT_OBSERVED_IN_PAPER)",
    "C11": "the actual send deadline and the transmitting frame on one clock: the signed slack "
           "in ms (a measurement)",
    # its own line, never a failure: a question the session answers
    "FLAGS": "the condition flags sent explicitly false (conditionsCancelOrder, "
             "conditionsIgnoreRth) are present in the broker's own open-order message",
}
EXPLICIT_FLAGS = ("conditionsCancelOrder", "conditionsIgnoreRth")  # sent false, with presence


def _flags_line(ev: dict) -> tuple[str, dict]:
    """The FLAGS line: for every echo check of an order sent with a condition (``echo``,
    ``echoes``, amendments, the protection placed again), which of ``EXPLICIT_FLAGS`` the raw
    message did NOT carry. Absent: the SDK reads False, the same as sent, so the comparison
    cannot see it; it is reported here, never as a failure. SHOWN: every such echo carried both;
    NOT SHOWN: no such echo."""
    checks = [ev["echo"]] if isinstance(ev.get("echo"), dict) else []
    checks += list((ev.get("echoes") or {}).values())
    checks += [a["echo"] for a in ev.get("amendments") or () if isinstance(a.get("echo"), dict)]
    checks += [a["restored_echo"] for a in (ev.get("fallback") or {}).get("attempts", ())
               if isinstance(a.get("restored_echo"), dict)]
    rows: dict[str, list] = {}
    for c in checks:
        if not (c.get("sent") or {}).get("conditions"):
            continue
        echoed = c.get("echoed")
        rows.setdefault(str(c["order_id"]), []).append(
            None if echoed is None else [f for f in EXPLICIT_FLAGS
                                         if f not in (echoed.get("present") or ())])
    if not any(r is not None for v in rows.values() for r in v):
        return "NOT SHOWN", {"why": "no echo of an order sent with a condition", "orders": rows}
    absent = {k: sorted({f for r in v if r for f in r}) for k, v in rows.items()
              if any(r for r in v)}
    if absent:
        return "ABSENT IN THE ECHO", {
            "absent": absent, "orders": rows,
            "note": "sent explicitly false; the broker's message did not carry them, and the SDK "
                    "then reads False, so the comparison cannot tell: a question the session "
                    "answers, not a failure"}
    return "SHOWN", {"orders": rows}


def _capabilities(ev: dict, shown: dict[str, tuple[str, dict]]) -> None:
    """The C1..C11 table at the end of the evidence: for C1..C8 SHOWN, NOT SHOWN or FAILED, with
    the fields that prove it; for C9..C11 (stage 4's recorded observations) each one's own result
    code; a capability this stage does not address is NOT SHOWN (not this stage). And the FLAGS
    line (``_flags_line``), never a failure."""
    shown = {"FLAGS": _flags_line(ev), **shown}
    ev["capabilities"] = {
        k: {"capability": text, "verdict": shown[k][0], "proof": shown[k][1]} if k in shown
        else {"capability": text, "verdict": "NOT SHOWN", "proof": {"why": "not this stage"}}
        for k, text in CAPABILITIES.items()}


# --- stage 1 ----------------------------------------------------------------------------------------
def stage1(cfg, ev: dict) -> None:
    """Reads only: the four lookups; SPY 0 and no SPY order; the SPX index resolved (exactly one
    match; its conId and minimum tick recorded for the owner to compare with the read-only quote
    check); a LIVE SPY quote (type 1, two-sided, each side at most 3 s old) and a LIVE SPX last
    (type 1) with its own timestamp at most ``INDEX_MAX_AGE_SECONDS`` old; then the index's
    prints watched ``INDEX_CADENCE_SECONDS`` (``index_cadence``, evidence only). Repeatable until
    it passes (no order is ever sent)."""
    s = X._session(cfg)
    stream = None
    try:
        s.connect()
        c = s.contract
        ev["contract"] = {"con_id": c.con_id, "symbol": c.symbol, "min_tick": str(c.min_tick),
                          "primary_exchange": c.primary_exchange, "time_zone_id": c.time_zone_id,
                          "liquid_hours": c.liquid_hours}
        ev["read_only_settings"] = s.read_only_settings
        ev["lookups"] = look = _lookups(s)
        idx = None
        try:
            idx = s.resolve_index()
            ev["index_contract"] = {
                "con_id": idx.con_id, "symbol": idx.symbol, "sec_type": idx.sec_type,
                "exchange": idx.exchange, "currency": idx.currency,
                "min_tick": str(idx.min_tick),
                "check_by_hand": "compare this conId with the one the read-only quote check "
                                 "showed (the runbook); no expected conId is written in code"}
        except Exception as exc:  # noqa: BLE001 - evidence; the stage fails
            ev["index_contract"] = {"error": redact_accounts(f"{type(exc).__name__}: {exc}")}
        q, reads = _spy_quote(s)
        ev["quote_reads"] = reads
        ev["quote"] = {**reads[-1], "quality": LIVE if q is not None else
                       reads[-1].get("quality")}
        last, ev["index_quote"] = (None, {"usable": False, "why": "no index resolved"})
        if idx is not None:
            stream = s.open_quote_stream(idx, market_data_type=1)
            last, ev["index_quote"] = _index_read(stream)
            ev["index_cadence"] = _index_cadence(stream, INDEX_CADENCE_SECONDS)
        pos_rows = look["positions"].get("rows") or []
        spy = sum((Decimal(r["quantity"]) for r in pos_rows if r["con_id"] == c.con_id),
                  Decimal(0))
        open_rows = list(look["open_orders"].get("rows", []))  # any client's working order
        ev["spy_position"] = str(spy)
        ev["orders_open"] = len(open_rows)
        lookups_ok = all(v["completed"] for v in look.values())
        ev["order_frames_sent"] = s.order_frames_sent
        ev["account_rows_checked"] = not s.poisoned
        checks = {"lookups": lookups_ok, "not_poisoned": not s.poisoned,
                  "no_order_frame": s.order_frames_sent == 0, "index_resolved": idx is not None,
                  "spy_flat": lookups_ok and spy == 0, "no_open_order": lookups_ok and not open_rows,
                  "spy_live": q is not None, "index_live": last is not None}
        ev["checks"] = checks
        ev["passed"] = all(checks.values())
        _capabilities(ev, {"C1": ("SHOWN" if q is not None and last is not None else "FAILED", {
            "spy": ev["quote"], "index": ev["index_quote"]})})
        if ev["passed"]:
            ev["result"] = "STAGE1_PASSED"
            return
        missing = [k for k, v in checks.items() if not v]
        ev["result"] = ("STAGE1_INDEX_NOT_RESOLVED" if not checks["index_resolved"] else
                        "STAGE1_NOT_FLAT" if not (checks["spy_flat"] and checks["no_open_order"])
                        else "STAGE1_QUOTE_NOT_USABLE")
        ev["why_failed"] = (f"{ev['result']}: not shown: {', '.join(missing)} (SPY quote: last "
                            f"read {reads[-1]}; index: {ev['index_quote'].get('deciding')}). No "
                            "order was sent; stage 1 may run again.")
    finally:
        if stream is not None:
            try:
                s.close_quote_stream(stream)
            except Exception as exc:  # noqa: BLE001 - evidence only
                ev["stream_close_error"] = redact_accounts(str(exc))
        X._diagnose(s, ev)
        s.disconnect()


# --- shared start of the order-capable stages ------------------------------------------------------
def _start(cfg, ev: dict, kind: str, extra_seconds: float = 0):
    plan = X._plan(cfg)
    st = plan.stage(kind)
    X._check_start_time(st)
    s = X._session(cfg)
    return plan, st, s


def _reads_before_orders(s, ev: dict) -> tuple[object | None, Decimal | None, object]:
    """The SPX index resolved (exactly one) and held as a stream; a LIVE SPY quote and a LIVE
    SPX last read now (reads only). Returns (SPY quote or None, SPX last or None, the stream).
    Each read's start and end on this machine's UTC wall clock, in the order they ran
    (``decision_reads``: evidence only, for stage 4's C11)."""
    timed = ev["decision_reads"] = []

    def read(name: str, fn):
        started = datetime.now(UTC)
        try:
            return fn()
        finally:
            ended = datetime.now(UTC)
            timed.append({"read": name, "started_at": started.isoformat(timespec="microseconds"),
                          "ended_at": ended.isoformat(timespec="microseconds"),
                          "took_ms": round((ended - started).total_seconds() * 1000, 3)})

    idx = read("SPX contract lookup", s.resolve_index)
    ev["index_contract"] = {"con_id": idx.con_id, "min_tick": str(idx.min_tick),
                            "exchange": idx.exchange}
    stream = read("SPX quote stream opened", lambda: s.open_quote_stream(idx, market_data_type=1))
    q, reads = read("SPY quote", lambda: _spy_quote(s))
    ev["quote_reads"] = reads
    timed[-1]["attempts"] = len(reads)
    last, ev["index_quote"] = read("SPX last", lambda: _index_read(stream))
    timed[-1]["polls"] = ev["index_quote"].get("reads")
    return q, last, stream


def _close_stream(s, stream, ev: dict) -> None:
    if stream is None:
        return
    try:
        s.close_quote_stream(stream)
    except Exception as exc:  # noqa: BLE001 - evidence only
        ev["stream_close_error"] = redact_accounts(str(exc))


# --- stage 2 ----------------------------------------------------------------------------------------
def stage2(cfg, ev: dict) -> None:
    """ONE BUY 1 SPY LMT at 80% of the bid (``STAGE2_LIMIT_FRACTION``) carrying ONE price
    condition: released only when the SPX index trades at or BELOW its live last - 10% (false
    and far away; the direction whose false ``isMore`` TWS might omit from its echo). Passes only
    if it is acknowledged BY CALLBACK (openOrder and orderStatus naming this client) within the
    wait, the broker's own open-order message echoes the condition exactly as sent (index
    contract, level, direction, trigger, the cancel-order and outside-hours flags), its cancel is
    confirmed by a later read, nothing executed and SPY is 0. 1 submission."""
    plan, st, s = _start(cfg, ev, X.INDEX_SINGLE)
    stream = None
    try:
        s.connect()
        X._require_count(s, st, plan)
        X._check_time_to_close(s.contract, st, X._wall_clock())
        q, last, stream = _reads_before_orders(s, ev)
        if q is None or last is None:
            _fail(s, ev, "STAGE2_NO_USABLE_QUOTE", "no LIVE SPY quote (type 1, each side at most "
                  "3 s old) or no LIVE SPX last with its own timestamp; nothing was sent and "
                  "stage 2 may run again")
            return
        tick, itick = Decimal(str(s.contract.min_tick)), Decimal(str(s.index.min_tick))
        limit = _snap(q.bid * STAGE2_LIMIT_FRACTION, tick, ROUND_FLOOR)
        level = _snap(last * FAR_BELOW, itick, ROUND_FLOOR)  # away from the market: down
        ev["order"] = {"buy_limit": str(limit), "bid": str(q.bid), "ask": str(q.ask),
                       "buy_limit_fraction_of_bid": str(STAGE2_LIMIT_FRACTION),
                       "index_last": str(last), "condition": f"SPX at or below {level}"}
        ref = f"TB-{cfg.experiment.name}-stage2"
        try:
            snap = s.place([OrderSpec(ref, "BUY", 1, "LMT", limit_price=limit,
                                      index_triggers=(IndexTrigger(BELOW, level),))])[0]
        except OrderRefused as exc:
            _fail(s, ev, "STAGE2_REFUSED", f"the guard refused the order ({exc}); nothing was "
                  "sent")
            return
        except ReadOnlyViolation as exc:  # refused at the wire: a BaseException the runner
            ev["error"] = redact_accounts(f"{type(exc).__name__}: {exc}")  # would not record
            _fail(s, ev, "STAGE2_WIRE_REFUSED", f"the order was refused at the wire after the "
                  f"guard allowed it ({ev['error']}): the wire check refuses before writing, so "
                  "its frame never left, but it counts as this stage's submission; nothing more "
                  "was sent", halt=True)
            return
        except OrderOutcomeUnknown as exc:
            ev["reconciliation"] = {str(k): v for k, v in sorted((exc.reconciliation or {})
                                                                 .items())}
            _fail(s, ev, "STAGE2_ACK_UNKNOWN_HALTED", "no acknowledgement within the wait (read-"
                  f"only reconciliation: {ev['reconciliation'] or 'nothing'}); nothing was "
                  "cancelled or re-sent", halt=True)
            raise
        oid = snap.order_id
        ev["placed"] = [X._row(snap)]
        ack = X._callback_ack(s, [oid])
        ev["callback_ack"] = {str(k): v for k, v in ack.items()}
        ev["echo"] = echo = _echo_check(s, oid)
        ev["working_order_messages"] = X._wire_of(s, oid)
        by_callback = ack[oid]["ok"]
        t = s._tracks[oid]
        if t.status == OrderStatus.REJECTED or t.rejected:
            _fail(s, ev, "STAGE2_REJECTED", f"the broker rejected order {oid} "
                  f"({t.rejected or 'no text'}); nothing is working; nothing was re-sent")
            _capabilities(ev, {"C2": ("FAILED", {"rejected": t.rejected})})
            return
        ev["cancel"], ev["cancel_errors"] = [], []
        if t.status not in FINAL_STATUSES:
            try:
                ev["cancel"].append(X._row(s.cancel(oid)))
            except Exception as exc:  # noqa: BLE001 - evidence; the read decides
                ev["cancel_errors"].append({"order_id": oid, "error": redact_accounts(str(exc))})
        confirmed, after, as_read = _cancelled_confirmed(s, (oid,))
        ev["after_cancel"], ev["orders_as_read"] = after, {str(oid): as_read.get(oid)}
        execs = [r for r in after["executions"].get("rows", []) if r["order_id"] == oid]
        pos_rows = after["positions"].get("rows")
        position = (None if pos_rows is None or not after["positions"].get("completed") else
                    sum((Decimal(r["quantity"]) for r in pos_rows
                         if r["con_id"] == s.contract.con_id), Decimal(0)))
        filled = bool(execs) or t.filled > 0
        ev["filled"], ev["position"] = filled, None if position is None else str(position)
        ev["submissions_used"] = s.submissions_used
        ev["passed"] = (by_callback and echo["ok"] and confirmed and not filled and position == 0
                        and s.submissions_used == plan.before(st) + 1)
        _capabilities(ev, {"C2": ("SHOWN" if by_callback and echo["ok"] else "FAILED", {
            "callback_ack": ev["callback_ack"], "echo": echo, "order": ev["order"]})})
        if ev["passed"]:
            ev["result"] = "STAGE2_PASSED"
            return
        read_text = X._as_read_text(oid, as_read[oid]) if oid in as_read else "the read failed"
        if filled:
            result, what = "STAGE2_UNEXPECTED_FILL", (
                f"the unfillable order {oid} FILLED (no index exit protects it); {read_text}; "
                "stage 3 is blocked")
        elif not confirmed:
            result, what = "STAGE2_CANCEL_NOT_CONFIRMED_BY_READ", (
                f"after the cancel the read shows {read_text}; nothing was re-sent")
        elif not by_callback:
            result, what = "STAGE2_ACK_NOT_BY_CALLBACK", (
                "the order was acknowledged, but not by BOTH an openOrder and an orderStatus "
                f"naming this client within the wait ({ev['callback_ack'][str(oid)]}); it is "
                f"cancelled (confirmed by a later read: {read_text}); nothing was re-sent")
        elif not echo["ok"]:
            result, what = "STAGE2_ECHO_MISMATCH", (
                f"the broker's open-order message does not show the condition as sent: "
                f"{echo['differences']} (both sides in the evidence, 'echo'); the order is "
                f"cancelled (confirmed by a later read: {read_text}); nothing was re-sent")
        else:
            result, what = "STAGE2_FAILED", (
                f"the read after the cancel shows {read_text}, position {ev['position']}, "
                f"submissions used {s.submissions_used}")
        _fail(s, ev, result, what)
    finally:
        _close_stream(s, stream, ev)
        X._diagnose(s, ev)
        s.disconnect()


# --- stage 3 ----------------------------------------------------------------------------------------
def stage3(cfg, ev: dict) -> None:
    """An unfillable BUY (a limit at 90% of the bid, ``experiment.UNFILLABLE_FRACTION``; stage
    2's is at 80%) as a parent with two index exits in one one-cancels-all group:
    SELL 1 SPY at market when SPX trades at or below its live last - 3%, and when at or above
    + 3%. Passes only if all three are acknowledged BY CALLBACK, both exits echo their condition
    and their group, the parent's cancel is confirmed; THEN the runner waits
    ``CHILD_OBSERVE_SECONDS`` (sending and reading nothing) and records what TWS itself did to
    the exits; only then does it cancel an exit still working; every order is confirmed
    cancelled by a later read; nothing executed; SPY 0. 3 submissions."""
    plan, st, s = _start(cfg, ev, X.INDEX_BRACKET)
    stream = None
    try:
        s.connect()
        X._require_count(s, st, plan)
        X._check_time_to_close(s.contract, st, X._wall_clock())
        q, last, stream = _reads_before_orders(s, ev)
        if q is None or last is None:
            _fail(s, ev, "STAGE3_NO_USABLE_QUOTE", "no LIVE SPY quote or no LIVE SPX last; "
                  "nothing was sent and stage 3 may run again")
            return
        tick, itick = Decimal(str(s.contract.min_tick)), Decimal(str(s.index.min_tick))
        limit = _snap(q.bid * X.UNFILLABLE_FRACTION, tick, ROUND_FLOOR)
        low = _snap(last * (1 - BRACKET_DISTANCE), itick, ROUND_FLOOR)
        high = _snap(last * (1 + BRACKET_DISTANCE), itick, ROUND_CEILING)
        ref = f"TB-{cfg.experiment.name}-stage3"
        ev["bracket"] = {"buy_limit": str(limit), "bid": str(q.bid), "index_last": str(last),
                         "stop_exit": f"SPX at or below {low}",
                         "target_exit": f"SPX at or above {high}",
                         "group": f"{cfg.experiment.ref_prefix}{ref}.OCA"}
        try:
            snaps = s.place([OrderSpec(ref, "BUY", 1, "LMT", limit_price=limit),
                             index_exit_spec(f"{ref}.STOP", 1, direction=BELOW, level=low),
                             index_exit_spec(f"{ref}.TARGET", 1, direction=ABOVE, level=high)])
        except OrderRefused as exc:
            _fail(s, ev, "STAGE3_REFUSED", f"the guard refused the bracket ({exc}); nothing was "
                  "sent")
            return
        except PartialBracket as exc:
            ev["partial_bracket"] = redact_accounts(str(exc))
            _fail(s, ev, "STAGE3_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "the bracket was "
                  f"accepted only in part ({ev['partial_bracket']}); the session requested the "
                  "parent's cancel (the one exception to the halt rule); nothing was re-sent",
                  halt=True)
            raise
        except OrderOutcomeUnknown as exc:
            ev["reconciliation"] = {str(k): v for k, v in sorted((exc.reconciliation or {})
                                                                 .items())}
            _fail(s, ev, "STAGE3_ACK_UNKNOWN_HALTED", "no acknowledgement of the bracket within "
                  f"the wait (read-only reconciliation: {ev['reconciliation'] or 'nothing'}); "
                  "nothing was cancelled or re-sent", halt=True)
            raise
        parent, low_id, high_id = (x.order_id for x in snaps)
        ids = (parent, low_id, high_id)
        ev["placed"] = [X._row(x) for x in snaps]
        ack = X._callback_ack(s, list(ids))
        ev["callback_ack"] = {str(k): v for k, v in ack.items()}
        by_callback = all(r["ok"] for r in ack.values())
        ev["echoes"] = echoes = {str(k): _echo_check(s, k) for k in ids}
        echoes_ok = all(e["ok"] for e in echoes.values())
        ev["working_order_messages"] = {str(k): X._wire_of(s, k) for k in ids}
        time.sleep(X.READ_BACK_WAIT_SECONDS)
        ev["read_back"] = _lookups(s)
        ev["cancel"], ev["cancel_errors"] = [], []
        pt = s._tracks[parent]
        if pt.status not in FINAL_STATUSES:
            try:
                ev["cancel"].append(X._row(s.cancel(parent)))
            except Exception as exc:  # noqa: BLE001 - evidence; the children are then left alone
                ev["cancel_errors"].append({"order_id": parent,
                                            "error": redact_accounts(str(exc))})
        parent_filled = _filled(s, parent) > 0
        parent_clean = pt.status in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED) \
            and not parent_filled
        ev["parent_confirmed_cancelled_unfilled"] = parent_clean
        exit_fill = next((k for k in (low_id, high_id) if _filled(s, k) > 0), None)
        if parent_filled or exit_fill is not None:
            if exit_fill is not None:
                other = high_id if exit_fill == low_id else low_id
                code = _secure_sibling(s, ev, exit_fill, other)
                if code is not None:
                    _sibling_halt(s, ev, code.replace("STAGE4_", "STAGE3_"), exit_fill, other)
                    return
            _fail(s, ev, "STAGE3_UNEXPECTED_FILL", f"the unfillable entry (order {parent}) "
                  f"FILLED{'' if exit_fill is None else f' and exit {exit_fill} sold it'}; the "
                  "index exits were left as they are (they protect a share that is held); "
                  "stage 4 is blocked", halt=True)
            return
        if not parent_clean:
            _fail(s, ev, "STAGE3_PARENT_NOT_CONFIRMED_CANCELLED", "the parent was not confirmed "
                  "cancelled; its index exits were left alone", halt=True)
            return
        # C4: the runner WAITS, sending and reading nothing, then records what TWS itself did
        cancel_at = next((e["mono"] for e in s.order_events if e["event"] == "SENT_CANCEL"
                          and e["order_id"] == parent), time.monotonic())
        time.sleep(CHILD_OBSERVE_SECONDS)
        observed = time.monotonic()
        seen = _lookups(s)
        as_seen = X._orders_as_read(seen, (low_id, high_id))
        children: dict = {}
        for k in (low_id, high_id):
            with s._cond:
                cbs = [{"event": e["event"], "status": e.get("status"), "code": e.get("code"),
                        "at": e["at"], "seconds_after_parent_cancel": round(e["mono"] - cancel_at,
                                                                            3)}
                       for e in s.order_events if e["order_id"] == k
                       and cancel_at < e["mono"] <= observed
                       and e["event"] in ("openOrder", "orderStatus", "error")]
            st_k = _status(s, k)
            children[str(k)] = {"callbacks_within_wait": cbs,
                                "status_after_wait": None if st_k is None else st_k.value,
                                **{f: as_seen[k][f] for f in ("in_open_orders", "open_status",
                                                              "completed_status",
                                                              "completed_reason")}}
        ev["children_on_parent_cancel"] = {"wait_seconds": CHILD_OBSERVE_SECONDS,
                                           "by_child": children}
        for k in (low_id, high_id):
            if _status(s, k) not in FINAL_STATUSES:
                try:
                    ev["cancel"].append(X._row(s.cancel(k)))
                except Exception as exc:  # noqa: BLE001 - the read decides
                    ev["cancel_errors"].append({"order_id": k,
                                                "error": redact_accounts(str(exc))})
            children[str(k)]["cancelled_by"] = (
                "runner" if any(e["event"] == "SENT_CANCEL" and e["order_id"] == k
                                for e in s.order_events) else
                "broker" if children[str(k)]["status_after_wait"] in X.CANCELLED_TEXT else None)
        confirmed, after, as_read = _cancelled_confirmed(s, ids)
        ev["after_cancel"], ev["orders_as_read"] = after, {str(k): v for k, v in as_read.items()}
        filled = any(r["order_id"] in ids for r in after["executions"].get("rows", []))
        pos_rows = after["positions"].get("rows")
        position = (None if pos_rows is None or not after["positions"].get("completed") else
                    sum((Decimal(r["quantity"]) for r in pos_rows
                         if r["con_id"] == s.contract.con_id), Decimal(0)))
        ev["filled"], ev["position"] = filled, None if position is None else str(position)
        ev["submissions_used"] = s.submissions_used
        ev["passed"] = (by_callback and echoes_ok and confirmed and not filled and position == 0
                        and s.submissions_used == plan.before(st) + plan.of(st))
        child_echo = {k: echoes[str(k)] for k in (low_id, high_id)}
        _capabilities(ev, {
            "C3": ("SHOWN" if by_callback and all(e["ok"] for e in child_echo.values())
                   else "FAILED", {"callback_ack": ev["callback_ack"],
                                   "echoes": {str(k): v for k, v in child_echo.items()}}),
            "C4": ("SHOWN", ev["children_on_parent_cancel"])})
        if ev["passed"]:
            ev["result"] = "STAGE3_PASSED"
            return
        read_text = "; ".join(X._as_read_text(k, as_read[k]) for k in ids if k in as_read)
        if filled:
            _fail(s, ev, "STAGE3_UNEXPECTED_FILL", f"an execution of this bracket was read "
                  f"({read_text}); nothing more was sent; stage 4 is blocked", halt=True)
            return
        elif not confirmed:
            result, what = "STAGE3_CANCEL_NOT_CONFIRMED_BY_READ", (
                f"after the cancels the read shows {read_text}; nothing was re-sent")
        elif not by_callback:
            result, what = "STAGE3_ACK_NOT_BY_CALLBACK", (
                f"not every order was acknowledged by callback ({ev['callback_ack']}); all are "
                f"cancelled (confirmed: {read_text}); nothing was re-sent")
        elif not echoes_ok:
            bad = {k: v["differences"] for k, v in echoes.items() if not v["ok"]}
            result, what = "STAGE3_ECHO_MISMATCH", (
                f"the broker's open-order messages do not show the conditions and group as "
                f"sent: {bad} (both sides in the evidence, 'echoes'); all are cancelled "
                f"(confirmed: {read_text}); nothing was re-sent")
        else:
            result, what = "STAGE3_FAILED", (f"the read shows {read_text}, position "
                                             f"{ev['position']}, submissions {s.submissions_used}")
        _fail(s, ev, result, what)
    finally:
        _close_stream(s, stream, ev)
        X._diagnose(s, ev)
        s.disconnect()


# --- stage 4 ----------------------------------------------------------------------------------------
WORKING_TEXT = ("PreSubmitted", "Submitted")


class _Lifecycle:
    """Stage 4, step by step (Part A, A2). Every wait looks at the two exits' fills every
    ``WATCH_SECONDS``; the first fill of either runs the hazard (``_secure_sibling``). EVERY way
    out by an exception (an amendment, a placement, a read, a wait) goes through ``escaped``:
    the hazard handling when an exit reported a fill, else a halt built from fresh reads."""

    def __init__(self, cfg, ev: dict, plan, st: str, s, stream) -> None:
        self.cfg, self.ev, self.plan, self.st, self.s, self.stream = cfg, ev, plan, st, s, stream
        self.entry = self.stop = self.target = 0
        self.ref = f"TB-{cfg.experiment.name}-stage4"
        self.protective_level: Decimal | None = None  # the stop exit's level before the trigger
        self.timeline = ev["timeline"] = []
        ev["amendments"] = []
        self.verdicts: dict[str, tuple[str, dict]] = {}
        self.secured: set[int] = set()  # exits whose fill was handled, sibling confirmed cancelled
        self.handled: BaseException | None = None  # an exception already ended with its message
        self.parent_cancel_sent = False  # C10a: its one cancel of the filled entry, once

    # --- small helpers ---
    def mark(self, what: str, **detail) -> None:
        self.timeline.append({"what": what, "at": datetime.now(UTC).isoformat(
            timespec="microseconds"), "mono": round(time.monotonic(), 6), **detail})

    def exit_fill(self) -> int | None:
        return next((k for k in (self.stop, self.target) if k and _filled(self.s, k) > 0), None)

    def watch(self, seconds: float, done=None) -> int | None:
        """Wait up to ``seconds`` (sending and reading nothing) or until ``done()``; the id of an
        exit that reported a fill ends the wait at once."""
        deadline = time.monotonic() + seconds
        while True:
            hit = self.exit_fill()
            if hit is not None or (done is not None and done()):
                return hit
            if time.monotonic() >= deadline:
                return None
            time.sleep(WATCH_SECONDS)

    def hazard(self, filled_id: int) -> bool:
        """An exit sold the share: its sibling confirmed cancelled, else HALT. True: halted."""
        other = self.target if filled_id == self.stop else self.stop
        self.mark("exit fill seen", order_id=filled_id)
        code = _secure_sibling(self.s, self.ev, filled_id, other)
        rec = self.ev["sibling_hazard"][-1]
        self.mark("sibling " + ("cancelled" if code is None else "NOT confirmed cancelled"),
                  order_id=other, cancelled_by=rec.get("cancelled_by"))
        if code is not None:
            _sibling_halt(self.s, self.ev, code, filled_id, other)
            self.finish_capabilities()
            return True
        self.secured.add(filled_id)
        return False

    def sold_early(self, hit: int, when: str) -> None:
        """An exit sold the share before the trigger was sent: the hazard, then the ending."""
        if not self.hazard(hit):
            self.verdicts["C6"] = ("NOT SHOWN", {"why": f"exit {hit} sold the share {when}"})
            self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {hit} sold the share {when}")

    def fill_after_send(self, exc: BaseException) -> str | None:
        """A bracket of unknown or partial outcome: has an exit of it reported a fill? Then the
        hazard first. None: the hazard halted (``exc`` is marked handled); else the text to add
        to the ending ('' when no exit filled)."""
        self.handled = exc
        self.ids_from_session()
        hit = self.exit_fill()
        if hit is None:
            return ""
        if self.hazard(hit):
            return None
        return (f"; then exit {hit} reported a fill and its sibling was confirmed cancelled (by "
                "the broker or this runner)")

    def ids_from_session(self) -> None:
        """The bracket's order ids as this session recorded what it sent (an exception inside
        ``place`` returned no snapshots)."""
        with self.s._cond:
            sent = {t.proposed.order_ref: t.order_id for t in self.s._tracks.values()
                    if t.own and t.proposed is not None}
        self.entry = self.entry or sent.get(self.ref, 0)
        self.stop = self.stop or sent.get(f"{self.ref}.STOP", 0)
        self.target = self.target or sent.get(f"{self.ref}.TARGET", 0)

    def escaped(self, exc: BaseException) -> None:
        """ANY exception out of the steps (an amendment, a placement, a read, a wait, an
        interruption) ends here, never as a bare error: has either exit reported a fill? then
        the hazard handling (``_secure_sibling``: the sibling confirmed cancelled, else the halt
        naming it); otherwise, and after a secured sibling, a HALT whose message is built from
        fresh reads of the position and the working orders. Sends nothing but the sibling's
        cancel."""
        ev = self.ev
        text = redact_accounts(f"{type(exc).__name__}: {exc}")
        ev["escaped"] = {"error": text,
                         "at": datetime.now(UTC).isoformat(timespec="microseconds")}
        try:
            self.mark("exception", error=text)
            if not (self.stop and self.target):
                self.ids_from_session()
            hit = self.exit_fill()
            if hit is not None and hit not in self.secured:
                if self.hazard(hit):
                    return
                sold = f"; exit {hit} sold the share and its sibling is confirmed cancelled"
            elif hit is not None:
                sold = f"; exit {hit} had sold the share (its sibling confirmed cancelled)"
            else:
                sold = "; no exit had reported a fill"
            self.end("STAGE4_INTERRUPTED", f"an unexpected error ended stage 4 ({text}){sold}; "
                     "nothing was re-sent", halt=True)
        except BaseException as again:  # noqa: BLE001 - the reads failed too: say so, read nothing
            why = redact_accounts(f"{type(again).__name__}: {again}")
            ev["escaped"]["handler_error"] = why
            ev.update(passed=False, result="STAGE4_INTERRUPTED", why_failed=_halt(
                "STAGE4_INTERRUPTED", f"an unexpected error ended stage 4 ({text}) and the "
                f"reads after it failed too ({why}); nothing was re-sent", {}))
            self.finish_capabilities()

    def lookups_after(self) -> None:
        self.ev["lookups_after"] = after = _lookups(self.s)
        self.ev["executions"] = after["executions"].get("rows")
        self.ev["submissions_used"] = self.s.submissions_used

    def end(self, result: str, what: str, *, halt: bool = False) -> None:
        """Any ending but the pass: the reads, then the message built from them."""
        self.lookups_after()
        _fail(self.s, self.ev, result, what, halt=halt)
        self.finish_capabilities()

    def finish_capabilities(self) -> None:
        _capabilities(self.ev, {**self.verdicts, **self.observation_lines()})

    # --- the four observations' lines (DECIDED 78 and 79): recorded, never a pass or a failure ---
    def observation_lines(self) -> dict[str, tuple[str, dict]]:
        """C9 (set after the reconnect, ``_reconnect_evidence``), C10a, C10b and C11, each with its
        result code, computed from what the stage recorded. A line that cannot be computed says
        so: it never costs the ending its evidence."""
        out: dict[str, tuple[str, dict]] = {"C9": ("NOT_RUN", {
            "why": "a read-only step after stage 4 has ended, only when it ended flat with no "
                   "working order (c9_reconnect)", "summary": "not run (yet)"})}
        for key, fn in (("C10a", self._c10a_line), ("C10b", self._c10b_line),
                        ("C11", self._c11_line)):
            try:
                out[key] = fn()
            except Exception as exc:  # noqa: BLE001 - the evidence must never be lost to a record
                out[key] = ("NOT_MEASURED", {"error": redact_accounts(
                    f"{type(exc).__name__}: {exc}"), "summary": "not measured (an error)"})
        return out

    def _events(self) -> list[dict]:
        with self.s._cond:
            return [dict(e) for e in self.s.order_events]

    def _c10a_line(self) -> tuple[str, dict]:
        rec = self.ev.get("c10a_parent_cancel")
        if rec is None:
            return "NOT_REACHED", {"summary": "not reached", "why": (
                "stage 4 ended before the entry's fill and both exits were confirmed working "
                "twice: the cancel of the filled entry was not sent")}
        if not rec.get("sent"):
            return "NOT_SENT", {"summary": f"not sent: {rec.get('not_sent')}", "record": rec}
        events = self._events()
        ids = (self.entry, self.stop, self.target)
        rec["callbacks_after_send"] = O.callbacks_after(events, ids, rec["sent_mono"])
        if rec.get("read_after_ended_mono") is not None:
            late = O.callbacks_after(events, ids, rec["read_after_ended_mono"])
            rec["callbacks_after_the_read"] = late
            rec["reply_after_the_read"] = any(c["order_id"] == self.entry and not c.get("lookup")
                                              for c in late)
        outcome = rec.get("outcome") or "NOT_DECIDED"
        reply = (rec.get("reply") or {}).get("kind")
        return outcome, {"summary": f"reply {reply}; exits {outcome}"
                                    + ("; a reply came after the fresh read"
                                       if rec.get("reply_after_the_read") else ""),
                         "reply": rec.get("reply"), "changes": rec.get("changes"),
                         "record": "c10a_parent_cancel"}

    def _c10b_line(self) -> tuple[str, dict]:
        rec = self.ev.get("c10b_entry_cancel")
        if rec is None:
            filled = bool(self.entry) and _filled(self.s, self.entry) > 0
            why = ("the entry filled within its timeout: the fill-timeout path never ran"
                   if filled else "the entry's cancel was never decided in this stage")
            return O.NOT_OBSERVED_IN_PAPER, {"summary": "not observed in paper", "why": why}
        rec.update(O.race_ordering(self._events(), entry=self.entry,
                                   exits=(self.stop, self.target),
                                   decided_mono=rec["decided_mono"]))
        if rec["result"] == O.OBSERVED:
            summary = f"observed: {rec['ordering']}"
        else:
            summary = f"not observed in paper ({rec['ordering']})"
        return rec["result"], {"summary": summary, "ordering": rec["ordering"],
                               "path": rec.get("path"), "then": rec.get("then"),
                               "record": "c10b_entry_cancel"}

    def _c11_line(self) -> tuple[str, dict]:
        ev, events = self.ev, self._events()
        mark = next((m for m in self.timeline if m["what"] == "bracket sent"), None)
        frames = [e for e in events if e["event"] == "SENT_PLACE" and mark is not None
                  and e["mono"] >= mark["mono"] and e.get("kind") in ("PARENT", "CHILD")][:3]
        entry = self.entry or (frames[0]["order_id"] if frames else 0)
        fill = next((e for e in events if entry and e["order_id"] == entry
                     and e["event"] == "execDetails"), None) or next(
            (e for e in events if entry and e["order_id"] == entry
             and e["event"] == "orderStatus" and e.get("status") == "Filled"), None)
        refused = ev.get("why_failed") if ev.get("result") == "STAGE4_ENTRY_REFUSED" else None
        rec = ev["c11_deadline_slack"] = O.deadline_slack(
            decision_reads=ev.get("decision_reads") or [], spy_read=(ev.get("quote_reads")
                                                                    or [None])[-1],
            index_read=ev.get("index_quote"), frames=frames,
            fill_at=None if fill is None else fill["at"],
            bracket_at=None if mark is None else mark["at"], refusal=refused)
        slack = rec.get("slack_ms")
        return rec["result"], {"summary": rec["result"] + ("" if slack is None
                                                           else f" ({slack:+.3f} ms)"),
                               "slack_ms": slack, "deadline": rec.get("deadline"),
                               "record": "c11_deadline_slack"}

    # --- the steps ---
    def run(self, q, last: Decimal) -> None:
        """The steps; any exception they raise goes through ``escaped`` first. An ``Exception``
        is then re-raised (the runner records it beside the halt); a refusal at the wire
        (``ReadOnlyViolation``, which no ``except Exception`` catches) is recorded as the error
        and the halt is the ending, so its message is written; an interruption
        (``KeyboardInterrupt``, ``SystemExit``: the runner catches neither) is recorded as the
        error, its message PRINTED at once, the evidence written by ``stage4`` before it
        propagates (``interrupted``), and then re-raised."""
        try:
            self._run(q, last)
        except BaseException as exc:
            if exc is self.handled:
                raise
            self.escaped(exc)
            if isinstance(exc, ReadOnlyViolation):
                self.ev["error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
                return
            if not isinstance(exc, Exception):
                self.interrupted(exc)
            raise

    def interrupted(self, exc: BaseException) -> None:
        """An interruption that ``escaped`` has ended (the sibling secured first, after a fill;
        the message built from fresh reads where a read was possible): the error recorded and
        the message printed now, before anything else can fail; ``stage4`` writes the
        evidence."""
        ev = self.ev
        ev["error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
        ev["interrupted"] = type(exc).__name__
        try:
            print(f"{self.st}: FAILED - {ev.get('why_failed')} - {ev['error']}",
                  file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001, S110 - no terminal: the evidence holds the message
            pass

    def _run(self, q, last: Decimal) -> None:
        s, ev, cfg = self.s, self.ev, self.cfg
        tick, itick = Decimal(str(s.contract.min_tick)), Decimal(str(s.index.min_tick))
        ticks = cfg.stage3_entry_allowance_ticks
        entry_px = q.ask + ticks * tick
        stop_level = _snap(last * (1 - LIFECYCLE_DISTANCE), itick, ROUND_FLOOR)
        target_level = _snap(last * (1 + LIFECYCLE_DISTANCE), itick, ROUND_CEILING)
        self.protective_level = stop_level
        ev["levels"] = {"index_last": str(last), "ask": str(q.ask), "bid": str(q.bid),
                        "allowance_ticks": ticks, "entry_limit": str(entry_px),
                        "stop_exit": str(stop_level), "target_exit": str(target_level)}
        self.mark("bracket sent")
        try:
            snaps = s.place([OrderSpec(self.ref, "BUY", 1, "LMT", limit_price=entry_px),
                             index_exit_spec(f"{self.ref}.STOP", 1, direction=BELOW,
                                             level=stop_level),
                             index_exit_spec(f"{self.ref}.TARGET", 1, direction=ABOVE,
                                             level=target_level)])
        except OrderRefused as exc:
            self.end("STAGE4_ENTRY_REFUSED", f"the guard refused the bracket ({exc}); nothing was "
                     "sent and stage 4 may run again")
            return
        except PartialBracket as exc:
            ev["partial_bracket"] = redact_accounts(str(exc))
            sold = self.fill_after_send(exc)
            if sold is None:
                raise
            self.end("STAGE4_PARTIAL_BRACKET_PARENT_CANCEL_REQUESTED", "the bracket was accepted "
                     f"only in part ({ev['partial_bracket']}); the session requested the entry's "
                     f"cancel (the one exception to the halt rule); nothing was re-sent{sold}",
                     halt=True)
            self.handled = exc
            raise
        except OrderOutcomeUnknown as exc:
            ev["reconciliation"] = {str(k): v for k, v in sorted((exc.reconciliation or {})
                                                                 .items())}
            sold = self.fill_after_send(exc)
            if sold is None:
                raise
            self.end("STAGE4_ACK_UNKNOWN_HALTED", "no acknowledgement of the bracket within the "
                     f"wait (read-only reconciliation: {ev['reconciliation'] or 'nothing'}); "
                     f"nothing was cancelled or re-sent{sold}", halt=True)
            self.handled = exc
            raise
        self.entry, self.stop, self.target = (x.order_id for x in snaps)
        ids = (self.entry, self.stop, self.target)
        ev["placed"] = [X._row(x) for x in snaps]
        ev["orders"] = {"entry": self.entry, "stop_exit": self.stop, "target_exit": self.target}
        ack = X._callback_ack(s, list(ids))
        ev["callback_ack"] = {str(k): v for k, v in ack.items()}
        ev["echoes"] = echoes = {str(k): _echo_check(s, k) for k in ids}
        ev["working_order_messages"] = {str(k): X._wire_of(s, k) for k in ids}
        self.mark("bracket acknowledged" if all(r["ok"] for r in ack.values())
                  else "bracket NOT acknowledged by callback")
        if not all(r["ok"] for r in ack.values()) or not all(e["ok"] for e in echoes.values()):
            bad = ("STAGE4_ACK_NOT_BY_CALLBACK" if not all(r["ok"] for r in ack.values())
                   else "STAGE4_ECHO_MISMATCH")
            what = (f"the bracket was not acknowledged by callback ({ev['callback_ack']})"
                    if bad == "STAGE4_ACK_NOT_BY_CALLBACK" else
                    "the broker's open-order messages do not show the exits as sent: "
                    + str({k: v["differences"] for k, v in echoes.items() if not v["ok"]}))
            if self.abandon(bad, what):
                return
            self.fallback(bad, what + "; the entry filled meanwhile")
            return
        # --- the entry fills ---
        hit = self.watch(X.FILL_TIMEOUT_SECONDS, done=lambda: _filled(s, self.entry) >= 1)
        if hit is not None:
            if self.hazard(hit):
                return
            self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {hit} sold before the steps "
                     "reached it")
            return
        if _filled(s, self.entry) < 1 and self.abandon(
                "STAGE4_ENTRY_NOT_FILLED",
                f"the entry (BUY 1 at {entry_px}) did not fill in {X.FILL_TIMEOUT_SECONDS:.0f} s"):
            return
        with s._cond:
            ev_fill = next((e for e in s.order_events if e["order_id"] == self.entry
                            and e["event"] == "execDetails"), None) or next(
                (e for e in s.order_events if e["order_id"] == self.entry
                 and e["event"] == "orderStatus" and e.get("status") == "Filled"), None)
        fill_at = ev_fill["mono"] if ev_fill else time.monotonic()
        self.mark("entry filled", order_id=self.entry, seen_at=ev_fill["at"] if ev_fill else None)
        # --- protection confirmed: within PROTECTION_SETTLE_SECONDS of the fill, again after
        # STOP_HOLD_SECONDS ---
        ok, got = self.protection(fill_at, fill_at + X.PROTECTION_SETTLE_SECONDS)
        ev["protection_after_fill"] = got
        if got.get("hazard") is not None:
            if not self.hazard(got["hazard"]):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {got['hazard']} sold the "
                         "share before the stop was raised")
            return
        if not ok:
            self.verdicts["C5"] = ("FAILED", {"after_fill": got})
            return self.unprotected("STAGE4_PROTECTION_UNCONFIRMED", got)
        hold_start = time.monotonic()
        hit = self.watch(X.STOP_HOLD_SECONDS)
        if hit is not None:
            if not self.hazard(hit):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {hit} sold the share during "
                         "the hold")
            return
        ok, again = self.protection(hold_start, time.monotonic() + X.PROTECTION_SETTLE_SECONDS)
        ev["protection_after_hold"] = again
        if again.get("hazard") is not None:
            if not self.hazard(again["hazard"]):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {again['hazard']} sold the "
                         "share after the hold")
            return
        if not ok:
            self.verdicts["C5"] = ("FAILED", {"after_fill": got, "after_hold": again})
            return self.unprotected("STAGE4_PROTECTION_LOST", again)
        # --- C10a: ONE cancel of the filled entry, then a fresh read (no submission) ---
        if self.parent_cancel(got, again):
            return
        # --- the stop raised: one amendment, echoed ---
        raised = stop_level + STOP_RAISE_POINTS
        outcome, rec = self.amend(self.stop, raised, "raise")
        c5 = {"after_fill": got, "after_hold": again, "raise": rec}
        if outcome == "filled":
            hit = self.exit_fill()
            if not self.hazard(hit):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {hit} sold the share "
                         + ("at the raise" if rec.get("sent") else "before the raise was sent"))
            return
        if outcome == "unknown":
            self.verdicts["C5"] = ("FAILED", c5)
            self.end("STAGE4_RAISE_OUTCOME_UNKNOWN", f"the stop exit's raise to {raised} was not "
                     "acknowledged by an open-order echo of the new level within the wait; "
                     "nothing was re-sent", halt=True)
            return
        if outcome != "applied" or not rec["echo"]["ok"]:
            self.verdicts["C5"] = ("FAILED", c5)
            return self.fallback("STAGE4_RAISE_NOT_ECHOED", f"the raise to {raised} was {outcome}"
                                 f" (echo differences {rec['echo']['differences']})")
        self.protective_level = raised
        self.verdicts["C5"] = ("SHOWN", c5)
        self.trigger(itick)

    def protection(self, since: float, deadline: float) -> tuple[bool, dict]:
        """READS ONLY until ``deadline``: each exit reported working by an orderStatus naming this
        client after ``since`` (unprompted or in a lookup's reply: both marked), each in the
        BROKER's open-orders answer working, quantity 1, linked to the entry, with its condition
        and group echoed exactly as sent; the position read 1 = the experiment's own fills 1."""
        s, cid = self.s, self.s._cfg.client_id
        got: dict = {}
        while True:
            hit = self.exit_fill()
            if hit is not None:
                return False, {**got, "hazard": hit}
            read_start = time.monotonic()
            try:
                rows = {o.order_id: o for o in s.open_orders() if o.own}
                read_error = None
            except Exception as exc:  # noqa: BLE001 - a failed read shows nothing working
                rows, read_error = {}, redact_accounts(f"{type(exc).__name__}: {exc}")
            state = _read_state(s)
            exits = {}
            for k in (self.stop, self.target):
                with s._cond:
                    cbs = [{"status": e.get("status"), "at": e["at"],
                            "names_this_client": e.get("client_id") == cid,
                            "during_a_lookup": bool(e.get("lookup"))}
                           for e in s.order_events if e["order_id"] == k
                           and e["event"] == "orderStatus" and e["mono"] >= since]
                row = rows.get(k)
                echo = _lookup_echo_check(s, k, read_start)
                exits[str(k)] = {
                    "callback_working": any(c["names_this_client"]
                                            and c["status"] in WORKING_TEXT for c in cbs),
                    "callbacks": cbs[-5:],
                    "row": None if row is None else {
                        "status": row.status.value, "quantity": str(row.total_quantity),
                        "parent_id": row.parent_id, "from_broker": row.reason != X.LOCAL_ONLY},
                    "row_working": (row is not None and row.reason != X.LOCAL_ONLY
                                    and row.status in X.STOP_WORKING_STATUSES
                                    and row.total_quantity == 1 and row.parent_id == self.entry),
                    "echo_in_open_orders": echo}
            got = {"exits": exits, "open_orders_error": read_error,
                   "position_read": state["position_read"], "own_fills": state["own_fills"],
                   "position_one": bool(state["agree"]) and state["held"] == "1",
                   "disagree": state["position_read"] is not None and not state["agree"]}
            ok = got["position_one"] and all(
                e["callback_working"] and e["row_working"] and e["echo_in_open_orders"]["ok"]
                for e in exits.values())
            if ok or time.monotonic() >= deadline:
                got["ok"] = ok
                return ok, got
            hit = self.watch(X.POLL_SECONDS)
            if hit is not None:
                return False, {**got, "hazard": hit}

    def unprotected(self, result: str, got: dict) -> None:
        missing = [f"exit {k}: " + ", ".join(n for n, v in (
            ("working by callback", e["callback_working"]), ("in the open orders", e["row_working"]),
            ("echoed as sent", e["echo_in_open_orders"]["ok"])) if not v)
            for k, e in got.get("exits", {}).items()]
        what = (f"the index exits were not shown as the broker's protection ({'; '.join(missing)};"
                f" position read {got.get('position_read')}, own fills {got.get('own_fills')})")
        if got.get("disagree"):
            self.end("STAGE4_POSITION_DISAGREEMENT", what + "; nothing more was sent", halt=True)
            return
        self.fallback(result, what)

    def parent_cancel(self, got: dict, before: dict) -> bool:
        """C10a (DECIDED 78 and 79). The entry has filled and both exits were confirmed working
        twice (``got``, ``before``); before the stop is raised: ONE cancel of the FILLED entry's
        order id, then TWS's reply or none within the session's cancel wait (the exits looked at
        throughout), then a FRESH read of the position and both exits (``protection``), compared
        with the read before it (``before``). Exactly as before: recorded, and stage 4 goes on
        (False). A share held and the protection not confirmed exactly as before: the existing
        recovery, ``unprotected`` (the fallback close, or the halt on a disagreement), and stage 4
        is not passed. An exit's fill: the hazard. True: the stage ended.

        The frame: the session's own cancel frame (``PaperOrderSession._send_cancel``, a one-shot
        CANCEL_ORDER permit for exactly that request; never guarded and never journaled, so never
        a submission). ``PaperOrderSession.cancel`` is not used: it refuses an order it already
        knows final (a filled entry) without a frame. Sent once in a run, never retried; a stage
        that submitted never runs again, so once per journal. Not sent once an exit has reported a
        fill: the next step's look then runs the hazard as before."""
        s, ev = self.s, self.ev
        rec: dict = {"order_id": self.entry, "sent": False,
                     "read_before": "protection_after_hold"}
        ev["c10a_parent_cancel"] = rec
        hit = self.exit_fill()
        if self.parent_cancel_sent or hit is not None:
            rec["not_sent"] = ("it was sent once already" if self.parent_cancel_sent else
                               f"exit {hit} had reported a fill: the hazard comes first")
            return False
        self.parent_cancel_sent = True
        t0 = time.monotonic()
        with s._order_lock:
            s._require_ready()
            with s._cond:
                t = s._tracks[self.entry]
                seq, n_err = t.event_seq, len(t.errors)
                rec["entry_status_before"] = None if t.status is None else t.status.value
            self.mark("cancel of the filled entry sent (C10a)", order_id=self.entry)
            s._send_cancel(t)
        sent = _first_event(s, self.entry, ("SENT_CANCEL",), after=t0)
        sent_mono = sent["mono"] if sent is not None else t0
        rec.update(sent=True, sent_at=None if sent is None else sent["at"],
                   sent_mono=round(sent_mono, 6), wait_seconds=s._cancel_wait)
        hit = self.watch(s._cancel_wait, done=lambda: t.event_seq > seq)
        waited = time.monotonic()
        with s._cond:
            errors = list(t.errors[n_err:])
        rec["reply"] = O.parent_reply(self._events(), errors, order_id=self.entry,
                                      sent_mono=sent_mono, wait_seconds=s._cancel_wait,
                                      waited_until=waited)
        if hit is not None:
            rec["outcome"] = "EXIT_FILLED"
            if not self.hazard(hit):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {hit} sold the share while the "
                         "cancel of the filled entry was answered (C10a)")
            return True
        ok, after = self.protection(sent_mono, time.monotonic() + X.PROTECTION_SETTLE_SECONDS)
        rec["read_after"] = after
        rec["read_after_ended_mono"] = round(time.monotonic(), 6)
        rec["changes"] = O.protection_changes(before, after)
        if after.get("hazard") is not None:
            rec["outcome"] = "EXIT_FILLED"
            if not self.hazard(after["hazard"]):
                self.end("STAGE4_EXIT_FILLED_UNEXPECTEDLY", f"exit {after['hazard']} sold the "
                         "share after the cancel of the filled entry (C10a)")
            return True
        if ok and not rec["changes"]:
            rec["outcome"] = "EXITS_UNCHANGED"
            self.mark("both exits unchanged after the cancel of the filled entry (C10a)")
            return False
        rec["outcome"] = "PROTECTION_NOT_CONFIRMED"
        self.verdicts["C5"] = ("NOT SHOWN", {"after_fill": got, "after_hold": before, "why": (
            "stage 4 ended at the cancel of the filled entry (C10a), before the raise")})
        self.unprotected("STAGE4_PROTECTION_LOST_AT_PARENT_CANCEL", after)
        return True

    def amend(self, oid: int, level: Decimal, label: str) -> tuple[str, dict]:
        """One amendment of an exit's level (``modify_condition``): 'applied', 'rejected' (the
        original stands), 'refused' (nothing sent), 'unknown' (no echo of the new level within
        the wait: never re-sent) or 'filled' (an exit reported a fill: BEFORE the amendment,
        when nothing is sent and ``rec['sent']`` is False, or meanwhile). Any other exception of
        the amendment: 'filled' when an exit reported a fill, else it propagates to ``run``
        (``escaped``: a halt built from reads)."""
        s = self.s
        rec: dict = {"step": label, "order_id": oid, "level": str(level),
                     "sent_at": datetime.now(UTC).isoformat(timespec="microseconds")}
        hit = self.exit_fill()
        if hit is not None:  # never amend after an exit reported a fill: the hazard comes first
            rec.update(outcome="not sent: an exit had already reported a fill", sent=False,
                       filled_exit=hit, echo={"ok": False, "differences": ["not sent"]})
            self.ev["amendments"].append(rec)
            return "filled", rec
        self.mark(f"{label} amendment sent", order_id=oid, level=str(level))
        before = _sent_mono(s, oid)
        try:
            s.modify_condition(oid, level=level)
            outcome = "applied"
        except AmendRejected as exc:
            outcome, rec["error"] = "rejected", redact_accounts(str(exc))
        except OrderRefused as exc:
            outcome, rec["error"] = "refused", redact_accounts(str(exc))
        except OrderOutcomeUnknown as exc:
            outcome, rec["error"] = "unknown", redact_accounts(str(exc))
        except Exception as exc:
            rec.update(outcome="error", sent=_sent_mono(s, oid) != before,
                       error=redact_accounts(f"{type(exc).__name__}: {exc}"),
                       echo={"ok": False,
                             "differences": [f"the amendment raised {type(exc).__name__}"]})
            self.ev["amendments"].append(rec)
            if self.exit_fill() is not None:
                return "filled", rec
            raise
        rec["sent"] = _sent_mono(s, oid) != before
        rec["outcome"] = outcome
        rec["echo"] = _echo_check(s, oid) if outcome != "refused" else {
            "ok": False, "differences": ["not sent"]}
        if rec["echo"].get("echo_at"):
            self.mark(f"{label} amendment acknowledged (echo)", order_id=oid,
                      seconds_after_send=rec["echo"]["seconds_after_send"])
        self.ev["amendments"].append(rec)
        if self.exit_fill() is not None and label != "trigger":
            return "filled", rec
        return outcome, rec

    def trigger(self, itick: Decimal) -> None:
        """The stop exit's level moved to ``TRIGGER_POINTS`` ABOVE the live index, so that "at or
        below the level" is true at the next print: within ``TRIGGER_WAIT_SECONDS`` the broker
        must release the market sale, report its fill, and cancel the target exit itself."""
        s, ev = self.s, self.ev
        last, read = _index_read(self.stream, stop=self.exit_fill)  # looks at the exits too
        ev["trigger_index_read"] = read
        hit = self.exit_fill()
        if hit is not None:
            return self.sold_early(hit, "during the trigger's index read (no trigger was sent)")
        if last is None:
            self.verdicts["C6"] = ("NOT SHOWN", {"index_read": read})
            return self.fallback("STAGE4_TRIGGER_NO_INDEX", "no LIVE SPX last with its own "
                                 "timestamp to place the trigger from")
        level = _snap(last + TRIGGER_POINTS, itick, ROUND_CEILING)
        prints_before = read["deciding"].get("last_prints", 0)
        ev["trigger"] = trig = {"index_last": str(last), "level": str(level),
                                "wait_seconds": TRIGGER_WAIT_SECONDS}
        before = time.monotonic()
        outcome, rec = self.amend(self.stop, level, "trigger")
        # nothing sent and an exit sold: amend's look before it, or the session's re-check
        # immediately before the frame (a sibling's fill refuses it)
        if not rec.get("sent") and self.exit_fill() is not None:
            return self.sold_early(self.exit_fill(), "before the trigger amendment was sent")
        # the 20 s run from the amendment's own PLACE_ORDER frame (the guard's reads before it,
        # a fresh quote among them, are not counted)
        sent = _sent_mono(s, self.stop)
        t_send = sent if sent is not None and sent >= before else before
        trig["amendment"] = outcome
        if outcome in ("rejected", "refused") and self.exit_fill() is None:
            self.verdicts["C6"] = ("NOT SHOWN", {"trigger": trig, "amendment": rec})
            return self.fallback("STAGE4_TRIGGER_NOT_SENT" if outcome == "refused"
                                 else "STAGE4_TRIGGER_REJECTED",
                                 f"the trigger amendment was {outcome} ({rec.get('error')})")
        first_print = None

        def look_at_the_index() -> None:
            """The first index print after the amendment at or beyond the level, as the
            session's held stream shows it: its own exchange time, when it ARRIVED (the stream's
            latest tick, on the adapter's monotonic clock) and when this loop saw it."""
            nonlocal first_print
            if first_print is not None:
                return
            try:
                q = self.stream.latest()
                n = q.tick_counts.get("LAST", 0)
                if n > prints_before and q.last is not None and Decimal(str(q.last)) <= level:
                    arrived = None
                    if q.observed_at_monotonic is not None and q.last_tick_ms is not None:
                        arrived = (q.observed_at_monotonic - q.waited_ms / 1000
                                   + q.last_tick_ms / 1000)
                    first_print = {**_index_rec(q), "prints_since_trigger_read": n - prints_before,
                                   "arrived_seconds_after_send": None if arrived is None
                                   else round(arrived - t_send, 3),
                                   "seen_seconds_after_send": round(time.monotonic() - t_send, 3)}
                    self.mark("first index print at or beyond the level seen", last=q.last,
                              last_trade_time=q.last_trade_time,
                              arrived_seconds_after_send=first_print["arrived_seconds_after_send"])
            except Exception as exc:  # noqa: BLE001 - evidence only
                trig.setdefault("index_errors", []).append(redact_accounts(str(exc)))

        deadline = t_send + TRIGGER_WAIT_SECONDS
        while time.monotonic() < deadline and self.exit_fill() is None:
            look_at_the_index()
            time.sleep(WATCH_SECONDS)
        look_at_the_index()  # the print that fired it may arrive in the same batch as the fill
        trig["first_print_at_or_beyond_level"] = first_print
        hit = self.exit_fill()
        if hit is None:
            if outcome == "unknown":
                self.verdicts["C6"] = ("FAILED", {"trigger": trig, "amendment": rec})
                self.end("STAGE4_TRIGGER_OUTCOME_UNKNOWN", f"the trigger amendment (level "
                         f"{level}) was not acknowledged and no fill was reported in "
                         f"{TRIGGER_WAIT_SECONDS:.0f} s; nothing was re-sent", halt=True)
                return
            self.verdicts["C6"] = ("FAILED", {"trigger": trig, "amendment": rec})
            return self.fallback("STAGE4_TRIGGER_NOT_RELEASED", "the stop exit was not released "
                                 f"within {TRIGGER_WAIT_SECONDS:.0f} s of the trigger amendment")
        released = _first_event(s, hit, ("orderStatus",), after=t_send, status="Submitted")
        fill_ev = _first_event(s, hit, ("execDetails",), after=t_send) or _first_event(
            s, hit, ("orderStatus",), after=t_send, status="Filled")
        trig.update(
            exit_filled=hit, release_seen=released is not None,
            release_at=None if released is None else released["at"],
            release_seconds_after_send=None if released is None
            else round(released["mono"] - t_send, 3),
            fill_at=None if fill_ev is None else fill_ev["at"],
            fill_seconds_after_send=None if fill_ev is None else round(fill_ev["mono"] - t_send, 3))
        if released is not None:
            self.mark("stop exit released (Submitted)", order_id=hit)
        self.mark("exit fill reported", order_id=hit)
        if self.hazard(hit):
            return
        sib = self.ev["sibling_hazard"][-1]
        by_broker = sib.get("cancelled_by") == "broker" and sib.get("cancel_by_callback")
        self.verdicts["C7"] = ("SHOWN" if by_broker else "FAILED", sib)
        self.final(hit, trig, rec, bool(by_broker))

    def final(self, hit: int, trig: dict, rec: dict, by_broker: bool) -> None:
        """After the release: the reconciliation (reads only, retried up to
        ``X.RECONCILE_SETTLE_SECONDS``): position read 0 = own fills 0, no working SPY order in the
        broker's answer, the executions (with their prices) and the completed orders as read."""
        s, ev = self.s, self.ev
        deadline = time.monotonic() + X.RECONCILE_SETTLE_SECONDS
        while True:
            state = _read_state(s)
            clean = (state["agree"] and state["held"] == "0" and state["own_working"] == 0)
            if clean or time.monotonic() >= deadline:
                break
            time.sleep(X.POLL_SECONDS)
        self.lookups_after()
        after = ev["lookups_after"]
        done = {r["order_id"]: r["raw_status"] for r in after["completed_orders"].get("rows", [])
                if r["own"]}
        execs = [r for r in after["executions"].get("rows", []) if r["experiment_prefix"]]
        ev["reconcile"] = {"position_read": state["position_read"],
                           "own_fills": state["own_fills"], "own_working": state["own_working"],
                           "completed": {str(k): done.get(k) for k in (self.entry, self.stop,
                                                                       self.target)},
                           "executions_of_experiment": execs, "clean": clean}
        want = self.plan.before(self.st) + 5
        sold = next((r for r in execs if r["order_id"] == hit and r["side"] == "SELL"), None)
        self.verdicts["C8"] = ("SHOWN" if sold is not None else "FAILED",
                               {"execution": sold, "fill_price": None if sold is None
                                else sold["price"]})
        timely = trig.get("fill_seconds_after_send") is not None and \
            trig["fill_seconds_after_send"] <= TRIGGER_WAIT_SECONDS
        self.verdicts["C6"] = ("SHOWN" if hit == self.stop and timely else "FAILED",
                               {"trigger": trig, "amendment": rec})
        echoes_ok = all(e["ok"] for e in ev["echoes"].values()) and all(
            a["echo"]["ok"] for a in ev["amendments"])
        ev["passed"] = (hit == self.stop and timely and by_broker and clean and echoes_ok
                        and s.submissions_used == want
                        and done.get(self.entry) == "Filled" and done.get(self.stop) == "Filled"
                        and done.get(self.target) in X.CANCELLED_TEXT)
        self.finish_capabilities()
        if ev["passed"]:
            ev["result"] = "STAGE4_PASSED"
            return
        if hit != self.stop:
            result, what = "STAGE4_TARGET_EXIT_FILLED", (
                f"the target exit {hit} sold the share during the trigger step")
        elif not timely:
            result, what = "STAGE4_TRIGGER_LATE", "the stop exit's fill came after the wait"
        elif not by_broker:
            result, what = "STAGE4_SIBLING_CANCELLED_BY_RUNNER", (
                "the stop exit sold the share; the broker did NOT cancel the target exit within "
                f"{SIBLING_WAIT_SECONDS:.0f} s (one-cancels-all not shown); this runner cancelled "
                "it (confirmed by a read)")
        elif not echoes_ok:
            result, what = "STAGE4_ECHO_MISMATCH", (
                "the trigger fired, but an amendment's echo was missing or different: "
                + str([a["echo"]["differences"] for a in ev["amendments"] if not a["echo"]["ok"]]))
        else:
            result, what = "STAGE4_NOT_CLEAN", (
                f"reconciliation clean={clean}, completed {ev['reconcile']['completed']}, "
                f"submissions used {s.submissions_used} (a pass uses {want})")
        _fail(s, ev, result, what)

    # --- the endings before the entry filled, and the fallback close ---
    def abandon(self, result: str, what: str) -> bool:
        """Before the entry filled: cancel the entry, then any exit still working, every cancel
        confirmed by a read. True: the stage ended here. False: the entry filled meanwhile (the
        caller goes on with a held share: the protection check, else the existing recovery).

        C10b (DECIDED 79) instruments this path, adding no order and no cancel: the moment the
        cancel was decided (``c10b_entry_cancel``; the callbacks after it and their ordering are
        read from the session's own events at the end, ``_c10b_line``) and one fresh read of the
        entry, both exits and the position after the decision (``c10b_read``). A fill of the
        entry reported AFTER its cancel was confirmed (seen in or after the confirming reads, or
        in that fresh read) is a held share like any other fill reported meanwhile: False."""
        s = self.s
        rec = self.ev["c10b_entry_cancel"] = {
            "path": result, "decided_at": datetime.now(UTC).isoformat(timespec="microseconds"),
            "decided_mono": round(time.monotonic(), 6)}
        try:
            s.cancel(self.entry)
        except Exception as exc:  # noqa: BLE001 - the reads decide
            self.ev.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if _filled(s, self.entry) > 0:
            return self.filled_after_cancel(rec, "the entry's fill was reported by the time its "
                                                 "cancel was answered")
        if _status(s, self.entry) not in (OrderStatus.CANCELLED, OrderStatus.API_CANCELLED):
            self.c10b_read(rec)
            rec["then"] = "halt: STAGE4_ENTRY_NOT_CONFIRMED_CANCELLED"
            self.end("STAGE4_ENTRY_NOT_CONFIRMED_CANCELLED", f"{what}; the entry's cancel was not "
                     "confirmed; its index exits were left alone", halt=True)
            return True
        _until(lambda: all(_status(s, k) in FINAL_STATUSES for k in (self.stop, self.target)),
               SIBLING_WAIT_SECONDS)
        for k in (self.stop, self.target):
            if _status(s, k) not in FINAL_STATUSES:
                try:
                    s.cancel(k)
                except Exception as exc:  # noqa: BLE001 - the reads decide
                    self.ev.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if _filled(s, self.entry) > 0:
            return self.filled_after_cancel(rec, "the entry's fill was reported while its exits "
                                                 "were cancelled")
        confirmed, _, as_read = _cancelled_confirmed(s, (self.entry, self.stop, self.target))
        self.ev["orders_as_read"] = {str(k): v for k, v in as_read.items()}
        if _filled(s, self.entry) > 0:  # C10b: a fill reported after the cancel's confirmation
            return self.filled_after_cancel(rec, "a fill of the entry was reported after its "
                                                 "cancel was confirmed (seen in the confirming "
                                                 "reads)")
        if not confirmed:
            text = "; ".join(X._as_read_text(k, v) for k, v in as_read.items())
            self.c10b_read(rec)
            rec["then"] = "halt: STAGE4_CANCEL_NOT_CONFIRMED_BY_READ"
            self.end("STAGE4_CANCEL_NOT_CONFIRMED_BY_READ", f"{what}; after the cancels the read "
                     f"shows {text}; nothing was re-sent", halt=True)
            return True
        if self.c10b_read(rec):  # C10b: the fresh read shows a fill of the entry
            return self.filled_after_cancel(rec, "a fill of the entry was reported after its "
                                                 "cancel was confirmed (seen in the fresh read)",
                                            read=False)
        rec["then"] = f"ended: {result} (the entry and its exits cancelled, confirmed by a read)"
        self.end(result, f"{what}; the entry and its exits are cancelled (confirmed by a read)")
        return True

    def c10b_read(self, rec: dict) -> bool:
        """READS ONLY (C10b): what the broker shows after the entry's cancel was decided: the
        entry, both exits, the position, this client's executions of the entry. True: a fill of
        the entry is reported (by its status or an execution, this read included)."""
        after = _lookups(self.s)
        ids = (self.entry, self.stop, self.target)
        pos = after["positions"]
        rec["reads_after"] = {
            "read_at": datetime.now(UTC).isoformat(timespec="microseconds"),
            "orders": {str(k): v for k, v in X._orders_as_read(after, ids).items()},
            "position": None if not pos.get("completed") else str(sum(
                (Decimal(r["quantity"]) for r in pos.get("rows", [])
                 if r["con_id"] == self.s.contract.con_id), Decimal(0))),
            "entry_executions": [r for r in after["executions"].get("rows", [])
                                 if r["order_id"] == self.entry],
            "errors": {k: v["error"] for k, v in after.items() if not v.get("completed")}}
        return _filled(self.s, self.entry) > 0

    def filled_after_cancel(self, rec: dict, why: str, *, read: bool = True) -> bool:
        """C10b: the entry's fill was reported after its cancel was decided: a held share. One
        fresh read for the record (unless just made), then False: the caller goes on as the merged
        stage does with a held share (the protection check, else the existing recovery)."""
        if read:
            self.c10b_read(rec)
        rec["then"] = (f"{why}: a held share; the stage goes on as for any fill reported "
                       "meanwhile (after the fill timeout: the protection check, else the "
                       "fallback close; after a missing acknowledgement or echo: the fallback "
                       "close)")
        return False

    def fallback(self, result: str, what: str) -> None:
        """No pass. At most ``CLOSE_ATTEMPTS`` close attempts. Each FIRST reads a usable SPY
        quote while the protection still works (attempt 1: the two exits; later: the protection
        placed again); no such quote ends the stage with that protection left working
        (``STAGE4_CLOSE_NO_QUOTE``): protection is never removed without a price to close at.
        Only then is the protection cancelled and confirmed (the stop exit first), and SELL 1
        LMT sent at that quote's bid, working ``X.CLOSE_WAIT_SECONDS``. An unfilled close is
        cancelled (confirmed) and the protection placed again (one index exit at the last
        confirmed stop level, no parent; valued at the entry fill price when no quote is usable)
        before the next attempt; after the last, the share is held with that exit. Any exit
        fill runs the hazard."""
        s, ev = self.s, self.ev
        fb = ev["fallback"] = {"why": result, "attempts": []}
        restored = 0

        def protection_fill():
            return self.exit_fill() or (restored if restored and _filled(s, restored) > 0
                                        else None)

        for attempt in range(1, CLOSE_ATTEMPTS + 1):
            rec: dict = {"attempt": attempt, "submissions_before": s.submissions_used}
            fb["attempts"].append(rec)
            # the quote FIRST, while the protection still works
            q, reads = _spy_quote(s, stop=protection_fill)
            rec["quote_reads"] = reads
            if attempt == 1:
                fb["quote_before"] = reads[-1]
            hit = self.exit_fill()
            if hit is not None:
                if self.hazard(hit):
                    return
                self.end(result, f"{what}; while the quote was read, exit {hit} sold the share "
                         "(its sibling confirmed cancelled)")
                return
            if restored and _filled(s, restored) > 0:
                self.end(result, f"{what}; the protection placed again sold the share")
                return
            if q is None and not restored:
                self.end("STAGE4_CLOSE_NO_QUOTE", f"{what}; then no LIVE SPY quote for a close: "
                         "nothing was cancelled, the index exits were left working", halt=True)
                return
            if q is None:
                self.end("STAGE4_CLOSE_NO_QUOTE", f"{what}; close attempt {attempt}: no LIVE SPY "
                         "quote, read BEFORE anything was cancelled, so the protection placed "
                         f"again ({_describe_exit(s, restored)}) was left working")
                return
            if not restored:
                if not self.exits_cancelled(result, what, fb):
                    return
            else:
                gone = self.cancel_confirmed(restored, rec)
                if gone == "filled":
                    self.end(result, f"{what}; the protection placed again sold the share")
                    return
                if gone != "cancelled":
                    self.end("STAGE4_PROTECTION_CANCEL_NOT_CONFIRMED", f"{what}; the protection "
                             f"placed again ({_describe_exit(s, restored)}) could not be "
                             "confirmed cancelled before close attempt "
                             f"{attempt}; nothing more was sent", halt=True)
                    return
            rec["limit"] = str(q.bid)
            try:
                snap = s.place([OrderSpec(f"{self.ref}.CLOSE{attempt}", "SELL", 1, "LMT",
                                          limit_price=q.bid)])[0]
            except OrderRefused as exc:
                rec["outcome"] = f"refused: {exc}"
                if self.restore(attempt, rec):
                    self.end("STAGE4_CLOSE_REFUSED", f"{what}; the close was refused ({exc}); "
                             "the protection was placed again")
                return
            except OrderOutcomeUnknown as exc:
                rec["outcome"] = "unknown"
                self.end("STAGE4_CLOSE_OUTCOME_UNKNOWN", f"{what}; the closing limit (SELL 1 at "
                         f"{q.bid}) was not acknowledged ({exc}): it MAY STILL BE WORKING OR MAY "
                         "HAVE FILLED; nothing more was sent and no protection was placed again",
                         halt=True)
                return
            close = snap.order_id
            rec["order_id"] = close
            if snap.status == OrderStatus.REJECTED:
                rec["outcome"] = "rejected"
                if self.restore(attempt, rec):
                    self.end("STAGE4_CLOSE_REFUSED", f"{what}; the broker rejected the close; the "
                             "protection was placed again")
                return
            _until(lambda c=close: _filled(s, c) >= 1, X.CLOSE_WAIT_SECONDS)
            if _filled(s, close) < 1:
                gone = self.cancel_confirmed(close, rec)
                if gone == "not confirmed":
                    self.end("STAGE4_CLOSE_OUTCOME_UNKNOWN", f"{what}; close attempt {attempt}'s "
                             f"limit (order {close}) could not be confirmed cancelled: it MAY "
                             "STILL BE WORKING OR MAY HAVE FILLED; nothing more was sent",
                             halt=True)
                    return
            if _filled(s, close) >= 1:
                rec["outcome"] = "filled"
                self.lookups_after()
                state = _position_state(s)
                ev["state"] = state
                flat = state["agree"] and state["held"] == "0" and state["own_working"] == 0
                ev.update(passed=False, result=result, closed_on_attempt=attempt,
                          why_failed=_ending(result, f"{what}; the share was closed by the "
                                             f"fallback limit at {q.bid} (attempt {attempt}); "
                                             f"flat as read: {flat}", state))
                self.finish_capabilities()
                return
            rec["outcome"] = "cancelled unfilled"
            restored = self.restore(attempt, rec)
            if not restored:
                return
        self.end("STAGE4_CLOSE_NOT_FILLED", f"{what}; the closing limit did not fill in "
                 f"{CLOSE_ATTEMPTS} attempts; each was cancelled (confirmed) and the protection "
                 "placed again: the share is held with one index exit")

    def exits_cancelled(self, result: str, what: str, fb: dict) -> bool:
        """The fallback's first removal of protection: the stop exit cancelled, then the target,
        an exit's fill looked for after each; both confirmed by a read. False: the stage ended
        (the hazard, or the halt naming what was read)."""
        s = self.s
        for k in (self.stop, self.target):
            if _status(s, k) not in FINAL_STATUSES:
                try:
                    s.cancel(k)
                except Exception as exc:  # noqa: BLE001 - the reads decide
                    fb.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
            hit = self.exit_fill()
            if hit is not None:
                if self.hazard(hit):
                    return False
                self.end(result, f"{what}; while the exits were cancelled, exit {hit} sold the "
                         "share (its sibling confirmed cancelled)")
                return False
        confirmed, _, as_read = _cancelled_confirmed(s, (self.stop, self.target))
        fb["exits_as_read"] = {str(k): v for k, v in as_read.items()}
        if not confirmed:
            hit = self.exit_fill()
            if hit is not None:  # the read could not show it Cancelled: it sold the share
                if not self.hazard(hit):
                    self.end(result, f"{what}; while the exits were cancelled, exit {hit} sold "
                             "the share (its sibling confirmed cancelled)")
                return False
            text = "; ".join(X._as_read_text(k, v) for k, v in as_read.items())
            self.end("STAGE4_EXIT_CANCEL_NOT_CONFIRMED", f"{what}; the index exits' cancels were "
                     f"not confirmed ({text}); nothing more was sent", halt=True)
            return False
        return True

    def cancel_confirmed(self, oid: int, rec: dict) -> str:
        """'cancelled' (confirmed by a read), 'filled' or 'not confirmed'."""
        s = self.s
        try:
            s.cancel(oid)
        except Exception as exc:  # noqa: BLE001 - the reads decide
            rec.setdefault("cancel_errors", []).append(redact_accounts(str(exc)))
        if _filled(s, oid) > 0:
            return "filled"
        confirmed, _, as_read = _cancelled_confirmed(s, (oid,))
        rec[f"as_read_{oid}"] = as_read.get(oid)
        if _filled(s, oid) > 0:
            return "filled"
        return "cancelled" if confirmed else "not confirmed"

    def restore(self, attempt: int, rec: dict) -> int:
        """The protection placed again: ONE index exit (SELL 1 at market when SPX trades at or
        below the last confirmed stop level), no parent; confirmed working as the broker shows it
        within ``X.PROTECTION_SETTLE_SECONDS``. Returns its order id, or 0 after a HALT."""
        s = self.s
        level = self.protective_level
        try:
            snap = s.place([index_exit_spec(f"{self.ref}.STP{attempt}", 1, direction=BELOW,
                                            level=level)])[0]
        except (OrderRefused, OrderOutcomeUnknown, IbkrError) as exc:
            rec["restore_error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
            self.end("STAGE4_PROTECTION_NOT_RESTORED", "SHARE POSSIBLY UNPROTECTED: the "
                     f"protection could not be placed again ({rec['restore_error']}); nothing "
                     "more was sent", halt=True)
            return 0
        oid = snap.order_id
        rec["restored"] = oid
        rec["restored_echo"] = _echo_check(s, oid)

        def working() -> bool:
            try:
                row = next((o for o in s.open_orders() if o.own and o.order_id == oid), None)
            except Exception:  # noqa: BLE001 - not shown working
                return False
            return (row is not None and row.reason != X.LOCAL_ONLY
                    and row.status in X.STOP_WORKING_STATUSES) or _filled(s, oid) > 0

        ok = _until(working, X.PROTECTION_SETTLE_SECONDS)
        rec["restored_working"] = ok
        if not ok:
            self.end("STAGE4_PROTECTION_NOT_RESTORED", "SHARE POSSIBLY UNPROTECTED: the "
                     f"protection placed again ({_describe_exit(s, oid)}) was not shown working "
                     f"within {X.PROTECTION_SETTLE_SECONDS:.0f} s; nothing more was sent",
                     halt=True)
            return 0
        return oid


def stage4(cfg, ev: dict) -> None:
    """THE LIFECYCLE, one share (Part A, A2): BUY 1 SPY at the fresh ask with two index exits
    (SPX at or below its live last - 1.5%, at or above + 1.5%) in one group; the protection
    confirmed within 15 s of the fill and again after 30 s; the stop exit raised 10 index points
    (echoed); then THE TRIGGER: the stop exit moved 5 points above the live index so that the
    broker releases the market sale. Passes only if, within 20 s, the release and its fill are
    reported, the target exit is cancelled BY THE BROKER by callback, the account reads flat with
    no working SPY order and the reconciliation is clean: 9 submissions in all. No release: the
    fallback close (never a pass). At most 9 submissions. Recorded besides (DECIDED 78 and 79, no
    added submission): C10a, C10b and C11 in the steps, and C9 after the stage has ended
    (``_reconnect_evidence``)."""
    plan, st, s = _start(cfg, ev, X.INDEX_LIFECYCLE)
    stream = None
    try:
        s.connect()
        X._require_count(s, st, plan)
        X._check_time_to_close(s.contract, st, X._wall_clock(), X.STOP_HOLD_SECONDS)
        q, last, stream = _reads_before_orders(s, ev)
        if q is None or last is None:
            _fail(s, ev, "STAGE4_NO_USABLE_QUOTE", "no LIVE SPY quote (type 1, each side at most "
                  "3 s old) or no LIVE SPX last with its own timestamp; nothing was sent and "
                  "stage 4 may run again")
            _capabilities(ev, _nothing_sent_lines())
            return
        _Lifecycle(cfg, ev, plan, st, s, stream).run(q, last)
    finally:
        try:
            _close_stream(s, stream, ev)
            X._diagnose(s, ev)
            s.disconnect()
        finally:
            if ev.get("interrupted"):  # the runner catches no interruption: written here
                _write_interrupted(cfg, st, ev)
    _reconnect_evidence(cfg, ev, s)  # C9: only after an ending without an exception


def _nothing_sent_lines() -> dict[str, tuple[str, dict]]:
    why = {"why": "no LIVE quotes: nothing was sent in this stage"}
    return {"C9": ("NOT_RUN", {**why, "summary": "not run"}),
            "C10a": ("NOT_REACHED", {**why, "summary": "not reached"}),
            "C10b": (O.NOT_OBSERVED_IN_PAPER, {**why, "summary": "not observed in paper"}),
            "C11": (O.NO_FRAME, {**why, "summary": "no frame"})}


# --- C9: the reconnect evidence (DECIDED 78), a read-only closing step of stage 4 ----------------
C9_DESIGN = ("a closing step of stage 4, not a stage of its own: it needs this stage's own record "
             "of what was sent and received, it adds no command, no approval line and no "
             "submission, and it leaves the stage list, the plan and the build record's check "
             "as they were")


def _reconnect_evidence(cfg, ev: dict, first) -> None:
    """C9: after stage 4 has ENDED FLAT with no working order of this client (as its own last
    reads show), the session is disconnected (already, by the stage) and a NEW session connects
    with the same config (the same client id, the same day). READS ONLY: its position and this
    client's open orders first (a share held or an order working: nothing more is read, and
    that is the result); then the completed orders and the day's executions, compared with this
    stage's own record: is every order of this stage listed with its reference and the same
    final status (the Cancelled sibling exit named), its echo whole (``echo_differences`` on the
    completed-order message), every execution whole. Never sends or cancels anything; never
    changes the stage's result. Counts, codes, order ids, references, statuses and times only."""
    rec = ev["c9_reconnect"] = {"design": C9_DESIGN, "client_id": cfg.connection.client_id}
    try:
        code, why = _reconnect(cfg, ev, first, rec)
    except Exception as exc:  # noqa: BLE001 - the evidence must never be lost to this step
        code, why = "READ_FAILED", redact_accounts(f"{type(exc).__name__}: {exc}")
    rec.update(result=code, why=why)
    if code == "NOT_FLAT_AT_RECONNECT":  # said where the owner reads it, whatever the result
        ev["why_failed"] = (f"{ev['why_failed']} " if ev.get("why_failed") else "") + (
            f"C9, THE RECONNECT READ AFTER THIS ENDING: {why}. {TWS_PROCEDURE}")
    caps = ev.get("capabilities")
    if isinstance(caps, dict):
        caps["C9"] = {"capability": CAPABILITIES["C9"], "verdict": code,
                      "proof": {"summary": why, "record": "c9_reconnect"}}


def _ended_flat(ev: dict) -> tuple[bool, str]:
    if ev.get("error") or ev.get("interrupted") or ev.get("escaped"):
        return False, "stage 4 ended by an error or an interruption"
    if not ev.get("placed"):
        return False, "no order was placed in this stage"
    if ev.get("passed"):  # the pass's own reconciliation: position 0 = own fills 0, none working
        state = ev.get("reconcile") or {}
        flat = state.get("clean") is True
    else:  # every other ending's reads (``_fail``)
        state = ev.get("state") or {}
        flat = (state.get("agree") is True and state.get("held") == "0"
                and state.get("own_working") == 0)
    if not flat:
        return False, ("stage 4 did not end flat with no working order (as read: position "
                       f"{state.get('position_read')}, own fills {state.get('own_fills')}, this "
                       f"client's working orders {state.get('own_working')})")
    return True, "stage 4 ended flat with no working order of this client"


def _reconnect(cfg, ev: dict, first, rec: dict) -> tuple[str, str]:
    flat, why = _ended_flat(ev)
    rec["stage_ended_flat"] = why
    if not flat:
        return "NOT_RUN", why
    s = X._session(cfg)
    try:
        s.connect()  # the same config: the same client id, the same day
        rec["reconnected_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
        state = rec["state_at_reconnect"] = _read_state(s)
        if not (state["agree"] and state["held"] == "0" and state["own_working"] == 0):
            return "NOT_FLAT_AT_RECONNECT", (
                f"after the reconnect the reads show position {state['position_read']}, own "
                f"fills {state['own_fills']}, this client's working orders "
                f"{state['own_working']} ({state['stop_status']}): nothing more was read; look "
                "at the TWS window now (the TWS procedure)")
        completed = s.completed_orders()
        execs = s.executions()
        with s._cond:
            echoes = [dict(e) for e in s.completed_echoes]
            wire = [dict(w) for w in s.wire_events if w.get("msg") == "completedOrder"]
    finally:
        rec["order_frames_sent"] = s.order_frames_sent  # never anything but 0: reads only
        try:
            s.disconnect()
        except Exception as exc:  # noqa: BLE001 - recorded; the reads are already made
            rec["disconnect_error"] = redact_accounts(f"{type(exc).__name__}: {exc}")
    return _reconnect_compare(ev, first, rec, completed, execs, echoes, wire)


def _reconnect_compare(ev, first, rec, completed, execs, echoes, wire) -> tuple[str, str]:
    """C9's three questions, from the reads after the reconnect against this stage's record."""
    with first._cond:
        sent = {oid: (t.proposed, None if t.status is None else t.status.value, t.raw_status)
                for oid, t in first._tracks.items()
                if t.own and t.placed_here and t.proposed is not None}
        before = {e.exec_id: e for e in first._execs.values()
                  if e.client_id == first._cfg.client_id and e.order_id in sent}
    done = {r.order_id: r for r in completed if r.own}
    echo_of = {e["order_id"]: e for e in echoes}
    present = {w.get("order_id"): w.get("present") for w in wire}
    orders: dict = {}
    for oid, (p, status, raw) in sorted(sent.items()):
        row, echo = done.get(oid), echo_of.get(oid)
        diffs = (["no completed-order message for this order"] if echo is None
                 else list(_differences(p, echo)))
        orders[str(oid)] = {
            "order_ref_sent": p.order_ref, "status_before": raw or status,
            "listed": row is not None,
            "order_ref": None if row is None else row.order_ref,
            "experiment_prefix": None if row is None else row.experiment,
            "status": None if row is None else row.raw_status,
            "completed_time": None if row is None else row.updated_at.isoformat(),
            "ref_and_status_whole": row is not None and row.order_ref == p.order_ref
            and row.experiment and row.status.value == status,
            "echo_differences": diffs, "echo_present_fields": present.get(oid)}
    sib = (ev.get("sibling_hazard") or [{}])[-1].get("sibling")
    s_rec = orders.get(str(sib)) if sib else None
    rec["sibling"] = {"order_id": sib, "listed_cancelled_with_its_reference": bool(
        s_rec and s_rec["ref_and_status_whole"] and s_rec["status"] in X.CANCELLED_TEXT)} \
        if sib else {"order_id": None, "why": "no sibling exit was secured in this stage: every "
                                              "order of the stage is checked instead"}
    now = {e.exec_id: e for e in execs}
    fields = ("order_id", "client_id", "perm_id", "order_ref", "experiment", "side", "shares",
              "price", "time")
    executions = {}
    for xid, e in sorted(before.items()):
        a = now.get(xid)
        executions[xid] = {"order_id": e.order_id, "listed": a is not None,
                           "differences": [] if a is None else [
                               f for f in fields if getattr(a, f) != getattr(e, f)]}
    rec.update(orders=orders, executions=executions,
               counts={"completed_rows_of_this_client": len(done),
                       "orders_of_this_stage": len(sent),
                       "executions_of_this_stage": len(before),
                       "executions_read": len(execs)})
    listed = all(o["ref_and_status_whole"] for o in orders.values())
    whole = all(not o["echo_differences"] for o in orders.values())
    execs_whole = all(x["listed"] and not x["differences"] for x in executions.values())
    sib_ok = rec["sibling"].get("listed_cancelled_with_its_reference", True)
    rec.update(listed_whole=listed, echoes_whole=whole, executions_whole=execs_whole)
    missing = [n for n, ok in (("the sibling exit listed Cancelled with its reference", sib_ok),
                               ("every order listed with its reference and final status", listed),
                               ("every echo whole", whole),
                               ("every execution whole", execs_whole)) if not ok]
    if missing:
        return "NOT_WHOLE", "after the reconnect, NOT shown: " + "; ".join(missing)
    return "SHOWN", (f"after the reconnect: {len(sent)} order(s) listed with their references, "
                     f"final statuses and echoes whole, {len(before)} execution(s) whole"
                     + ("" if not sib else f"; the sibling exit {sib} listed Cancelled"))


def _write_interrupted(cfg, stage: str, ev: dict) -> None:
    """An interruption of stage 4 passes the runner (``run_stage`` catches ``Exception`` only):
    its evidence, the ``STAGE4_INTERRUPTED`` message included, is written here as the runner
    writes it, before the interruption propagates. A failed write is said on stderr."""
    try:
        ev["submissions_after"] = X._journal_used(cfg)
        ev["finished_at"] = datetime.now(UTC).isoformat()
        try:
            path = X._write(cfg, stage, ev)
        except (TypeError, ValueError) as exc:  # the diagnostics must never cost the evidence
            ev["session_diagnostics"] = {"error": redact_accounts(
                f"diagnostics not serialisable: {type(exc).__name__}: {exc}")}
            path = X._write(cfg, stage, ev)
        print(f"evidence: {path}", file=sys.stderr, flush=True)
    except Exception as exc:  # noqa: BLE001 - the interruption still propagates; said so
        print("the evidence could not be written: "
              + redact_accounts(f"{type(exc).__name__}: {exc}"), file=sys.stderr, flush=True)


# --- abort ----------------------------------------------------------------------------------------
def abort(cfg, ev: dict) -> None:
    """Re-read the position and the experiment's own fills FIRST. When they agree on flat (or on
    a short: an exit can only deepen it) abort cancels every working order of THIS client by its
    own order id (children first). Otherwise (a share held, a disagreement, a failed read) it
    never cancels an index exit nor the entry of one: only this client's other working orders.
    Never a global cancel. Works even when the journal is unknown. Its read of the open orders
    failing is a HALT (``ABORT_ORDERS_NOT_READ``, the manual reconciliation): nothing is
    cancelled."""
    s = X._session(cfg)
    try:
        s.connect()
        state = ev["state"] = _position_state(s)
        flat = (state["agree"] and Decimal(state["held"]) <= 0
                and state["own_working"] is not None)
        ev["flat"] = flat
        try:
            mine = [o for o in s.open_orders() if o.own]
        except Exception as exc:  # noqa: BLE001 - a failed read is a halt, never a bare error
            ev["open_orders_error"] = why = redact_accounts(f"{type(exc).__name__}: {exc}")
            ev.update(passed=False, result="ABORT_ORDERS_NOT_READ", why_failed=_halt(
                "ABORT_ORDERS_NOT_READ", f"abort could not read this client's working orders "
                f"({why}), so it cancelled nothing", state))
            return
        ev["found"] = [X._row(o) for o in mine]
        guarded = {o.parent_id for o in mine if _protective(o) and o.parent_id}
        targets = mine if flat else [o for o in mine if not _protective(o)
                                     and o.order_id not in guarded]
        ev["left_working"] = [X._row(o) for o in mine if o not in targets]
        ev["cancels_requested"], ev["cancel_errors"] = [], []
        for o in sorted(targets, key=lambda o: (o.parent_id == 0, o.order_id)):
            t = s._tracks.get(o.order_id)
            if t is not None and t.status in FINAL_STATUSES:
                continue
            try:
                ev["cancels_requested"].append(X._row(s.cancel(o.order_id)))
            except Exception as exc:  # noqa: BLE001 - reported, the next one is still tried
                ev["cancel_errors"].append({"order_id": o.order_id,
                                            "error": redact_accounts(str(exc))})
        time.sleep(X.READ_BACK_WAIT_SECONDS)
        after = _lookups(s)
        ev["after"] = after
        remaining = [r for r in after["open_orders"].get("rows", []) if r["own"]]
        ev["remaining_own_working"] = remaining
        still = {r["order_id"] for r in remaining}
        done = {r["order_id"]: r["status"] for r in after["completed_orders"].get("rows", [])
                if r["own"]}
        reads_ok = after["open_orders"].get("completed") and after["completed_orders"].get(
            "completed")
        ev["cancels_confirmed"] = [r for r in ev["cancels_requested"]
                                   if reads_ok and r["order_id"] not in still
                                   and done.get(r["order_id"]) in X.CANCELLED_TEXT]
        confirmed = {r["order_id"] for r in ev["cancels_confirmed"]}
        ev["cancels_unconfirmed"] = [
            {**r, "status_now": next((x["status"] for x in remaining
                                      if x["order_id"] == r["order_id"]),
                                     done.get(r["order_id"], "unknown"))}
            for r in ev["cancels_requested"] if r["order_id"] not in confirmed]
        if flat:
            ev["passed"] = (bool(after["open_orders"]["completed"]) and not remaining
                            and Decimal(state["held"]) == 0)
            if Decimal(state["held"]) < 0:
                ev["result"] = "ABORT_SHORT_POSITION"
                ev["state_after"] = now = _position_state(s)
                ev["why_failed"] = _ending("ABORT_SHORT_POSITION", "this script reads a SHORT "
                                           "SPY position: every working order of this client "
                                           "was asked to cancel", now)
            return
        ev["passed"] = False
        kept = [r["order_id"] for r in ev["left_working"]]
        result = "ABORT_EXIT_LEFT_WORKING" if kept else "ABORT_NOT_FLAT_NO_EXIT"
        ev["result"] = result
        n_req, n_ok = len(ev["cancels_requested"]), len(ev["cancels_confirmed"])
        cancels = (f"asked TWS to cancel {n_req} other order(s); {n_ok} confirmed cancelled by a "
                   "later read")
        if ev["cancels_unconfirmed"]:
            cancels += "; NOT confirmed: " + ", ".join(
                f"order {r['order_id']} ({r['status_now']})" for r in ev["cancels_unconfirmed"])
            cancels += " - treat it as still working"
        shown = [k for k in kept if any(r["order_id"] == k and r.get("reason") != X.LOCAL_ONLY
                                        for r in remaining)]
        ev["left_working_shown_by_broker"] = shown
        what = (f"this script does not read the account flat, so abort left this client's index "
                f"exit(s) {kept} uncancelled (the broker's open-orders answer shows "
                f"{shown or 'none of them'} working); it {cancels}" if kept else
                "this script does not read the account flat; no index exit of this client is "
                f"working; abort {cancels}")
        ev["state_after"] = now = _position_state(s)
        ev["why_failed"] = _ending(result, what, now) + (" " + ABORT_EXIT_NOTE if kept else "")
    finally:
        X._diagnose(s, ev)
        s.disconnect()
