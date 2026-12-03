"""The runtime's paper broker binding: ``paper-runtime-1`` ONLY (DECIDED 72; NOT authorized to run).

SDK-free, like ``IbkrPaperBroker``, which it extends WITHOUT changing it (the two earlier
experiments and ``paper-test-3`` keep that class exactly as it is: no price condition, no index,
no environment declared). ``IndexExitPaperBroker`` refuses any session whose caps are not
``caps.PAPER_RUNTIME_1`` and adds exactly what the runtime's S&P 500 path needs:

* ``environment()`` PAPER: the execution core sends an anchored entry only to a broker that
  declares SIM or PAPER; the order session is a paper session (its config and identity gate);
* ``supports_price_conditions()`` True, and ``submit`` maps the core's ``OrderIntent.condition``
  (a price condition on the S&P 500 index, released as a market order) to
  ``conditions.IndexTrigger`` on the ``OrderSpec``. Every order still goes through the session's
  ``place``: the pre-trade guard, the wire re-check and the submission journal. The session itself
  values an index-fired SELL for the guard (``guard.market_sell_value``: the live bid, else its
  BUY parent's limit, else this experiment's entry fill price); the binding adds nothing to it. A
  condition on any other contract than the index the session resolved is refused here (nothing
  sent);
* ``resolve`` of the S&P 500 index instrument returns the index the SESSION resolved
  (``PaperOrderSession.resolve_index``, called once, when the binding is built);
* ``reference_quote``: the index's LAST with ITS OWN time (the exchange's last-trade time, tick 45;
  a size-only update never moves it), read at market-data type 1. LIVE only when the adapter
  labels the read LIVE with type 1 delivered and both the last and its time are present; anything
  else is UNAVAILABLE (the gateway then decides nothing);
* ``modify_condition`` -> ``PaperOrderSession.modify_condition`` (the level only, confirmed by the
  broker's open-order echo);
* PROTECTION FROM THE BROKER'S OWN ECHO: an index-fired exit is handed to the execution core WITH
  its condition only when the broker itself listed it and its latest open-order echo shows exactly
  what was sent (``conditions.echo_differences`` empty: the order's side, type, quantity and
  parent; the condition's type, index, exchange, direction, level and trigger method; both flags
  and the overnight flag, never sent; the group and its type), and, for an exit of a
  one-cancels-all group, only when both exits of the group are working and echo exactly as sent.
  Otherwise the core sees the exit without a condition and reports the position unprotected,
  exactly as it reports any unprotected position (``ExecutionCoordinator._stop_matches``). What
  was sent survives a restart: every index-fired order this binding placed or amended is written
  to ``sent_record`` (the runtime's own state directory, no account in it) once the session has
  it; an order with no record (a crash between the frame and the write) is reported unprotected;
* an index-fired exit is protective: it is cancelled or shrunk only after the exit dry check, as a
  stop is (``IbkrPaperBroker._dry_check_exit``);
* strict quotes and the touch exit: the bounded exit mode of the paper experiments. SPY's bid and
  ask are each dated by their PRICE (``price_dated``): the read-only adapter moves a side's time on
  a size change too, and a size-only update must not refresh a price's time;
* THE CLOSE FIX (the owner's decision of 2 December 2026, DECIDED 82): while the core executes an
  action that is not an opening (a close, a reduction, a stop change), the reference time is
  refreshed at every read (``refreshed_reference_time``), so an exit's quote is aged by its own
  read, not by the decision's elapsed time; an opening keeps the decision's reference time;
* THE SIBLING EXIT (correction round 1, the review's section 4; as ``paper_test_3._secure_sibling``
  does it): every call of this binding, and the runtime between its cycles (``watch``), first looks
  at the index exits. Once either exit of a pair has reported any fill, its sibling must be
  Cancelled by the broker within ``SIBLING_WAIT_SECONDS`` of the fill's receipt; otherwise this
  binding cancels it; either way a read must then show it gone from the open orders and Cancelled
  in the completed orders. When that cannot be confirmed, or both exits sold, the binding HALTS
  (``PaperHalt``; the marker ``halt_file`` in the runtime's state directory, which only the owner
  removes): from then on it sends nothing but the narrow retry's cancel below (every placement,
  amendment and cancel the core asks for is refused, and so is every placement and amendment
  frame at the session, ``pre_send_check``; a cancel takes the session's own cancel path), and
  the text names the order and says to cancel it in TWS at once;
* THE NARROW RETRY WHILE HALTED (the owner's decision of 2 December 2026, DECIDED 78, point 3):
  when the HALT was written because a sold exit's sibling could not be confirmed cancelled, the
  binding names that one order (id and reference, ``HALT_RETRY_FILE`` beside the marker, written
  before it) and, halted, retries its cancel alone at most every ``HALT_RETRY_SECONDS``, each
  attempt read before and after; only while the broker's executions confirm the pair's sale, no
  share is held and the order is listed as named. It stops at Cancelled or Filled; the HALT stays.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from tradingbot.execution.broker import (
    AckLost,
    BrokerEnvironment,
    BrokerError,
    BrokerOrder,
    BrokerQuote,
    ConditionDirection,
    ContractRef,
    OrderIntent,
    OrderNotFound,
    OrderSide,
    OrderStatus,
    OrderType,
    PriceCondition,
    QuoteQuality,
)
from tradingbot.execution.shadow_quotes import map_snapshot
from tradingbot.ibkr.errors import IbkrError
from tradingbot.ibkr_orders.broker import IbkrPaperBroker, PartialBracket
from tradingbot.ibkr_orders.caps import PAPER_RUNTIME_1
from tradingbot.ibkr_orders.conditions import (
    PRICE,
    IndexTrigger,
    OrderCondition,
    echo_differences,
)
from tradingbot.ibkr_orders.guard import ProposedOrder
from tradingbot.ibkr_orders.mapping import FINAL_STATUSES
from tradingbot.ibkr_orders.records import (
    AmendRejected,
    OrderNotWorking,
    OrderOutcomeUnknown,
    OrderRefused,
    OrderSnapshot,
    OrderSpec,
)
from tradingbot.ibkr_orders.records import PartialBracket as _SessionPartialBracket
from tradingbot.models import AssetClass, Instrument

INDEX_MARKET_DATA_TYPE = 1  # live only: a delayed or frozen index value never decides anything
# One index read's window (the review's section 6: a shorter stream). An index has no bid or ask, so
# the adapter's stream never ends early and waits its whole window (8 s by default); the last and
# its own time arrive with the subscription. Neither delivered within it: UNAVAILABLE.
INDEX_STREAM_SECONDS = 2.0
# The deadline of every unfilled entry this binding sent (the review's section 6), kept across a
# restart beside the record of what was sent (the runtime's state directory).
ENTRY_DEADLINES = "paper_entry_deadlines.json"
ENTRY_RETRY_SECONDS = 5.0  # an expired entry whose cancel was not confirmed: asked again this late
# The sibling exit (as paper_test_3.SIBLING_WAIT_SECONDS): an exit reported a fill; the broker's own
# cancel of its sibling is awaited this long from the fill's receipt, then this binding cancels it
# and awaits the Cancelled status as long again.
SIBLING_WAIT_SECONDS = 2.0
# THE NARROW RETRY WHILE HALTED (the owner's decision of 2 December 2026, DECIDED 78, point 3): a
# HALT written because the sibling of a SOLD exit could not be confirmed cancelled names that one
# order (its id and reference) in this record beside the marker, written BEFORE the marker; while
# the marker it names stands, the halted binding retries the cancel of that order alone and
# verifies the outcome by a read. Nothing else acts while halted.
HALT_RETRY_FILE = "PAPER_HALT.retry.json"
# Between two attempts. Each attempt is one cancel (the session waits for its answer) and one
# verifying read; five seconds leaves the broker time to answer each, keeps the retry to about a
# dozen cancels a minute (far from any message pacing), and still removes the hazard within
# seconds once the broker accepts. No busy loop: the wait between attempts is the runtime's own.
HALT_RETRY_SECONDS = 5.0
# A cancel confirmed by a read: gone from the open orders and Cancelled in the completed orders,
# read at most this many times, this far apart (reads only).
CONFIRM_READS = 3
CONFIRM_READ_WAIT_SECONDS = 0.5
WATCH_SECONDS = 0.05  # how often a wait of this binding looks at the session's callbacks
CANCELLED = frozenset({OrderStatus.CANCELLED, OrderStatus.API_CANCELLED})
# An index exit PROTECTS only while it is held or live at the broker: never while Inactive (held or
# rejected; the adapter keeps it open), PendingCancel, PendingSubmit, partly filled or unknown.
PROTECTING = frozenset({OrderStatus.PRE_SUBMITTED, OrderStatus.SUBMITTED})
# The reconciliation rule (runtime.paper.working_while_flat): a working order of the experiment
# while the ledger or the broker holds no share; while one is open no opening is sent.
WORKING_WHILE_FLAT = "PAPER_WORKING_ORDER_WHILE_FLAT"
# The send-time deadline of an anchored opening (``entry_deadline``), refused at the frame.
ENTRY_SEND_DEADLINE = "ENTRY_SEND_DEADLINE_PASSED"
# ONE OPENING PER JOURNAL (the lead's decision on the review's condition (b) 2; the owner's to
# reverse): once the experiment's submission journal holds an opening, a second one is refused,
# whatever the count (the cap of 6 alone would let a second bracket through after an index-fired
# exit or an unfilled entry).
ONE_OPENING = "ONE_OPENING_PER_JOURNAL"


class PaperHalt(BrokerError):
    """HALT (nothing was sent because of it): an index exit sold the share and its sibling could
    not be confirmed cancelled, or both exits sold. From then on the binding sends nothing but the
    narrow retry's one cancel; the text names the order and says what to do in TWS at once."""


def price_dated(snap):
    """The adapter's snapshot with each side dated by its PRICE, never later than the adapter's own
    side time: the side's latest price change, else (no price change yet: the image, whose own time
    the snapshot does not keep) the subscription's first tick, which is no later than the image.
    The adapter moves a side's time on a size change as well (``ibkr.models.SideEvidence``); a
    size-only update must not refresh a price's time (the brief's quote rule). Unknown: None, and
    the strict mapping then makes the quote UNAVAILABLE."""
    mono, waited, first = snap.observed_at_monotonic, snap.waited_ms, snap.first_tick_ms

    def known(x) -> bool:
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

    start = (mono - waited / 1000 + first / 1000
             if known(mono) and known(waited) and known(first) else None)

    def dated(price_change, side_time):
        t = price_change if known(price_change) else start
        return None if t is None or not known(side_time) else min(t, side_time)

    return replace(snap, bid_at_monotonic=dated(snap.bid_price_change_monotonic,
                                                snap.bid_at_monotonic),
                   ask_at_monotonic=dated(snap.ask_price_change_monotonic,
                                          snap.ask_at_monotonic))


class IndexExitPaperBroker(IbkrPaperBroker):
    """``IbkrPaperBroker`` for the runtime's ONE experiment, ``paper-runtime-1``. The session must
    be connected (order mode verified) when the binding is built: the index is resolved then."""

    # The one experiment this binding serves (paper-portfolio-1's subclass names its own:
    # ``portfolio_binding.PortfolioPaperBroker``, DECIDED 80).
    EXPERIMENT = PAPER_RUNTIME_1

    def __init__(self, session: Any, *, sent_record: str | os.PathLike | None = None,
                 halt_file: str | os.PathLike | None = None) -> None:
        if getattr(session, "caps", None) is not self.EXPERIMENT:
            raise BrokerError("the runtime binding serves the experiment "
                              f"{self.EXPERIMENT.name!r} only")
        super().__init__(session, exit_at_touch=True, strict_quotes=True)
        self._record_path = None if sent_record is None else Path(sent_record)
        self._recorded: dict[int, ProposedOrder] = self._load_record()
        self._index_ref = self._index_contract(session)
        self.reference_reports: list[dict] = []  # evidence: every index read, in order
        # the HALT (the review's section 4): a marker in the runtime's state directory
        self._halt_path = None if halt_file is None else Path(halt_file)
        self._halt_text: str | None = None
        # the narrow retry while halted: the one order its HALT named (durably, beside the marker)
        self._retry_path = (None if self._halt_path is None
                            else self._halt_path.with_name(HALT_RETRY_FILE))
        self.retry_reports: list[dict] = []  # evidence: every attempt and its reads, in order
        self._retry: dict | None = self._load_retry()
        self._retry_at = 0.0  # monotonic: the next attempt (after a start: at once)
        self._secured: set[str] = set()  # one-cancels-all groups whose sibling is confirmed gone
        self._watching = False
        self.sibling_reports: list[dict] = []  # evidence: every securing of a sibling, in order
        # the reconciliation rule (runtime.paper.working_while_flat): openings refused while set
        self.opening_block: str | None = None
        # timing (the review's section 6): the decision's observations and the entry's deadline
        self.anchor_limits: dict[str, float] | None = None  # set by the runtime from its mapping
        self._published_at: datetime | None = None
        self._index_read: tuple | None = None  # (reference time, quote, evidence, seen)
        self._spy_seen: datetime | None = None
        self._sending: tuple[datetime, str] | None = None  # the deadline of the frames in flight
        self._deadlines_path = (None if self._record_path is None
                                else self._record_path.with_name(ENTRY_DEADLINES))
        self._deadlines: dict[int, dict] = self._load_deadlines()
        self.entry_reports: list[dict] = []  # evidence: every entry cancelled at its deadline
        self.record_problems: list[str] = []  # the durable record not written (evidence)
        # set while the durable record lacks what this process sent (a write failed); the runtime
        # alerts it (PAPER_SENT_RECORD_NOT_WRITTEN): after a restart those exits would be reported
        # unprotected and their sibling not secured by the product
        self.record_unwritten: str | None = None
        self._record_retry_at = 0.0  # monotonic: when the unwritten record is written again
        self._listed: set[int] | None = None  # this client's orders the current read listed
        session.pre_send_check = self._pre_send  # every frame of the session passes it

    def _index_contract(self, session: Any) -> ContractRef | None:
        """The index the SESSION resolved for the caps' one condition (called once, when the
        binding is built)."""
        index = session.index or session.resolve_index()
        return ContractRef(
            symbol=index.symbol, asset_class=AssetClass.INDEX, sec_type=index.sec_type,
            exchange=index.exchange or PAPER_RUNTIME_1.index_condition.exchange,
            currency=index.currency, con_id=index.con_id,
            min_tick=Decimal(str(index.min_tick)))

    def close(self) -> None:
        """Disconnect the order session (the runtime service's ``close`` in paper mode). Nothing is
        cancelled: working orders stay at the broker, as after any restart."""
        self._s.disconnect()

    # ------------------------------------------------------------------ declarations
    def environment(self) -> BrokerEnvironment:
        return BrokerEnvironment.PAPER

    def supports_price_conditions(self) -> bool:
        return True

    @property
    def experiment(self):
        """The session's experiment caps (always ``caps.PAPER_RUNTIME_1``)."""
        return self._s.caps

    @property
    def index_contract(self) -> ContractRef:
        return self._index_ref

    def _is_index(self, contract: ContractRef) -> bool:
        ref = self._index_ref
        return (contract.symbol == ref.symbol and contract.sec_type == ref.sec_type
                and contract.con_id in (None, ref.con_id))

    # ------------------------------------------------------------------ reads
    def quote(self, contract: ContractRef) -> BrokerQuote:
        """``IbkrPaperBroker.quote`` in its strict mode, with each side dated by its price
        (``price_dated``). A failed or malformed read is a ``BrokerError`` (nothing was sent)."""
        self._guard(acting=False)
        pinned = self._s.contract
        if contract.con_id not in (None, pinned.con_id) or contract.symbol != pinned.symbol:
            raise BrokerError("quotes are available for the experiment's contract only")
        now = datetime.now(UTC)  # taken BEFORE the read: any lag only ages the sides
        at = now if self._reference is None else min(now, self._reference)
        try:
            report = self._s.quote(pinned)
        except IbkrError as exc:
            raise BrokerError(f"quote failed: {exc}") from exc
        try:
            attempts = list(report.attempts)
            best = next((a for a in reversed(attempts) if a.two_sided_valid), attempts[-1])
            q, evidence = map_snapshot(price_dated(best), contract, at=at)
            self.last_quote_report = {
                "status": str(getattr(report, "status", "")),
                "reason": str(getattr(report, "reason", "")),
                "flags": [str(f) for f in getattr(best, "flags", ())],
                "market_data_type": getattr(best, "market_data_type", None),
                **evidence.as_dict()}
            self.quote_reports.append({**self.last_quote_report, "bid": str(q.bid),
                                       "ask": str(q.ask)})
            self._spy_seen = _older_side(best, evidence, q)
            return q
        except Exception as exc:  # mapped: nothing was sent or cancelled
            raise BrokerError(f"quote unreadable: {type(exc).__name__}: {exc}") from exc

    def resolve(self, instrument: Instrument) -> ContractRef:
        ic = PAPER_RUNTIME_1.index_condition
        if instrument.asset_class == AssetClass.INDEX and instrument.symbol == ic.symbol \
                and instrument.exchange in (None, ic.exchange):
            return self._index_ref
        return super().resolve(instrument)

    def reference_quote(self, contract: ContractRef) -> BrokerQuote:
        """The index's last and its own time, never a bid or an ask (see the module doc). Its
        age is measured at the read's OBSERVATION (the snapshot's own wall time less the last's
        exchange time), as SPY's sides are, and handed to the core relative to the read's
        reference time. ONE read per reference time (the runtime sets one at the start of each
        cycle and one for each post's decision): a second request with the same reference time
        (that cycle's reconciliation after a decision) is answered from it (``reused``). The
        window is ``INDEX_STREAM_SECONDS`` (an index has no bid or ask, so a read always waits
        it out)."""
        self._guard(acting=False)
        if not self._is_index(contract):
            raise BrokerError("reference quotes are available for the session's index only")
        cached = self._index_read
        if cached is not None and self._reference is not None and cached[0] == self._reference:
            self.reference_reports.append({**cached[2], "reused": True})
            return cached[1].model_copy(update={"contract": contract})
        now = datetime.now(UTC)  # taken BEFORE the read, as ``quote`` does
        at = now if self._reference is None else min(now, self._reference)
        try:
            report = self._s.quote(self._s.index, market_data_type=INDEX_MARKET_DATA_TYPE,
                                   stream_seconds=INDEX_STREAM_SECONDS)
            best = list(report.attempts)[-1]
        except Exception as exc:  # any failed read: nothing is decided on it
            raise BrokerError(f"index quote failed: {type(exc).__name__}: {exc}") from exc
        try:
            label = str(getattr(best.quality, "value", best.quality))
            last = best.last if isinstance(best.last, (int, float)) and not isinstance(
                best.last, bool) and math.isfinite(best.last) and best.last > 0 else None
            _ = (best.market_data_type, best.last_trade_time, best.received_at)
        except Exception as exc:  # a malformed read: nothing is decided on it
            raise BrokerError(f"index quote unreadable: {type(exc).__name__}") from exc
        updated = seen = None
        age = None
        try:
            stamp = datetime.fromisoformat(best.last_trade_time or "")
            observed = datetime.fromisoformat(best.received_at or "")
            if stamp.tzinfo is not None and observed.tzinfo is not None:
                # the age at the read's observation; a stamp later than the local clock counts
                # as age 0 (a clock running behind: the session's NTP precondition)
                age = max((observed - stamp).total_seconds(), 0.0)
                updated = at - timedelta(seconds=age)  # never later than the reference time
                seen = min(stamp, observed)  # when the value was true, for the send deadline
        except (TypeError, ValueError):
            updated = seen = None
        live = (label == QuoteQuality.LIVE.value
                and best.market_data_type == INDEX_MARKET_DATA_TYPE
                and last is not None and updated is not None)
        rec = {"read_at": at.isoformat(), "adapter_label": label,
               "market_data_type": best.market_data_type, "last": last,
               "last_time": None if updated is None else updated.isoformat(),
               "age_at_observation": None if age is None else round(age, 3),
               "observed_at": getattr(best, "received_at", None), "live": live}
        self.reference_reports.append(rec)
        if not live:
            q = BrokerQuote(contract=contract, received_at=at, quality=QuoteQuality.UNAVAILABLE)
        else:
            q = BrokerQuote(contract=contract, last=Decimal(str(float(last))), received_at=at,
                            quality=QuoteQuality.LIVE, updated_at=updated)
        self._index_read = (self._reference, q, rec, seen if live else None)
        return q

    # ------------------------------------------------------------------ what was sent
    def _load_record(self) -> dict[int, ProposedOrder]:
        if self._record_path is None or not self._record_path.exists():
            return {}
        try:
            raw = json.loads(self._record_path.read_text(encoding="utf-8"))
            return {int(k): _proposed(v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise BrokerError(f"the record of sent index-fired orders is unreadable: {exc}") \
                from None

    def _remember(self) -> None:
        """Every index-fired order this session sent (or last amended), merged into the durable
        record (written atomically and fsync'd; no account value). A write that fails never replaces the
        outcome being reported (an unknown outcome, a partial bracket): it is recorded
        (``record_problems``) and, after a restart, the exits it misses are reported
        unprotected (fail closed)."""
        changed = False
        for oid in self._s.order_ids():
            sent = self._s.sent_and_echo(oid)[0]
            if sent is not None and sent.conditions and self._recorded.get(oid) != sent:
                self._recorded[oid] = sent
                changed = True
        # a record left unwritten is written again (``watch`` asks every ENTRY_RETRY_SECONDS)
        if (changed or self.record_unwritten) and self._record_path is not None:
            try:  # durably: the file and its folder fsync'd before the frame's outcome is used
                _write_durably(self._record_path, json.dumps(
                    {str(k): _record(v) for k, v in self._recorded.items()}, indent=1,
                    sort_keys=True))
                self.record_unwritten = None
            except OSError as exc:
                self.record_problems.append(f"the record of what was sent was not written: "
                                            f"{type(exc).__name__}: {exc}")
                self.record_unwritten = self.record_problems[-1]
                self._record_retry_at = time.monotonic() + ENTRY_RETRY_SECONDS

    def _sent(self, order_id: int) -> ProposedOrder | None:
        """What was sent for ``order_id``: this session's own record, else the durable record of
        an earlier session (after a restart)."""
        sent = self._s.sent_and_echo(order_id)[0]
        return sent if sent is not None else self._recorded.get(order_id)

    # ------------------------------------------------------------------ the echo
    def echo_problems(self, order_id: int) -> tuple[str, ...]:
        """Why the broker's echo of the index-fired order ``order_id`` does not confirm it
        (empty: it does): its own echo against what was sent, and for a grouped exit the other
        exit of the group as well (working, echoed exactly as sent). "Working" here is
        PROTECTING: PreSubmitted or Submitted by the latest callback, never Inactive (held or
        rejected), PendingCancel, PendingSubmit or unknown (the review's section 3)."""
        sent = self._sent(order_id)
        if sent is None or not sent.conditions:
            return ("not an index-fired order this binding sent",)
        _, echo, _ = self._s.sent_and_echo(order_id)
        working = self._protecting(order_id)
        out = [f"order {order_id}: {d}" for d in echo_differences(sent, echo)]
        if not working:
            out.append(f"order {order_id}: not working")
        if sent.oca_group:
            group = sorted(oid for oid in {*self._s.order_ids(), *self._recorded}
                           if oid != order_id
                           and getattr(self._sent(oid), "oca_group", "") == sent.oca_group)
            if len(group) != 1:
                out.append(f"group {sent.oca_group}: {len(group) + 1} orders, not the two exits")
            for oid in group:
                _, other_echo, _ = self._s.sent_and_echo(oid)
                other_working = self._protecting(oid)
                if self._listed is not None and oid not in self._listed:
                    out.append(f"order {oid}: not listed by the broker in this read")
                out += [f"order {oid}: {d}" for d in echo_differences(self._sent(oid),
                                                                       other_echo)]
                if not other_working:
                    out.append(f"order {oid}: not working")
        return tuple(out)

    def _dry_check_exit(self, snap: OrderSnapshot) -> bool:
        """An index-fired SELL is protective like a stop: refuse to cancel or shrink it when the
        exit it makes room for would be refused by the guard. Its one-cancels-all pair is ONE
        protection, cancelled together for the exit: the probe is judged with both gone."""
        sent = self._sent(snap.order_id)
        if snap.action != "SELL" or snap.order_type != OrderType.MKT.value or sent is None:
            return super()._dry_check_exit(snap)
        pair = tuple(oid for oid in self._s.order_ids() if oid != snap.order_id
                     and sent.oca_group
                     and getattr(self._sent(oid), "oca_group", "") == sent.oca_group)
        try:
            self._s.dry_check_exit(snap.order_id, limit_price=self.exit_limit(), with_gone=pair)
        except OrderRefused as exc:
            raise BrokerError(f"EXIT_WOULD_BE_REFUSED: {exc}; the index-fired exit "
                              f"{snap.order_ref} was NOT cancelled or resized") from exc
        except IbkrError as exc:
            raise BrokerError(f"exit dry check failed: {exc}; the index-fired exit "
                              f"{snap.order_ref} was NOT cancelled or resized") from exc
        return True

    # ------------------------------------------------------------------ the sibling exit, HALT
    def halted(self) -> str | None:
        """The HALT's text when this runtime is halted (this binding's own HALT, or the marker
        left in the state directory by an earlier process), else None. Only the owner removes the
        marker, the service stopped (docs/RUNTIME.md, paper mode, HALT)."""
        if self._halt_text is None and self._halt_path is not None and self._halt_path.exists():
            try:
                self._halt_text = self._halt_path.read_text(encoding="utf-8").strip() or "HALT"
            except OSError as exc:
                self._halt_text = f"HALT (its marker is unreadable: {type(exc).__name__})"
        return self._halt_text

    def _engage_halt(self, text: str, *, retry: dict | None = None) -> PaperHalt:
        """Halt from now on (in memory at once; the marker written for every later process).
        ``retry``: the one order the narrow retry may cancel while halted (the sibling of a sold
        exit), named durably BEFORE the marker is written (no record: nothing is retried)."""
        if self._halt_text is None:
            if retry is not None:
                self._name_for_retry(retry, text)
            self._halt_text = text
            if self._halt_path is not None:
                try:
                    _write_durably(self._halt_path, text + "\n")
                except OSError as exc:
                    self._halt_text = (f"{text} (the HALT marker could not be written: "
                                       f"{type(exc).__name__}; the halt holds for this process)")
        return PaperHalt(f"PAPER_HALT: {self._halt_text}")

    def _guard(self, *, acting: bool) -> None:
        """Every call first looks at the exits (``watch``). While halted nothing that acts is
        done (``PaperHalt``, nothing sent); a read still answers."""
        if not self._watching:
            try:
                self.watch()
            except PaperHalt:
                pass  # halted: below
        text = self.halted()
        if text is not None and acting:
            raise PaperHalt(f"PAPER_HALT: nothing is sent: {text}")

    def watch(self) -> None:
        """Looks at the index exits in memory (the session's callbacks); reads and acts only when
        an exit of a pair has reported a fill and its sibling is not yet confirmed gone
        (``secure_siblings``). Raises ``PaperHalt`` when halted; halted, the one thing it still
        does is the narrow retry of the cancel its HALT named (``_retry_named_cancel``)."""
        if self.halted() is not None:
            if not self._watching:
                self._watching = True
                try:
                    self._retry_named_cancel()
                finally:
                    self._watching = False
            raise PaperHalt(f"PAPER_HALT: {self.halted()}")
        if self._watching:
            return
        self._watching = True
        try:
            if self.record_unwritten and time.monotonic() >= self._record_retry_at:
                self._record_retry_at = time.monotonic() + ENTRY_RETRY_SECONDS
                self._remember()  # the durable record written again (a file, no broker call)
            if any(g not in self._secured and any(self._sold(i) for i in ids)
                   for g, ids in self._pairs().items()):
                self.secure_siblings()
            self._expire_entries()
        finally:
            self._watching = False

    def _pairs(self) -> dict[str, list[int]]:
        """The index exits this binding sent (this session's or the durable record's), by their
        one-cancels-all group."""
        groups: dict[str, list[int]] = {}
        for oid in sorted({*self._s.order_ids(), *self._recorded}):
            sent = self._sent(oid)
            if sent is not None and sent.conditions and sent.oca_group:
                groups.setdefault(sent.oca_group, []).append(oid)
        return groups

    def _protecting(self, order_id: int) -> bool:
        """The order is held or live at the broker by its latest callback (``PROTECTING``)."""
        return self._s.exit_state(order_id)[0] in PROTECTING

    def _sold(self, order_id: int) -> bool:
        return self._s.exit_state(order_id)[1] > 0

    def _status(self, order_id: int) -> OrderStatus | None:
        return self._s.exit_state(order_id)[0]

    def _await(self, ids: Sequence[int], until: float) -> None:
        """Waits (sending and reading nothing) until every order in ``ids`` is final or has
        reported a fill by its callbacks, or until ``until`` (monotonic)."""
        while time.monotonic() < until and not all(
                self._status(i) in FINAL_STATUSES or self._sold(i) for i in ids):
            time.sleep(WATCH_SECONDS)

    def secure_siblings(self) -> list[dict]:
        """THE SIBLING EXIT. For every pair of index exits one of which has reported a fill: the
        other must be Cancelled by the broker within ``SIBLING_WAIT_SECONDS`` of the fill's
        receipt, else this binding cancels it; then a read must show it gone from the open
        orders and Cancelled in the completed orders. Not confirmed, or both sold: HALT
        (``PaperHalt``, naming the order). Returns the evidence of each pair secured now."""
        done = []
        for group, ids in self._pairs().items():
            if group in self._secured:
                continue
            sold = [i for i in ids if self._sold(i)]
            if sold:
                done.append(self._secure(group, ids, sold))
        return done

    def _secure(self, group: str, ids: list[int], sold: list[int]) -> dict:
        t0 = time.monotonic()
        rec: dict[str, Any] = {"group": group, "sold": sold, "seen_at": _now_iso(),
                               "broker_wait_seconds": SIBLING_WAIT_SECONDS}
        self.sibling_reports.append(rec)
        if len(sold) > 1:
            rec["result"] = "BOTH_SOLD"
            raise self._engage_halt(self._both_sold_text(sold))
        if len(ids) != 2:  # never secured vacuously: the pair must be the two exits as sent
            rec["result"] = "NOT_THE_TWO_EXITS"
            raise self._engage_halt(self._not_two_text(group, ids, sold[0]))
        filled, others = sold[0], [i for i in ids if i != sold[0]]
        rec["siblings"] = others
        first = self._s.exit_state(filled)[2]
        self._await(others, (first if first is not None else t0) + SIBLING_WAIT_SECONDS)
        rec["product_cancels"] = []
        for oid in others:
            if self._sold(oid) or self._status(oid) in FINAL_STATUSES:
                continue
            rec["product_cancels"].append(oid)
            rec[f"cancel_{oid}"] = self._cancel_quietly(oid)
            self._await([oid], time.monotonic() + SIBLING_WAIT_SECONDS)
        confirmed, as_read = self._confirm_cancelled(others)
        rec.update(confirmed_by_read=confirmed, as_read=as_read,
                   seconds=round(time.monotonic() - t0, 3),
                   cancelled_by="this binding" if rec["product_cancels"] else "the broker")
        both = [i for i in ids if self._sold(i)]
        if len(both) > 1:
            rec["result"] = "BOTH_SOLD"
            raise self._engage_halt(self._both_sold_text(both))
        if not confirmed:
            rec["result"] = "NOT_CONFIRMED"
            (sibling,) = others  # exactly the two exits (above)
            raise self._engage_halt(self._sibling_text(filled, others, as_read), retry={
                "order_id": sibling, "order_ref": _bare(self._sent(sibling).order_ref),
                "filled_id": filled, "filled_ref": _bare(self._sent(filled).order_ref)})
        rec["result"] = "SECURED"
        self._secured.add(group)
        return rec

    def _cancel_quietly(self, order_id: int) -> str:
        """Cancel this client's order (a cancel is never refused by the submission cap); the read
        that follows decides. Returns what happened, for the evidence."""
        for attempt in (1, 2):
            try:
                self._s.cancel(order_id)
                return "requested"
            except OrderNotWorking as exc:
                if attempt == 2:
                    return f"not a working order of this client: {exc}"
                try:  # after a restart the order may be unknown until a read lists it
                    self._s.open_orders()
                except Exception as read:  # noqa: BLE001 - the confirming read decides
                    return f"open orders unreadable: {type(read).__name__}"
            except Exception as exc:  # noqa: BLE001 - refused or unanswered: the read decides
                return f"{type(exc).__name__}: {exc}"
        return "not requested"

    def _confirm_cancelled(self, ids: Sequence[int]) -> tuple[bool, dict]:
        """READS ONLY, at most ``CONFIRM_READS`` reads: every order in ``ids`` gone from the open
        orders and Cancelled in the completed orders."""
        as_read: dict = {}
        for attempt in range(CONFIRM_READS):
            if attempt:
                time.sleep(CONFIRM_READ_WAIT_SECONDS)
            try:
                working = {s.order_id: s.raw_status for s in self._s.open_orders() if s.own}
                done = {s.order_id: s.status for s in self._s.completed_orders() if s.own}
            except Exception as exc:  # noqa: BLE001 - unreadable: not confirmed
                as_read = {"error": f"{type(exc).__name__}: {exc}"}
                continue
            as_read = {str(i): {"in_open_orders": i in working, "open_status": working.get(i),
                                "completed_status": None if done.get(i) is None
                                else done[i].value} for i in ids}
            if all(i not in working and done.get(i) in CANCELLED for i in ids):
                return True, as_read
        return False, as_read

    def _describe(self, order_id: int) -> str:
        sent = self._sent(order_id)
        if sent is None or not sent.conditions:
            return f"order {order_id}"
        c = sent.conditions[0]
        return (f"order {order_id} ({sent.order_ref}: SELL {sent.quantity} {sent.symbol} at market "
                f"when the index trades at or {'above' if c.is_more else 'below'} {c.price})")

    def _sibling_text(self, filled: int, others: Sequence[int], as_read: dict) -> str:
        names = " and ".join(self._describe(i) for i in others)
        ids = ", ".join(str(i) for i in others)
        return (f"SIBLING EXIT POSSIBLY STILL WORKING: {self._describe(filled)} sold the share, "
                f"and its sibling {names} could not be confirmed cancelled (as read: {as_read}). "
                f"CANCEL ORDER {ids} IN THE TWS WINDOW AT ONCE: if it fires it sells a share that "
                "is no longer held (a short). Nothing more is sent but that cancel: the runtime "
                f"retries it, and only it, every {HALT_RETRY_SECONDS:.0f} s while the broker's "
                "executions confirm the sale and no share is held, and verifies it by a read; "
                "it stays halted until you remove its HALT marker")

    def _not_two_text(self, group: str, ids: Sequence[int], filled: int) -> str:
        return (f"PAIR NOT AS SENT: {self._describe(filled)} sold the share, and its "
                f"one-cancels-all group {group} has {len(ids)} recorded order(s), not the two "
                "exits, so its sibling cannot be named or confirmed cancelled. CHECK IN THE TWS "
                "WINDOW AT ONCE that no other order of this experiment works, and cancel any that "
                "does: if one fires it sells a share that is no longer held (a short). Nothing "
                "more is sent; the runtime stays halted until you remove its HALT marker")

    def _both_sold_text(self, sold: Sequence[int]) -> str:
        return (f"BOTH index exits sold: {' and '.join(self._describe(i) for i in sold)} each "
                "reported a fill: the account may be SHORT; nothing more is sent. Check the "
                "position in TWS at once and close any short by hand")

    # ------------------------------------------------------------------ the narrow retry, halted
    def _name_for_retry(self, retry: dict, text: str) -> None:
        """The one order the retry may cancel, named durably (beside the marker, before it) with
        the digest of the marker it belongs to. Not written: nothing will be retried."""
        rec = {**retry, "marker_sha256": hashlib.sha256((text + "\n").encode()).hexdigest(),
               "outcome": None, "as_read": None, "attempts": 0}
        if self._retry_path is not None:
            try:
                _write_durably(self._retry_path, json.dumps(rec, indent=1, sort_keys=True))
            except OSError as exc:
                self.retry_reports.append({"order_id": retry["order_id"], "error": (
                    f"the retry's record was not written ({type(exc).__name__}): nothing is "
                    "retried")})
                return
        self._retry = rec
        self._retry_at = time.monotonic() + HALT_RETRY_SECONDS  # the securing has just tried

    def _load_retry(self) -> dict | None:
        if self._retry_path is None or not self._retry_path.exists():
            return None
        try:
            raw = json.loads(self._retry_path.read_text(encoding="utf-8"))
            return {"order_id": int(raw["order_id"]), "order_ref": str(raw["order_ref"]),
                    "filled_id": int(raw["filled_id"]), "filled_ref": str(raw["filled_ref"]),
                    "marker_sha256": str(raw["marker_sha256"]), "outcome": raw.get("outcome"),
                    "as_read": raw.get("as_read"), "attempts": int(raw.get("attempts", 0))}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            self.retry_reports.append({"error": f"the retry's record is unreadable "
                                                f"({type(exc).__name__}): nothing is retried"})
            return None

    def halt_retry(self) -> dict | None:
        """The narrow retry's record while it belongs to the marker that stands (a copy), else
        None: a HALT of any other kind (both exits sold, a group not the two exits, a marker placed
        by hand) retries nothing."""
        r = self._retry
        return dict(r) if r is not None and self._marker_matches(r) else None

    def _marker_matches(self, r: dict) -> bool:
        """The retry belongs to the HALT marker that stands now (the same bytes as written)."""
        if self.halted() is None:
            return False
        if self._halt_path is None:  # no state directory: this process's own HALT only
            data = (self._halt_text + "\n").encode()
        else:
            try:
                data = self._halt_path.read_bytes()
            except OSError:
                return False
        return hashlib.sha256(data).hexdigest() == r["marker_sha256"]

    def _retry_named_cancel(self) -> None:
        """HALTED: retry the cancel of the ONE order the HALT named, at most every
        ``HALT_RETRY_SECONDS``, and verify it by a read. Each attempt reads first (the named order
        listed with its reference, its fills, the broker's executions of the pair's sold exit, the
        position) and sends the cancel only while the order works as named, the executions
        confirm the pair's sale and the broker holds no share; then it reads again. It stops for
        good once a read shows the order Cancelled, or Filled (the account may be short; buying
        back stays with the owner). A read that fails concludes nothing. The HALT itself stays."""
        r = self._retry
        if r is None or r["outcome"] or time.monotonic() < self._retry_at:
            return
        self._retry_at = time.monotonic() + HALT_RETRY_SECONDS
        if not self._marker_matches(r):  # read only when an attempt is due
            return
        self._retry["attempts"] += 1
        rec: dict[str, Any] = {"attempt": self._retry["attempts"], "order_id": r["order_id"],
                               "order_ref": r["order_ref"], "attempt_at": _now_iso()}
        self.retry_reports.append(rec)
        state = rec["read_before"] = self._named_state(r)
        outcome = _retry_outcome(state)
        if outcome is None:
            why = _why_not_cancel(state)
            if why:
                rec["not_sent"] = why
            else:
                rec["cancel"] = self._cancel_quietly(r["order_id"])
                state = rec["read_after"] = self._named_state(r)
                outcome = _retry_outcome(state)
        if outcome is not None:
            rec["outcome"] = outcome
            self._retry.update(outcome=outcome, as_read=state)
        if self._retry_path is not None:  # the attempts and any outcome, for a restart
            try:
                _write_durably(self._retry_path, json.dumps(self._retry, indent=1,
                                                            sort_keys=True))
            except OSError as exc:
                rec["record_error"] = f"{type(exc).__name__}: the attempt is journaled only"

    def _one_group(self, order_id: int, filled_id: int) -> bool:
        """The named order and the sold exit are exactly the two recorded members of ONE group of
        the exits this binding sent (its record of what was sent; the review of e797369, (d)): a
        retry record edited by hand to name any other order, its marker digest kept, is never
        acted on."""
        group = getattr(self._sent(order_id), "oca_group", "")
        return (bool(group) and order_id != filled_id
                and sorted(self._pairs().get(group, ())) == sorted((order_id, filled_id)))

    def _named_state(self, r: dict) -> dict:
        """READS ONLY: what the broker shows of the named order and of the pair's sale, and
        whether the two are the recorded pair (``_one_group``)."""
        try:
            listed = [s for s in self._s.open_orders() if s.own and s.order_id == r["order_id"]]
            done = [s for s in self._s.completed_orders()
                    if s.own and s.order_id == r["order_id"]]
            execs = self._s.executions()
            rows = self._s.positions()
            pinned = self._s.contract.con_id
        except Exception as exc:  # noqa: BLE001 - any failed read: nothing is concluded
            return {"read_error": f"{type(exc).__name__}: {exc}"}

        def sold(oid: int, ref: str) -> Decimal:
            return sum((e.shares for e in execs if e.order_id == oid and e.side == "SELL"
                        and _bare(e.order_ref) == ref), Decimal(0))

        row = listed[0] if listed else None
        last = done[-1] if done else None
        return {"listed": row is not None,
                "listed_ref": None if row is None else _bare(row.order_ref),
                "listed_status": None if row is None else row.raw_status,
                "listed_action": None if row is None else row.action,
                "completed_status": None if last is None else last.status.value,
                "completed_ref": None if last is None else _bare(last.order_ref),
                "named_ref": r["order_ref"],
                "one_group": self._one_group(r["order_id"], r["filled_id"]),
                "named_order_sold": str(sold(r["order_id"], r["order_ref"])),
                "pair_sale_confirmed": sold(r["filled_id"], r["filled_ref"]) > 0,
                "position": str(sum((p.quantity for p in rows if p.con_id == pinned),
                                    Decimal(0)))}

    def take_retry_reports(self) -> list[dict]:
        out, self.retry_reports = self.retry_reports, []
        return out

    def take_sibling_reports(self) -> list[dict]:
        out, self.sibling_reports = self.sibling_reports, []
        return out

    def experiment_contract_id(self) -> int:
        """The conId of the experiment's one contract, as the session resolved and pinned it."""
        return self._s.contract.con_id

    def experiment_orders(self) -> list[OrderSnapshot]:
        """READS ONLY: every working order of this experiment (this client's own, or one carrying
        the experiment's reference prefix), as the broker lists them now."""
        self._guard(acting=False)
        try:
            return [s for s in self._s.open_orders() if s.own or s.experiment]
        except IbkrError as exc:
            raise BrokerError(f"open orders unreadable: {exc}") from exc

    def _pre_send(self, p: ProposedOrder, kind: str) -> str | None:
        """The session's last word before each frame (``PaperOrderSession.pre_send_check``),
        after its guard allowed it. It can only refuse (a text: nothing counted, nothing sent)."""
        text = self.halted()
        if text is not None:
            return f"PAPER_HALT: {text}"
        if self.opening_block and p.action == "BUY" and kind != "MODIFY":
            return f"{WORKING_WHILE_FLAT}: no opening while {self.opening_block}"
        if p.action == "BUY" and kind != "MODIFY" and self._opening() is not None:
            return f"{ONE_OPENING}: {self._opening()}"
        if self._sending is not None and datetime.now(UTC) > self._sending[0]:
            return (f"{ENTRY_SEND_DEADLINE}: this frame of the opening would leave after "
                    f"{self._sending[0].isoformat()} ({self._sending[1]})")
        if p.action == "BUY" and kind == "MODIFY":  # an amendment of an opening: its own deadline
            known = self._deadlines.get(p.order_id)
            if known is None:
                return (f"{ENTRY_SEND_DEADLINE}: an amendment of the opening {p.order_id}, whose "
                        "send deadline is not known")
            if datetime.now(UTC) > datetime.fromisoformat(known["deadline"]):
                return (f"{ENTRY_SEND_DEADLINE}: this amendment of the opening {p.order_id} would "
                        f"leave after {known['deadline']} ({known['why']})")
        return None

    def _opening(self) -> str | None:
        """The opening this experiment's submission journal already holds (its first new BUY),
        described; None while it holds none."""
        for e in self._s.journal_entries():
            if e.get("action") == "BUY" and e.get("kind") != "MODIFY":
                return (f"the journal of {PAPER_RUNTIME_1.name} already holds an opening (order "
                        f"{e.get('order_id')}, {e.get('order_ref')}); a second opening is refused "
                        "whatever the count")
        return None

    # ------------------------------------------------------------------ timing (section 6)
    def set_reference_time(self, at: datetime | None) -> None:
        """A new reference time is a new decision (or cycle): its observations start afresh."""
        if at != self._reference:
            self._published_at = None
            self._spy_seen = None
        super().set_reference_time(at)

    def set_decision(self, published_at: datetime) -> None:
        """The runtime, at each post's decision (after ``set_reference_time``): when the post was
        published (the anchored entry's signal age counts from it)."""
        self._published_at = published_at

    @contextlib.contextmanager
    def refreshed_reference_time(self):
        """THE CLOSE FIX (the owner's decision of 2 December 2026, DECIDED 82; the review of
        e797369, section 4). The runtime enters this after the gateway's decision, immediately
        before the execution core executes an action that is NOT an opening (a close, a
        reduction, a stop change: ``runtime.service._PaperCoordinator``). Inside it the reference
        time is refreshed at every read: each read is stamped at the moment it is made (the time
        taken before the read, the strict quote's rule when no reference time is set), never at
        the decision's earlier time. So the core's exit reads (judged against the clock after
        each read: ``ExecutionCoordinator._usable_quote(contract, None)``) are aged by their own
        read and their sides' ages at observation, not by the decision's elapsed time. Refreshed
        at every read, not once: the close's re-price after its cancels comes seconds after the
        action starts, and a reference fixed at the start would age it by those seconds again.
        Nothing is widened: a quote older than the limit at its own observation is still refused.
        On leaving, the decision's reference time, its execution-quote observation and its index
        read are set back exactly: an opening decided after it (and the cycle's reconciliation)
        keeps its clamp and its send deadline as before."""
        saved = (self._reference, self._spy_seen, self._index_read)
        self._reference = None
        try:
            yield
        finally:
            self._reference, self._spy_seen, self._index_read = saved

    def entry_deadline(self) -> tuple[datetime | None, str]:
        """The latest moment the opening decided now may leave (and may stay unfilled): the
        earliest of the post's publication plus its signal-age limit, the index value's own time
        plus its age limit, and the older side of the execution quote last read plus its age
        limit (the mapping's anchor limits, ``anchor_limits``). (None, why) when any is unknown."""
        lim = self.anchor_limits or {}
        index_seen = None
        if self._index_read is not None and self._index_read[0] == self._reference:
            index_seen = self._index_read[3]
        parts = {"the post's publication + its signal-age limit":
                 (self._published_at, lim.get("signal")),
                 "the index value's own time + its age limit": (index_seen, lim.get("index")),
                 "the execution quote's older side + its age limit": (self._spy_seen,
                                                                     lim.get("quote"))}
        missing = [k for k, (t, x) in parts.items() if t is None or not x]
        if missing:
            return None, "unknown: " + "; ".join(missing)
        why, (t, x) = min(parts.items(), key=lambda kv: kv[1][0] + timedelta(seconds=kv[1][1]))
        return t + timedelta(seconds=x), why

    def _load_deadlines(self) -> dict[int, dict]:
        if self._deadlines_path is None or not self._deadlines_path.exists():
            return {}
        try:
            raw = json.loads(self._deadlines_path.read_text(encoding="utf-8"))
            return {int(k): {"order_ref": str(v["order_ref"]), "deadline": str(v["deadline"]),
                             "why": str(v.get("why", ""))} for k, v in raw.items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise BrokerError(f"the record of entry deadlines is unreadable: {exc}") from None

    def _save_deadlines(self) -> None:
        if self._deadlines_path is not None:
            _write_durably(self._deadlines_path, json.dumps(
                {str(k): {f: v[f] for f in ("order_ref", "deadline", "why")}
                 for k, v in self._deadlines.items()}, indent=1, sort_keys=True))

    def _note_deadline(self, order_ref: str, deadline: datetime, why: str) -> None:
        """The entry's deadline, durably, once the session has sent it (also when its outcome is
        unknown): unfilled then, it is cancelled (``_expire_entries``)."""
        for oid, ref in self._s.order_ids().items():
            if ref == order_ref and self._s.sent_and_echo(oid)[0] is not None:
                self._deadlines[oid] = {"order_ref": ref, "deadline": deadline.isoformat(),
                                        "why": why}
        try:
            self._save_deadlines()
        except OSError as exc:
            self.entry_reports.append({"order_ref": order_ref,
                                       "error": f"deadline not saved: {exc}"})

    def next_deadline(self) -> datetime | None:
        """The earliest deadline of an entry not yet known filled or gone (the runtime wakes
        then)."""
        out = [datetime.fromisoformat(v["deadline"]) for v in self._deadlines.values()]
        return min(out, default=None)

    def _expire_entries(self) -> None:
        """Every entry this binding sent that is still unfilled at its deadline is cancelled and
        confirmed (the broker's Cancelled and a read); filled or gone: forgotten. Not confirmed:
        asked again ``ENTRY_RETRY_SECONDS`` later (the core's own expiry stays as well)."""
        if not self._deadlines:
            return
        now, changed = datetime.now(UTC), False
        for oid, d in list(self._deadlines.items()):
            status, filled, _ = self._s.exit_state(oid)
            if filled > 0 or status in FINAL_STATUSES:
                del self._deadlines[oid]
                changed = True
                continue
            if now <= datetime.fromisoformat(d["deadline"]) or d.get("retry", 0) > time.monotonic():
                continue
            rec = {"order_id": oid, "order_ref": d["order_ref"], "deadline": d["deadline"],
                   "why": d["why"], "seen_at": _now_iso(), "cancel": self._cancel_quietly(oid)}
            self._await([oid], time.monotonic() + SIBLING_WAIT_SECONDS)
            rec["confirmed_by_read"], rec["as_read"] = self._confirm_cancelled([oid])
            rec["filled"] = self._sold(oid)
            self.entry_reports.append(rec)
            if rec["confirmed_by_read"] or rec["filled"]:
                del self._deadlines[oid]
                changed = True
            else:
                d["retry"] = time.monotonic() + ENTRY_RETRY_SECONDS
        if changed:
            try:
                self._save_deadlines()
            except OSError as exc:  # the read decides again after a restart; recorded
                self.entry_reports.append({"error": f"deadlines not saved: {exc}"})

    def take_entry_reports(self) -> list[dict]:
        out, self.entry_reports = self.entry_reports, []
        return out

    def _order(self, s: OrderSnapshot) -> BrokerOrder:
        """``IbkrPaperBroker._order``, plus the condition of an index-fired exit when, and only
        when, the broker's own echo confirms it (see the module doc). A row the broker did not
        list in this read (shown from local state, with a reason) never carries one."""
        out = super()._order(s)
        if not s.own or s.order_type != OrderType.MKT.value or s.reason:
            return out
        sent = self._sent(s.order_id)
        if sent is None or len(sent.conditions) != 1 or self.echo_problems(s.order_id):
            return out
        c = sent.conditions[0]  # echoed exactly: the same direction and level as sent
        if c.kind != PRICE or c.con_id != self._index_ref.con_id:
            return out
        return out.model_copy(update={"condition": PriceCondition(
            contract=self._index_ref,
            direction=ConditionDirection.ABOVE if c.is_more else ConditionDirection.BELOW,
            trigger_price=c.price, released_order_type=OrderType.MKT)})

    # ------------------------------------------------------------------ orders
    def _spec(self, o: OrderIntent) -> OrderSpec:
        c = o.condition
        triggers: tuple = ()
        if c is not None:
            if not self._is_index(c.contract) or c.contract.con_id is None:
                raise BrokerError("PRICE_CONDITION_CONTRACT: a condition only on the index the "
                                  "session resolved (nothing was sent)")
            if c.released_order_type != OrderType.MKT or o.order_type != OrderType.MKT:
                raise BrokerError("PRICE_CONDITION_KIND: an index-fired order is a market order "
                                  "(nothing was sent)")
            triggers = (IndexTrigger(c.direction.value, c.trigger_price),)
        return OrderSpec(order_ref=o.order_ref, action=o.side.value, quantity=o.quantity,
                         order_type=o.order_type.value, limit_price=o.limit_price,
                         stop_price=o.stop_price, tif=o.tif.value, index_triggers=triggers)

    def submit(self, order: OrderIntent, children: Sequence[OrderIntent] = ()) -> list[BrokerOrder]:
        """``IbkrPaperBroker.submit`` with the index condition mapped instead of refused. The same
        error mapping: nothing sent -> ``BrokerError``; anything else -> ``AckLost`` /
        ``PartialBracket``. Never retried."""
        self._guard(acting=True)
        if self.opening_block and order.side == OrderSide.BUY:
            raise BrokerError(f"{WORKING_WHILE_FLAT}: no opening while {self.opening_block} "
                              "(nothing was sent)")
        if order.side == OrderSide.BUY and self._opening() is not None:
            raise BrokerError(f"{ONE_OPENING}: {self._opening()}; nothing was sent")
        if order.parent_ref is not None or any(c.parent_ref != order.order_ref for c in children):
            raise BrokerError("children must name the entry as parent; the entry has none")
        pinned = self._s.contract
        for o in (order, *children):
            if o.contract.con_id not in (None, pinned.con_id) or o.contract.symbol != \
                    pinned.symbol:
                raise BrokerError("order is not for the experiment's contract")
        specs = [self._spec(o) for o in (order, *children)]
        deadline, why = None, ""
        if order.side == OrderSide.BUY:  # an opening: anchored (the paper mapping holds others)
            deadline, why = self.entry_deadline()
            if deadline is None or datetime.now(UTC) > deadline:
                raise BrokerError(f"{ENTRY_SEND_DEADLINE}: the opening may leave until "
                                  f"{'?' if deadline is None else deadline.isoformat()} "
                                  f"({why}); nothing was sent")
        before = self._s.submissions_used
        self._sending = None if deadline is None else (deadline, why)
        try:
            snaps = self._s.place(specs)
        except OrderRefused as exc:
            if self._sent_since(before):
                raise PartialBracket(f"refused mid-bracket: {exc}") from exc
            raise self._exit_failed(order, children, exc) from exc
        except _SessionPartialBracket as exc:
            raise PartialBracket(str(exc)) from exc
        except OrderOutcomeUnknown as exc:
            raise AckLost(str(exc)) from exc
        except IbkrError as exc:
            if self._sent_since(before):
                raise AckLost(f"outcome unknown after sending: {exc}") from exc
            raise self._exit_failed(order, children, exc) from exc
        finally:
            self._sending = None
            self._remember()  # whatever the session sent, also when the outcome is unknown
            if deadline is not None:
                self._note_deadline(order.order_ref, deadline, why)
        if order.side == OrderSide.SELL and not children:
            self._stops_cancelled.clear()
        return [self._order(s) for s in snaps]

    def modify_condition(self, order_ref: str, *, trigger_price: Decimal) -> BrokerOrder:
        """The execution core's ``ConditionalOrders.modify_condition``: the working index-fired
        order's level only, confirmed by the broker's echo (``PaperOrderSession.modify_condition``).
        Rejected (the original stands) or refused before sending: ``BrokerError``; no echo of the
        new level: ``AckLost`` (never re-sent)."""
        self._guard(acting=True)
        snap = self._find_snap(order_ref)
        before = self._s.submissions_used
        try:
            snap = self._s.modify_condition(snap.order_id, level=trigger_price)
            self._remember()
        except OrderNotWorking as exc:
            raise OrderNotFound(str(exc)) from exc
        except (OrderRefused, AmendRejected) as exc:
            if isinstance(exc, OrderRefused) and self._sent_since(before):
                raise AckLost(str(exc)) from exc
            raise BrokerError(str(exc)) from exc
        except OrderOutcomeUnknown as exc:
            self._remember()
            raise AckLost(str(exc)) from exc
        except IbkrError as exc:
            if self._sent_since(before):
                self._remember()
                raise AckLost(f"amendment outcome unknown: {exc}") from exc
            raise BrokerError(str(exc)) from exc
        return self._order(snap)

    # every other call of the core: the exits looked at first (``_guard``)
    def modify(self, order_ref: str, *, limit_price: Decimal | None = None,
               stop_price: Decimal | None = None, quantity: int | None = None) -> BrokerOrder:
        self._guard(acting=True)
        return super().modify(order_ref, limit_price=limit_price, stop_price=stop_price,
                              quantity=quantity)

    def cancel(self, order_ref: str) -> BrokerOrder:
        """``IbkrPaperBroker.cancel``, with the order of a pair's cancels made safe (the review's
        section 2 (a)): the core cancels a position's stop first. For the stop exit of a pair
        (released at or below its level) whose target still works, the pair is dry-checked, the
        TARGET is cancelled first and confirmed (the broker's Cancelled and a read), and only then
        is the stop dry-checked and cancelled. The target not confirmed: the stop is not touched.
        The stop's cancel failing after the target's: the share still has its stop."""
        self._guard(acting=True)
        snap = self._find_snap(order_ref)
        targets = self._targets_first(snap)
        if targets:
            self._dry_check_exit(snap)  # the exit they make room for would pass the guard
            for oid in targets:
                self._cancel_target(oid, order_ref)
        return super().cancel(order_ref)

    def _targets_first(self, snap: OrderSnapshot) -> list[int]:
        """The still-working targets (released at or above) of the pair whose stop is ``snap``."""
        sent = self._sent(snap.order_id)
        if (snap.action != "SELL" or sent is None or len(sent.conditions) != 1
                or sent.conditions[0].is_more or not sent.oca_group):
            return []
        out = []
        for oid in sorted({*self._s.order_ids(), *self._recorded} - {snap.order_id}):
            other = self._sent(oid)
            if (other is not None and other.oca_group == sent.oca_group and other.conditions
                    and other.conditions[0].is_more and not self._sold(oid)
                    and self._status(oid) not in FINAL_STATUSES):
                out.append(oid)
        return out

    def _cancel_target(self, oid: int, stop_ref: str) -> None:
        what = self._describe(oid)
        try:
            self._s.cancel(oid)
        except OrderNotWorking:
            pass  # no longer working: the read below decides
        except IbkrError as exc:
            raise BrokerError(f"cancel failed: the target exit {what} was not cancelled ({exc}); "
                              f"the stop exit {stop_ref} was NOT cancelled") from exc
        confirmed, as_read = self._confirm_cancelled([oid])
        if self._sold(oid):  # the target sold the share meanwhile: its stop is its sibling now
            self.secure_siblings()
            raise BrokerError(f"the target exit {what} sold the share before its cancel; its "
                              f"sibling, the stop exit {stop_ref}, is secured instead")
        if not confirmed:
            raise BrokerError(f"PROTECTIVE_CANCEL_UNCONFIRMED: the target exit {what} could not be "
                              f"confirmed cancelled (as read: {as_read}); the stop exit "
                              f"{stop_ref} was NOT cancelled")

    def open_orders(self) -> list[BrokerOrder]:
        """``IbkrPaperBroker.open_orders``; within this read an exit's pair is judged by what the
        broker LISTED in it, for the sibling as for the exit itself (the review's section 3)."""
        self._guard(acting=False)
        try:
            snaps = self._s.open_orders()
        except IbkrError as exc:
            raise BrokerError(f"open orders unreadable: {exc}") from exc
        self._listed = {s.order_id for s in snaps if s.own and not s.reason}
        try:
            return [self._order(s) for s in snaps]
        finally:
            self._listed = None

    def executions(self, since: datetime | None = None) -> list:
        self._guard(acting=False)
        return super().executions(since)

    def completed_orders(self, since: datetime | None = None) -> list[BrokerOrder]:
        self._guard(acting=False)
        return super().completed_orders(since)

    def positions(self) -> list:
        self._guard(acting=False)
        return super().positions()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _bare(ref: str | None) -> str:
    """An order reference without the experiment's prefix (the session's own form)."""
    return (ref or "").removeprefix(PAPER_RUNTIME_1.ref_prefix)


def _retry_outcome(state: dict) -> str | None:
    """What a read of the named order concludes for the narrow retry: FILLED (the order shows
    a fill: the account may be short), CANCELLED (gone from the open orders and Cancelled in the
    completed orders, under its own reference), else None. A failed read concludes nothing."""
    if "read_error" in state:
        return None
    if Decimal(state["named_order_sold"]) > 0 or (
            state["completed_status"] == OrderStatus.FILLED.value
            and state["completed_ref"] == state["named_ref"]):
        return "FILLED"
    if (not state["listed"] and state["completed_ref"] == state["named_ref"]
            and state["completed_status"] in {s.value for s in CANCELLED}):
        return "CANCELLED"
    return None


def _why_not_cancel(state: dict) -> str | None:
    """Why the narrow retry sends no cancel on this read (None: it may)."""
    if "read_error" in state:
        return f"the read failed ({state['read_error']}): nothing is assumed"
    if not state["one_group"]:
        return ("the named order and the sold exit are not the two recorded exits of one group "
                "(the record of what was sent): nothing is cancelled")
    if not state["pair_sale_confirmed"]:
        return "the broker's executions do not confirm the sale of the pair's other exit"
    if Decimal(state["position"]) > 0:
        return (f"the broker holds {state['position']} share(s): the order may be that share's "
                "protection; the ledger disagrees with the broker")
    if not state["listed"]:
        return "the named order is not listed working"
    if state["listed_ref"] != state["named_ref"] or state["listed_action"] != "SELL":
        return (f"the order listed under that id is not the one named ({state['listed_ref']}, "
                f"{state['listed_action']})")
    return None


def _older_side(snap, evidence, q: BrokerQuote) -> datetime | None:
    """When the older side of a LIVE execution quote was true: the snapshot's own wall time at
    its observation less that side's age there (for the send deadline). None: not known."""
    ages = (evidence.bid_age_seconds, evidence.ask_age_seconds)
    if q.quality != QuoteQuality.LIVE or any(a is None for a in ages):
        return None
    try:
        observed = datetime.fromisoformat(snap.received_at or "")
    except (TypeError, ValueError):
        return None
    if observed.tzinfo is None:
        return None
    return observed - timedelta(seconds=max(ages))


def _write_durably(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically and durably (the file, then its directory, fsync'd)."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _record(p: ProposedOrder) -> dict:
    """What the echo is compared with, as plain data (no account value)."""
    return {"order_id": p.order_id, "order_ref": p.order_ref, "con_id": p.con_id,
            "symbol": p.symbol, "sec_type": p.sec_type, "currency": p.currency,
            "action": p.action, "quantity": str(p.quantity), "order_type": p.order_type,
            "tif": p.tif, "parent_id": p.parent_id, "oca_group": p.oca_group,
            "oca_type": p.oca_type, "conditions_cancel_order": p.conditions_cancel_order,
            "conditions_ignore_rth": p.conditions_ignore_rth,
            "conditions": [{"kind": c.kind, "con_id": c.con_id, "exchange": c.exchange,
                            "is_more": c.is_more, "price": str(c.price),
                            "trigger_method": c.trigger_method} for c in p.conditions]}


def _proposed(d: dict) -> ProposedOrder:
    return ProposedOrder(
        order_id=int(d["order_id"]), order_ref=str(d["order_ref"]), account="",
        con_id=int(d["con_id"]), symbol=str(d["symbol"]), sec_type=str(d["sec_type"]),
        currency=str(d["currency"]), action=str(d["action"]), quantity=Decimal(d["quantity"]),
        order_type=str(d["order_type"]), limit_price=None, stop_price=None, tif=str(d["tif"]),
        outside_rth=False, parent_id=int(d["parent_id"]), oca_group=str(d["oca_group"]),
        oca_type=int(d["oca_type"]),
        conditions_cancel_order=bool(d["conditions_cancel_order"]),
        conditions_ignore_rth=bool(d["conditions_ignore_rth"]),
        conditions=tuple(OrderCondition(kind=str(c["kind"]), con_id=int(c["con_id"]),
                                        exchange=str(c["exchange"]), is_more=bool(c["is_more"]),
                                        price=Decimal(c["price"]),
                                        trigger_method=int(c["trigger_method"]))
                         for c in d["conditions"]))
