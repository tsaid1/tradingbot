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
from tradingbot.ibkr_orders.guard import ProposedOrder
from tradingbot.ibkr_orders.mapping import FINAL_STATUSES
from tradingbot.ibkr_orders.portfolio import (
    RUNAWAY,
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
        self._new_session = reconnect_session
        self.sized: dict[str, int] = {}  # order reference -> the units the sizer decided
        self.size_reports: list[dict] = []  # evidence: every sizing, in order (no level)
        self.reconnects = 0
        self._fills_problem = ""  # the last failure to write fills, journaled once
        # the halt of new exposure: the runtime's fresh check, and its last answer (None: none)
        self.exposure_check: Callable[[], str | None] | None = None
        self.exposure_halt: str | None = None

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

    def record_size(self, order_ref: str, units: int, report: dict) -> None:
        """The runtime's sizer, at a post's decision: the units it decided for the opening or
        addition that will carry ``order_ref`` (the only size ``submit`` accepts for it)."""
        self.sized[order_ref] = int(units)
        self.size_reports.append({"order_ref": order_ref, "units": int(units), **report})

    def take_size_reports(self) -> list[dict]:
        out, self.size_reports = self.size_reports, []
        return out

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
        except (IbkrError, OSError, ValueError) as exc:
            raise BrokerError(f"reconnect failed: {type(exc).__name__}: {exc}") from exc
        if getattr(new, "caps", None) is not self.EXPERIMENT:
            new.disconnect()
            raise BrokerError(f"a reconnect must give a session of {self.EXPERIMENT.name}")
        new.pre_send_check = self._pre_send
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
        runaway = runaway_problem(self.portfolio_rules,
                                  [e.get("at") for e in self._s.journal_entries()],
                                  datetime.now(UTC))
        if runaway:
            self._engage_halt(f"{runaway}: the paper portfolio session HALTED; nothing more is "
                              "sent. Check every order of the experiment in TWS; the session "
                              "stays halted until you remove its HALT marker with the service "
                              "stopped")
            return f"PAPER_HALT: {runaway}"
        return None

    def submit(self, order: OrderIntent, children: Sequence[OrderIntent] = ()) -> list[BrokerOrder]:
        """``IndexExitPaperBroker.submit`` (the exits looked at first, the HALT, the reconciliation
        rule's block, the send deadline, never retried), after one more rule: an opening or an
        addition carries exactly the units the sizer decided for its reference."""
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

    def _dry_check_exit(self, snap: OrderSnapshot) -> bool:
        """A protective STOP is cancelled or shrunk only when the exit it makes room for would pass
        the guard, judged with its whole pair gone and for what it covers (other ideas may share
        the contract). A target only limits the upside: its cancel removes no protection."""
        if snap.action != "SELL" or snap.order_type != "STP":
            return False
        group = self._group_of(snap.order_id)
        pair = tuple(self._members(group, but=snap.order_id)) if group else ()
        try:
            self._s.dry_check_exit(snap.order_id, limit_price=self.exit_limit(), with_gone=pair)
        except OrderRefused as exc:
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


__all__ = ["BUY_AMENDMENT", "ENTRY_SEND_DEADLINE", "NOT_LISTED", "RUNAWAY", "SIZE_NOT_DECIDED",
           "PortfolioPaperBroker"]
