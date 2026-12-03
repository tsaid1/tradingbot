"""The runtime's paper portfolio binding: ``paper-portfolio-1`` ONLY (DECIDED 80; NOT authorized to
run). SDK-free, like the binding it extends.

``PortfolioPaperBroker`` is ``runtime_binding.IndexExitPaperBroker`` for the portfolio experiment.
Everything that binding does to protect a held position stays, unchanged and inherited: every call
looks at the exits first (``watch``); the sibling of an exit that sold is confirmed cancelled or the
binding HALTS (the marker in the runtime's state directory; nothing is sent while it exists); the
send-time deadline of an opening, checked before the order session and at every frame, and the
cancel of an entry still unfilled at it; the reconciliation rule's block of openings; strict,
price-dated quotes; the exit dry check before a protective order is cancelled or shrunk; the record
of what was sent, kept across a restart. Every order still goes through ``PaperOrderSession.place``
(the guard, its re-check at the frame, the campaign journal, the wire permit): no second way to the
wire.

What differs, each the owner's to accept (docs/RUNTIME.md, "Paper portfolio mode"):

* ONE OPENING PER JOURNAL is gone in this mode (``_opening`` is never set): the campaign journal
  holds many round trips. The guard's balance rules bound each opening instead;
* the opening's SIZE must be the one the runtime's sizer decided from the broker's balance for that
  very order reference (``record_size``); any other BUY is refused before the session
  (``SIZE_NOT_DECIDED``), nothing sent;
* THE RUNAWAY STOP: before every frame, one more submission must not exceed the rules' rate per
  minute or per day (the journal's own times); otherwise the binding HALTS, exactly as for the
  sibling, and nothing more is sent;
* the route is a stock with a STOP held at the broker (and a LIMIT target when the idea states one):
  the two exits of one entry are one pair (their one-cancels-all group), secured, dry-checked and
  cancelled as one, target first, as the index pair is; no price condition, no index;
* PROTECTION FROM THE BROKER'S OWN LISTING: an own order the broker did not list in this read (shown
  from the session's local state) is handed to the execution core as UNKNOWN, never as working, so
  it protects nothing until the broker lists it;
* THE QUOTE'S AGE IMMEDIATELY BEFORE A STOP'S CANCEL (DECIDED 94): the stop's dry check, inside a
  cancel, judges the quote it has just read against the close's own ``max_quote_age_seconds`` with
  the close's own clock and stamp (``quote_age_problem``, the core's rule in
  ``ExecutionCoordinator._usable_quote``); a stale quote keeps the stop working (``STALE_AT_CANCEL``);
* RECONNECT: ``connected`` / ``reconnect`` (the core's optional session control): a lost session is
  replaced by a new one of the same order config, connected through every check again (identity,
  order mode, the contract confirmed against the campaign journal, the baseline);
* THE HALT OF NEW EXPOSURE (DECIDED 89, point 4): while any held idea's protection is not confirmed
  by the broker's listing (``runtime.portfolio.exposure_problem``, set by the runtime as
  ``exposure_check``), no opening and no addition is sent in any idea: ``submit`` asks it afresh
  before every BUY, and ``_pre_send`` refuses such a frame while it is set. Exits, protective
  orders and their amendments still pass. No BUY amendment is ever sent in this mode (the review's
  C6, ``BUY_AMENDMENT``): the core never amends an entry.
"""
from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from tradingbot.execution.broker import (
    WORKING_STATUSES,
    BrokerError,
    BrokerIdentityError,
    BrokerOrder,
    BrokerQuote,
    ContractRef,
    OrderIntent,
    OrderSide,
    OrderStatus,
)
from tradingbot.ibkr.errors import AccountIdentityError, IbkrError
from tradingbot.ibkr_orders.broker import IbkrPaperBroker
from tradingbot.ibkr_orders.caps import PAPER_PORTFOLIO_1
from tradingbot.ibkr_orders.guard import PortfolioIdea, ProposedOrder
from tradingbot.ibkr_orders.mapping import FINAL_STATUSES
from tradingbot.ibkr_orders.portfolio import (
    RUNAWAY,
    ContractChanged,
    balance_problem,
    runaway_problem,
    size_idea,
)
from tradingbot.ibkr_orders.records import OrderRefused, OrderSnapshot
from tradingbot.ibkr_orders.runtime_binding import ENTRY_SEND_DEADLINE, IndexExitPaperBroker
from tradingbot.models import Instrument

SIZE_NOT_DECIDED = "PORTFOLIO_SIZE_NOT_DECIDED"
# The independent review's C6: the execution core never amends an entry (its amendments are the
# protective orders' prices and sizes: coordinator._apply_modify, _maintain_protection,
# _resize_confirmed), so no BUY amendment leaves this binding: neither a raised quantity (unsized
# new exposure) nor any change while new exposure is halted.
BUY_AMENDMENT = "PORTFOLIO_BUY_AMENDMENT_REFUSED"
# The owner's C12 (3 December): a changed contract id at a reconnect locks the service out.
CONTRACT_CHANGED = "PORTFOLIO_CONTRACT_CHANGED"


class ContractChangedLockout(BrokerIdentityError):
    """At a reconnect the broker resolves the session's contract to another id than the campaign
    journal confirmed (``portfolio.ContractChanged``): the runtime locks itself out
    (``lockout_reason``: ``CONTRACT_CHANGED``); no broker call and no retry follow."""

    lockout_reason = CONTRACT_CHANGED
# DECIDED 94: a stop is not cancelled when the quote read immediately before its cancel is older than
# the close's configured limit (or that limit was never handed over: fail closed).
STALE_AT_CANCEL = "PORTFOLIO_QUOTE_STALE_AT_STOP_CANCEL"
# The lead's decision on the review's section 5: the same check immediately before a stop is
# SHRUNK to make room for a reduction's exit (never on any other resize).
STALE_AT_SHRINK = "PORTFOLIO_QUOTE_STALE_AT_STOP_SHRINK"
LIMIT_UNKNOWN = "PORTFOLIO_CLOSE_QUOTE_LIMIT_UNKNOWN"
FUTURE_TOLERANCE_SECONDS = 5  # the core's own: a quote dated more than this in the future is refused


def quote_age_problem(received_at: datetime, at: datetime, limit: float) -> str | None:
    """THE CLOSE'S OWN RULE for an old quote (``ExecutionCoordinator._usable_quote``,
    ``execution/coordinator.py``): the age is ``at`` (the service clock read AFTER the quote
    returned) less the quote's ``received_at`` (its older side, dated by its price, as the strict
    quote stamps it); refused above ``limit`` or below minus five seconds. None: fresh enough."""
    age = (at - received_at).total_seconds()
    if age > limit or age < -FUTURE_TOLERANCE_SECONDS:
        return f"{age:.3f} s old against the close's limit of {limit} s"
    return None


# What the session adds to its open-orders answer from its own state (not listed by the broker).
NOT_LISTED = frozenset({"LOCAL_STATE_NOT_IN_SNAPSHOT", "SENT_NOT_VISIBLE"})


class PortfolioPaperBroker(IndexExitPaperBroker):
    """The binding of ``paper-portfolio-1``. ``reconnect_session``: builds and connects a new order
    session of the same private order config (the assembly's; None: no reconnect, the runtime then
    waits for a restart)."""

    EXPERIMENT = PAPER_PORTFOLIO_1

    def __init__(self, session: Any, *, sent_record=None, halt_file=None,
                 reconnect_session: Callable[[], Any] | None = None) -> None:
        super().__init__(session, sent_record=sent_record, halt_file=halt_file)
        # the review's D1: an addition's idea as the sizer found it, read by the session's guard
        # for that order (``session._with_idea``); the same dict for every session of the binding
        self.sized_ideas: dict[str, PortfolioIdea] = {}
        session.portfolio_ideas = self.sized_ideas
        self._new_session = reconnect_session
        self.sized: dict[str, int] = {}  # order reference -> the units the sizer decided
        self.size_reports: list[dict] = []  # evidence: every sizing, in order (no level)
        self.reconnects = 0
        self._fills_problem = ""  # the last failure to write fills, journaled once
        # the halt of new exposure: the runtime's fresh check, and its last answer (None: none)
        self.exposure_check: Callable[[], str | None] | None = None
        self.exposure_halt: str | None = None
        # the close's own policy (its max_quote_age_seconds) and clock, handed ONCE at start by
        # the runtime (runtime.portfolio.hand_close_limit): None until then
        self.close_policy: Any = None
        self.close_clock: Callable[[], datetime] | None = None
        self.last_quote: BrokerQuote | None = None  # the quote of the last read (for its age)
        self._at_cancel = False  # inside ``cancel``: the dry check judges the quote's age
        self._at_shrink = False  # inside ``modify`` shrinking a stop for a reduction: the same
        # the runtime's (``runtime.portfolio.hand_close_limit``): whether the idea of a protective
        # order has a reduction recorded and not yet sent (a shrink of its stop makes room for it)
        self.reduction_pending: Callable[[str], bool] | None = None
        # the runtime's (``runtime.portfolio.hand_close_limit``): whether a protective order's idea
        # is flat in the core's ledger (its cancel is housekeeping, not for an exit)
        self.idea_flat: Callable[[str], bool] | None = None
        self.stop_kept_reports: list[dict] = []  # each stop kept for a stale quote (evidence)
        # the owner's C7 (3 December): each PROTECTIVE frame the runaway stop refused, and the
        # moment the runaway stop engaged the HALT (the review's round 5: the cycle's refresh then
        # looks at every held idea's stop, whatever frame the HALT refuses after it)
        self.protection_refused_reports: list[dict] = []
        self.runaway_engaged: dict | None = None
        # the runtime's (``runtime.portfolio.hand_close_limit``; the review's round 5, C7's
        # delivery): the sentence naming every held idea, its contract and its stop as this
        # session last saw it, carried in the runaway HALT's own text (it survives a restart and
        # the PAPER:HALT alert delivers it every cycle, whether or not a refresh runs)
        self.protection_note: Callable[[], str] | None = None
        # the broker's position as the core last read it, per contract id, in the current set of
        # reads (None until a position is read after the latest read of the executions): the flat
        # idea's skip compares it with the ledger (the review's round 5, section 2)
        self.positions_read: dict[int, Decimal] | None = None
        # the runtime's (``runtime.portfolio.hand_close_limit``; the review's D5): what the idea
        # of an order holds in the core's ledger and what the contract's other ideas hold
        self.idea_holdings: Callable[[str], tuple[Decimal, Decimal] | None] | None = None
        # THE FIRST SESSION'S EVIDENCE (the review's C10; item 10): each check the first session
        # must measure that PASSED, as the check judged it, kept in memory at the decision (no
        # I/O, so nothing is delayed) and journaled at the paper cycle's end and start
        # (``runtime.portfolio.journal_evidence``): one record per check, never per cycle
        self.evidence_reports: list[dict] = []
        self.non_opening = False  # inside the close fix's context: a non-opening's execution
        self._execution_refs: list[str] = []  # the orders that execution touched (its idea)

    def _index_contract(self, session: Any) -> ContractRef | None:
        return None  # no index, no condition: the route's protection is a stop at the broker

    # ------------------------------------------------------------------ declarations
    def supports_price_conditions(self) -> bool:
        return False

    @property
    def portfolio_rules(self):
        """The experiment's ``PortfolioRules`` (code constants; the runtime's sizer reads them)."""
        return self._s.caps.portfolio

    def campaign_balance(self) -> Decimal | None:
        """The campaign's balance as the owner recorded it in the journal's header."""
        return self._s.campaign().get("campaign_balance")

    def account_balance(self) -> tuple[Decimal | None, str]:
        """ONE read of the broker's own reported balance (None, why) when unreadable."""
        self._guard(acting=False)
        return self._s.balance()

    def opening_balance(self) -> tuple[Decimal | None, str]:
        """The balance an opening is sized on: ONE read, then the rules' check against the
        campaign's balance (``portfolio.balance_problem``). (balance, "") or (balance or None,
        the refusal's code and text)."""
        balance, _ = self.account_balance()
        problem = balance_problem(self.portfolio_rules, balance, self.campaign_balance())
        return balance, problem or ""

    def size_idea(self, **kw) -> tuple[int, dict[str, int]]:
        """``portfolio.size_idea`` with this experiment's rules (the one sizing rule)."""
        return size_idea(self.portfolio_rules, **kw)

    def record_size(self, order_ref: str, units: int, report: dict,
                    idea: tuple | None = None) -> None:
        """The runtime's sizer, at a post's decision: the units it decided for the opening or
        addition that will carry ``order_ref`` (the only size ``submit`` accepts for it); for an
        addition, its idea as the sizer found it, (held, average price, stop), for the guard's
        own idea-level bounds (D1)."""
        self.sized[order_ref] = int(units)
        if idea is not None:
            held, avg, stop = idea
            self.sized_ideas[order_ref] = PortfolioIdea(held=Decimal(held), avg_price=avg,
                                                        stop_price=stop)
        self.size_reports.append({"order_ref": order_ref, "units": int(units), **report})

    def take_size_reports(self) -> list[dict]:
        out, self.size_reports = self.size_reports, []
        return out

    # ------------------------------------------------------------------ a sale by hand (PF3)
    def confirmed_groups(self) -> dict[str, str]:
        """{order reference: group} of each own order the broker's listing shows in a group of the
        pinned one-cancels-all type (``OrderSession.confirmed_groups``). Memory only."""
        return self._s.confirmed_groups()

    def hand_executions(self) -> list[dict]:
        """Every execution in the session's contract the session has seen (today's from the broker
        and every one received live) that is NOT the experiment's own: a sale (or purchase) by
        hand. Memory only (the session's own reads)."""
        return self._s.hand_executions()

    def record_allocation(self, **kw) -> str:
        """The campaign journal's record of an allocation the execution core applied
        (``OrderSession.record_allocation``): "RECORDED", or "ALREADY" when journaled."""
        self._guard(acting=False)
        return self._s.record_allocation(**kw)

    def position_agreement(self, *, read: bool = True) -> dict:
        """The session's contract, the position the campaign journal implies and, with ``read``,
        the broker's position read now (``OrderSession.position_agreement``)."""
        if read:
            self._guard(acting=False)
        return self._s.position_agreement(read=read)

    # ------------------------------------------------------------------ session control
    def connected(self) -> bool:
        return self._s.connection_problem is None

    def session_identity(self) -> dict[str, str]:
        return {"account": self._s.account_id, "environment": "PAPER"}

    def reconnect(self) -> None:
        """Replace a lost session by a new one of the same order config, connected through every
        check again. The old one is disconnected first (it holds the journal's lock); nothing is
        cancelled. Identity refused: ``BrokerIdentityError`` (the runtime locks itself out)."""
        if self._new_session is None:
            raise BrokerError("this binding cannot reconnect: restart the service")
        with contextlib.suppress(Exception):  # already down; the new session decides
            self._s.disconnect()
        try:
            new = self._new_session()
        except AccountIdentityError as exc:
            raise BrokerIdentityError(f"identity refused on reconnect: {exc}") from exc
        except ContractChanged as exc:  # the owner's C12: terminal, never retried
            raise ContractChangedLockout(f"{CONTRACT_CHANGED}: {exc}") from exc
        except (IbkrError, OSError, ValueError) as exc:
            raise BrokerError(f"reconnect failed: {type(exc).__name__}: {exc}") from exc
        if getattr(new, "caps", None) is not self.EXPERIMENT:
            new.disconnect()
            raise BrokerError(f"a reconnect must give a session of {self.EXPERIMENT.name}")
        new.pre_send_check = self._pre_send
        new.portfolio_ideas = self.sized_ideas
        self._s = new
        self._listed = None
        self._index_read = None
        self.reconnects += 1

    # ------------------------------------------------------------------ no index, no condition
    def _is_index(self, contract: ContractRef) -> bool:
        return False

    def resolve(self, instrument: Instrument) -> ContractRef:
        if instrument.symbol not in self.portfolio_rules.routes:
            raise BrokerError(f"{instrument.symbol} has no route in {self.EXPERIMENT.name}")
        return IbkrPaperBroker.resolve(self, instrument)

    def quote(self, contract: ContractRef) -> BrokerQuote:
        """``IndexExitPaperBroker.quote``, keeping the quote read (its ``received_at`` is what the
        check before a stop's cancel judges)."""
        q = super().quote(contract)
        self.last_quote = q
        return q

    def take_stop_kept_reports(self) -> list[dict]:
        out, self.stop_kept_reports = self.stop_kept_reports, []
        return out

    def reference_quote(self, contract: ContractRef) -> BrokerQuote:
        raise BrokerError("no reference series in this route (nothing is decided on one)")

    def modify_condition(self, order_ref: str, *, trigger_price: Decimal) -> BrokerOrder:
        raise BrokerError("no conditional order in this route (nothing was sent)")

    # ------------------------------------------------------------------ the removed rule, the new ones
    def _opening(self) -> str | None:
        return None  # ONE OPENING PER JOURNAL does not exist in this mode (DECIDED 80)

    def entry_deadline(self) -> tuple[datetime | None, str]:
        """The latest moment an opening decided now may leave: the earliest of the post's
        publication plus its signal-age limit and the execution quote's older side plus its age
        limit (the family's anchor limits). No index in this route."""
        lim = self.anchor_limits or {}
        parts = {"the post's publication + its signal-age limit":
                 (self._published_at, lim.get("signal")),
                 "the execution quote's older side + its age limit": (self._spy_seen,
                                                                     lim.get("quote"))}
        missing = [k for k, (t, x) in parts.items() if t is None or not x]
        if missing:
            return None, "unknown: " + "; ".join(missing)
        why, (t, x) = min(parts.items(), key=lambda kv: kv[1][0] + timedelta(seconds=kv[1][1]))
        return t + timedelta(seconds=x), why

    def _pre_send(self, p: ProposedOrder, kind: str) -> str | None:
        problem = super()._pre_send(p, kind)
        if problem:
            return problem
        if p.action == "BUY" and kind == "MODIFY":
            return (f"{BUY_AMENDMENT}: an entry is never amended in this mode (order "
                    f"{p.order_id}); nothing was sent")
        if self.exposure_halt and p.action == "BUY":
            return self.exposure_halt  # no opening, no addition (a SELL, an amendment pass)
        runaway = runaway_problem(  # the journal's wall times and this session's monotonic ones
            self.portfolio_rules, [e.get("at") for e in self._s.journal_entries()],
            datetime.now(UTC), monotonic_at=time.monotonic(),
            sent_monotonic=[e["mono"] for e in getattr(self._s, "order_events", ())
                            if e.get("event") == "SENT_PLACE" and "mono" in e])
        if runaway:
            if p.action == "SELL" and p.order_type == "STP":
                # THE OWNER'S C7: the halt stays absolute (no exemption), but a refused STOP (the
                # floor's stop placed again, a stop of a bracket, a stop's amendment) is reported
                # for its own alert: the shares it was to protect may lack protection
                self.protection_refused_reports.append({
                    "order_ref": p.order_ref, "kind": kind, "symbol": p.symbol,
                    "con_id": p.con_id, "quantity": str(p.quantity),
                    "stop_price": None if p.stop_price is None else str(p.stop_price),
                    "noted_at": datetime.now(UTC).isoformat()})
            self.runaway_engaged = {"why": runaway, "frame": f"{p.action} {p.order_type} "
                                    f"{p.order_ref} ({kind})",
                                    "noted_at": datetime.now(UTC).isoformat()}
            try:
                note = self.protection_note() if self.protection_note is not None else ""
            except Exception as exc:  # noqa: BLE001 - fail closed: said so in the HALT
                note = (f"THE HELD SHARES MAY LACK PROTECTION: the held ideas could not be listed "
                        f"({type(exc).__name__}). Verify every position and its working stop in "
                        "TWS. ")
            frame = f"{p.action} {p.order_type} {p.order_ref} for {p.quantity}" + (
                f" at {p.stop_price}" if p.stop_price is not None else "")
            self._engage_halt(f"{runaway}: the paper portfolio session HALTED; nothing more is "
                              f"sent (the frame refused: {frame}). {note}Check every order of "
                              "the experiment in TWS; the session stays halted until you remove "
                              "its HALT marker with the service stopped")
            return f"PAPER_HALT: {runaway}"
        if self._sending is not None:  # a frame of the opening passed every check: its slack
            # (the lead's (c2): read here, after the send-time check read its own clock, so it
            # is a few microseconds SMALLER than the slack that check judged: conservative)
            left = (self._sending[0] - datetime.now(UTC)).total_seconds() * 1000
            self.evidence_reports.append({
                "kind": "OPENING_SLACK", "order_ref": p.order_ref,
                "frame": f"{p.action} {p.order_type}", **self._contract_fields(),
                "slack_ms_measured_after_the_check": round(left, 3),
                "deadline": self._sending[0].isoformat(), "deadline_why": self._sending[1]})
        return None

    def _contract_fields(self) -> dict:
        c = self._s.contract
        return {"symbol": getattr(c, "symbol", None), "con_id": getattr(c, "con_id", None)}

    def _named_state(self, r: dict) -> dict:
        """``IndexExitPaperBroker._named_state`` PER IDEA (the review's D5: with several ideas in
        the contract the narrow retry was inert, any share held withholding its cancel). The
        position the retry judges is the named order's IDEA's: zero when the pair's other exit
        sold everything that idea held in the core's ledger AND the broker's position equals
        exactly what the contract's other ideas hold there (each protected by its own stop);
        otherwise the broker's whole position, as before, and the retry withholds. A read that
        fails, or an idea not known, changes nothing."""
        state = super()._named_state(r)
        if "read_error" in state or self.idea_holdings is None:
            return state
        try:
            found = self.idea_holdings(r["order_ref"])
            sold = sum((Decimal(e.shares) for e in self._s.executions()
                        if e.order_id == r["filled_id"] and e.side == "SELL"), Decimal(0))
        except Exception:  # noqa: BLE001 - nothing concluded: as before
            return state
        if found is None:
            return state
        mine, others = found
        if sold >= mine and Decimal(state["position"]) == others:
            return {**state, "position": "0", "position_of_other_ideas": str(others)}
        return state

    def take_evidence_reports(self) -> list[dict]:
        """The first session's evidence kept since the last call (``evidence_reports``)."""
        out, self.evidence_reports = self.evidence_reports, []
        return out

    def put_back_evidence_reports(self, records: list[dict]) -> None:
        """Records taken but not journaled (``runtime.portfolio.journal_evidence`` raised): kept
        again, ahead of any kept since, for the next call (the review's round 7)."""
        self.evidence_reports[:0] = records

    @contextlib.contextmanager
    def refreshed_reference_time(self):
        """``IndexExitPaperBroker.refreshed_reference_time`` (the close fix: a non-opening's
        execution), marking that execution (``non_opening``) and the orders it touches, so that
        the evidence of the close's own reads names their idea (item 10)."""
        with super().refreshed_reference_time():
            self.non_opening, self._execution_refs = True, []
            try:
                yield
            finally:
                self.non_opening = False
                for r in self.evidence_reports:
                    if r.get("kind") == "CLOSE_READ" and r.get("order_refs") is None:
                        r["order_refs"] = list(self._execution_refs)

    def _touched(self, order_ref: str) -> None:
        if self.non_opening:
            self._execution_refs.append(order_ref)

    def executions(self, since: datetime | None = None) -> list:
        """``IndexExitPaperBroker.executions``. A new set of reads starts: the position must be read
        again in it before the flat idea's skip may use it (``positions_read``)."""
        self.positions_read = None
        return super().executions(since)

    def positions(self) -> list:
        """``IndexExitPaperBroker.positions``, remembered per contract id (``positions_read``)."""
        out = super().positions()
        seen: dict[int, Decimal] = {}
        for r in out:
            con = getattr(r.contract, "con_id", None)
            if con is not None:
                seen[con] = seen.get(con, Decimal(0)) + Decimal(r.quantity)
        self.positions_read = seen
        return out

    def last_seen(self, order_ref: str | None) -> str:
        """What this session last saw of its own order ``order_ref``, from its callbacks (no read):
        its status and what remains, or that it has no record of it."""
        ids = [oid for oid, ref in self._s.order_ids().items() if ref and ref == order_ref]
        if not ids:
            return "no record of it in this session"
        oid = max(ids)
        status, filled = self._s.exit_state(oid)[:2]
        sent = self._sent(oid)
        left = "" if sent is None else f", {Decimal(sent.quantity) - Decimal(filled)} left"
        return f"{status.value if status is not None else 'no report yet'}{left} (order {oid})"

    def take_protection_refused_reports(self) -> list[dict]:
        out, self.protection_refused_reports = self.protection_refused_reports, []
        return out

    def take_runaway_engaged(self) -> dict | None:
        """The runaway stop's engagement of the HALT since the last call (the owner's C7), or None."""
        out, self.runaway_engaged = self.runaway_engaged, None
        return out

    def submit(self, order: OrderIntent, children: Sequence[OrderIntent] = ()) -> list[BrokerOrder]:
        """``IndexExitPaperBroker.submit`` (the exits looked at first, the HALT, the reconciliation
        rule's block, the send deadline, never retried), after one more rule: an opening or an
        addition carries exactly the units the sizer decided for its reference."""
        self._touched(order.order_ref)
        if order.side == OrderSide.BUY:
            decided = self.sized.get(order.order_ref)
            if decided is None or decided != order.quantity:
                raise BrokerError(f"{SIZE_NOT_DECIDED}: {order.order_ref} carries {order.quantity}; "
                                  f"the sizer decided {decided}; nothing was sent")
            if self.exposure_check is not None:  # asked afresh: the broker's listing now
                self.exposure_halt = self.exposure_check()
            if self.exposure_halt:
                raise BrokerError(f"{self.exposure_halt}; nothing was sent")
        return super().submit(order, children)

    # ------------------------------------------------------------------ the stop and target pair
    def _remember(self) -> None:
        """Every exit of a pair this session sent (its one-cancels-all group) joins the durable
        record of what was sent, beside the conditional ones (no account, no price kept), and the
        parent writes it (``IndexExitPaperBroker._remember``: durably; a failed write alerted and
        written again until it is)."""
        added = False
        for oid in self._s.order_ids():
            sent = self._s.sent_and_echo(oid)[0]
            if (sent is not None and not sent.conditions and sent.parent_id and sent.oca_group
                    and oid not in self._recorded):
                self._recorded[oid] = sent
                added = True
        if added and self.record_unwritten is None:  # the parent writes while this is set
            self.record_unwritten = "a pair's exits are not yet in the record of what was sent"
        super()._remember()

    def _group_of(self, order_id: int) -> str:
        sent = self._sent(order_id)
        return sent.oca_group if sent is not None and sent.parent_id else ""

    def _members(self, group: str, but: int | None = None) -> list[int]:
        return sorted(oid for oid in {*self._s.order_ids(), *self._recorded}
                      if oid != but and group and self._group_of(oid) == group)

    def _pairs(self) -> dict[str, list[int]]:
        """The exits of one entry that share a one-cancels-all group (stop and target). A group
        that is not exactly the two exits is kept as it is: if one of its exits sells, the parent
        HALTS (``NOT_THE_TWO_EXITS``), never securing it vacuously."""
        groups: dict[str, list[int]] = {}
        for oid in sorted({*self._s.order_ids(), *self._recorded}):
            sent = self._sent(oid)
            if sent is not None and sent.action == "SELL" and sent.parent_id and sent.oca_group:
                groups.setdefault(sent.oca_group, []).append(oid)
        return groups

    def cancel(self, order_ref: str) -> BrokerOrder:
        """``IndexExitPaperBroker.cancel`` (the target first, then the stop, each after the stop's
        dry check), with the dry check of a stop ALSO judging the age of the quote it reads
        (DECIDED 94). A stop shrunk for a reduction is judged in ``modify`` (the lead's decision);
        no other resize is."""
        self._at_cancel = True
        self._touched(order_ref)
        try:
            return super().cancel(order_ref)
        finally:
            self._at_cancel = False

    def modify(self, order_ref: str, *, limit_price: Decimal | None = None,
               stop_price: Decimal | None = None, quantity: int | None = None) -> BrokerOrder:
        """``IndexExitPaperBroker.modify``. A stop shrunk to make room for a reduction's exit (its
        idea has a reduction recorded and not yet sent): its dry check ALSO judges the age of the
        quote it reads, as before a stop's cancel (``STALE_AT_SHRINK``). Every other resize, the
        core's upkeep among them, is not judged for the quote's age."""
        self._at_shrink = bool(quantity is not None and self.reduction_pending is not None
                               and self.reduction_pending(order_ref))
        self._touched(order_ref)
        try:
            return super().modify(order_ref, limit_price=limit_price, stop_price=stop_price,
                                  quantity=quantity)
        finally:
            self._at_shrink = False

    def _stale_problem(self, order_ref: str | None = None) -> str | None:
        """Inside a cancel (or a shrink for a reduction): why the quote just read is too old for the
        close (``STALE_AT_CANCEL``, ``STALE_AT_SHRINK``), or why it cannot be judged
        (``LIMIT_UNKNOWN``: fail closed), or None. No quote recorded for the check (a price
        obtained without a read through ``quote``): refused too (the review's round 4)."""
        policy, clock, q = self.close_policy, self.close_clock, self.last_quote
        if policy is None or clock is None:
            return (f"{LIMIT_UNKNOWN}: the close's quote-age limit was not handed to the binding "
                    "at start")
        code = STALE_AT_SHRINK if self._at_shrink and not self._at_cancel else STALE_AT_CANCEL
        if q is None:
            return f"{code}: no quote was recorded for this check, so its age is unknown"
        at, limit = clock(), float(policy.max_quote_age_seconds)
        why = quote_age_problem(q.received_at, at, limit)
        if why:
            return f"{code}: the quote read immediately before it was {why}"
        age = (at - q.received_at).total_seconds()  # the check's own inputs (item 10's evidence)
        self.evidence_reports.append({
            "kind": "STOP_CANCEL_READ" if code == STALE_AT_CANCEL else "STOP_SHRINK_READ",
            "order_ref": order_ref, **self._contract_fields(), "age_seconds": age,
            "limit_seconds": limit, "room_seconds": limit - age,
            "received_at": q.received_at.isoformat(), "judged_at": at.isoformat()})
        return None

    def _dry_check_exit(self, snap: OrderSnapshot) -> bool:
        """A protective STOP is cancelled or shrunk only when the exit it makes room for would pass
        the guard, judged with its whole pair gone and for what it covers (other ideas may share
        the contract). A target only limits the upside: its cancel removes no protection. Inside a
        cancel (DECIDED 94) the quote read for that judgement must also be fresh by the close's own
        rule: otherwise, while anything is held, the stop is NOT cancelled."""
        if snap.action != "SELL" or snap.order_type != "STP":
            return False
        if self._at_cancel and self.idea_flat is not None and self.idea_flat(snap.order_ref):
            # the independent review, section 5: a stop of an idea the ledger holds nothing of is
            # cancelled as housekeeping, not to make room for an exit: neither the exit's dry check
            # nor the quote's age may keep it working for shares already sold
            return False
        group = self._group_of(snap.order_id)
        pair = tuple(self._members(group, but=snap.order_id)) if group else ()
        self.last_quote = None
        price = self.exit_limit()  # ONE read of the quote, as before
        stale = (self._stale_problem(snap.order_ref) if (self._at_cancel or self._at_shrink)
                 else None)
        try:
            # a stale quote is judged as no price at all: refused while anything is held (the
            # session's own rule), never when nothing is held (a stop of a flat idea may go)
            self._s.dry_check_exit(snap.order_id, limit_price=None if stale else price,
                                   with_gone=pair)
        except OrderRefused as exc:
            if stale:
                self.stop_kept_reports.append({"stop_ref": snap.order_ref, "why": stale,
                                               "noted_at": datetime.now(UTC).isoformat()})
                raise BrokerError(f"{stale}; the protective stop {snap.order_ref} was NOT "
                                  + ("cancelled and works" if self._at_cancel else
                                     "resized and works for its whole size")) from exc
            raise BrokerError(f"EXIT_WOULD_BE_REFUSED: {exc}; the protective stop "
                              f"{snap.order_ref} was NOT cancelled or resized") from exc
        except IbkrError as exc:
            raise BrokerError(f"exit dry check failed: {exc}; the protective stop "
                              f"{snap.order_ref} was NOT cancelled or resized") from exc
        return True

    def _targets_first(self, snap: OrderSnapshot) -> list[int]:
        """The still-working target of the pair whose stop is ``snap``: cancelled and confirmed
        first, so the stop is never gone while the target still works."""
        if snap.action != "SELL" or snap.order_type != "STP":
            return []
        group = self._group_of(snap.order_id)
        return [oid for oid in self._members(group, but=snap.order_id)
                if getattr(self._sent(oid), "order_type", "") == "LMT" and not self._sold(oid)
                and self._status(oid) not in FINAL_STATUSES]

    def _order(self, s: OrderSnapshot) -> BrokerOrder:
        """Protection only from the broker's own listing: an own protective SELL shown from the
        session's local state, not listed by the broker in this read, is UNKNOWN to the core."""
        out = super()._order(s)
        if (s.own and s.action == "SELL" and s.reason in NOT_LISTED
                and out.status in WORKING_STATUSES):
            return out.model_copy(update={"status": OrderStatus.UNKNOWN,
                                          "reason": f"NOT_LISTED_BY_THE_BROKER: {s.reason}"})
        return out

    # ------------------------------------------------------------------ the campaign journal
    def watch(self) -> None:
        """``IndexExitPaperBroker.watch``, then every execution seen written to the campaign
        journal (so a position held overnight is implied by the experiment's own fills)."""
        try:
            super().watch()
        finally:
            try:
                self._s.journal_fills()
                self._fills_problem = ""
            except Exception as exc:  # noqa: BLE001 - recorded once; every order tries again
                text = f"fills not written to the campaign journal: {type(exc).__name__}: {exc}"
                if text != self._fills_problem:
                    self._fills_problem = text
                    self.record_problems.append(text)


__all__ = ["BUY_AMENDMENT", "CONTRACT_CHANGED", "ENTRY_SEND_DEADLINE", "FUTURE_TOLERANCE_SECONDS",
           "LIMIT_UNKNOWN", "NOT_LISTED", "RUNAWAY", "SIZE_NOT_DECIDED", "STALE_AT_CANCEL",
           "STALE_AT_SHRINK", "ContractChangedLockout", "PortfolioPaperBroker",
           "quote_age_problem"]
